import asyncio
import contextlib
import itertools
import json
import signal
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import numpy as np
from PIL import Image, UnidentifiedImageError
import pytest

from commentator import cloud
from commentator.config import Config, ScreenConfig
from commentator.models import Line
from commentator.screen import Screen, booth_screen
from commentator.speech import SpeechQueue
from commentator.tts import Audio, StreamedAudio
from commentator.tts.console_tts import ConsoleTTS
from tools import fake_gspro_faults as faults
from tools import fake_gspro_round as fake


@pytest.mark.parametrize("options", [["--mode", "staging"], ["--hole-budget", "1"], ["--replay-round", "db", "r"]])
def test_fault_refuses_staging_or_private_inputs_before_start(tmp_path, options, capsys):
    work = tmp_path / "booth"
    with pytest.raises(SystemExit):
        fake.main(["--fault", "quit", "--work-dir", str(work), *options])
    assert not work.exists()
    assert "fault tapes are local only" in capsys.readouterr().err


@pytest.mark.parametrize(("wet", "outcome", "stroke", "copy_result", "end_z"),
                         [(True, None, 1, (2, 3), 195), (False, "conceded", 3, (0, 7), 358)])
def test_water_drop_round_file_duplicates_the_physical_launch(wet, outcome, stroke, copy_result, end_z):
    shot = dict(is_putt=False, outcome=outcome)
    swing, copy = faults.stroke_entries(shot, 1, 0, "Alex", 1, stroke, wet)
    assert swing["ShotID"] != copy["ShotID"] and copy["HoleShot"] == swing["HoleShot"] + 1
    assert copy["GhostData"] == swing["GhostData"] and copy["BallSpeed"] == swing["BallSpeed"] > 0
    assert (swing["ShotResult"], swing["HoleResult"]) == (0, 3)
    assert (copy["ShotResult"], copy["HoleResult"]) == copy_result
    assert copy["EndingPOS"]["z"] == end_z != swing["EndingPOS"]["z"]


def test_unset_frame_uses_normal_screen(monkeypatch, caplog):
    monkeypatch.delenv("SHOTCAST_FIXTURE_FRAME", raising=False)
    assert type(booth_screen(ScreenConfig())) is Screen
    assert not caplog.records


def test_published_pixels_replace_desktop_even_when_broken(tmp_path, monkeypatch, caplog):
    path = tmp_path / "frame.png"
    monkeypatch.setenv("SHOTCAST_FIXTURE_FRAME", str(path))
    screen = booth_screen(ScreenConfig(capture="window"))
    assert len(caplog.records) == 1 and caplog.records[0].levelname == "WARNING"
    assert "SHOTCAST_FIXTURE_FRAME" in caplog.text and str(path) in caplog.text
    monkeypatch.setattr(Screen, "_window_frame", lambda self: pytest.fail("captured a real window"))
    monkeypatch.setattr(Screen, "_sct_grab", lambda *a: pytest.fail("captured the desktop"))
    for low_level in (lambda: screen._sct_grab(None, {}), lambda: screen._area(None), lambda: screen._mon(None),
                      lambda: screen._look_for_bars(None, 0)):
        with pytest.raises(RuntimeError, match="desktop capture is disabled"):
            low_level()
    region = screen.region("club")
    fake.show(path, Image.new("RGB", (640, 360), "red"))
    assert screen.view_size() == (640, 360)
    assert screen.grab_regions(["club"])["club"].getpixel((0, 0)) == (255, 0, 0)
    fake.show(path, Image.new("RGB", (640, 360), "blue"))
    assert screen.grab_boxes(["club"])["club"].getpixel((0, 0)) == (0, 0, 255)
    for error in (FileNotFoundError, UnidentifiedImageError):
        if error is FileNotFoundError:
            path.unlink()
        else:
            path.write_bytes(b"partial frame")
        for read in (screen.setup_frame, lambda: screen.grab(region), lambda: screen.grab_boxes(["club"]),
                     lambda: screen.grab_regions(["club"]), lambda: screen.burst(region, 2, 0)):
            with pytest.raises(error):
                read()


@pytest.mark.parametrize("name", ["frame.png", "currentRound.dat"])
def test_publish_retries_a_sharing_violation(tmp_path, monkeypatch, name):
    path = tmp_path / name
    path.write_bytes(b"old")
    replace = Path.replace
    attempts = []

    def busy_once(tmp, dest):
        attempts.append(dest)
        if len(attempts) == 1:
            raise PermissionError("reader still open")
        assert dest.read_bytes() == b"old"
        return replace(tmp, dest)

    monkeypatch.setattr(Path, "replace", busy_once)
    if name == "frame.png":
        fake.show(path, Image.new("RGB", (1, 1), "blue"))
        with Image.open(path) as img:
            assert img.getpixel((0, 0)) == (0, 0, 255)
    else:
        fake.publish(path, b"[]")
        assert path.read_bytes() == b"[]"
    assert attempts == [path, path]


def test_publish_surfaces_persistent_permission_error(tmp_path, monkeypatch):
    replace = Mock(side_effect=PermissionError("still open"))
    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(fake.time, "sleep", lambda _: None)
    with pytest.raises(PermissionError, match="still open"):
        fake.publish(tmp_path / "currentRound.dat", b"[]")
    assert 1 < replace.call_count <= 20


@pytest.mark.parametrize("platform,signal_call", [("nt", call.terminate()), ("posix", call.send_signal(fake.signal.SIGINT))])
@pytest.mark.parametrize("hangs", [False, True])
def test_booth_shutdown(monkeypatch, platform, signal_call, hangs):
    proc = Mock()
    proc.poll.return_value = None
    if hangs:
        proc.wait.side_effect = [fake.subprocess.TimeoutExpired("booth", 8), 0]
    monkeypatch.setattr(fake, "os", SimpleNamespace(name=platform))
    fake.stop_booth(proc)
    expected = [call.poll(), signal_call, call.wait(timeout=8)]
    assert proc.mock_calls == expected + ([call.kill(), call.wait()] if hangs else [])


def test_interrupted_booth_wait_kills_and_reaps_before_reraising():
    proc = Mock()
    proc.poll.return_value = None
    proc.wait.side_effect = [KeyboardInterrupt, 0]
    with pytest.raises(KeyboardInterrupt):
        fake.stop_booth(proc)
    assert proc.mock_calls[-3:] == [call.wait(timeout=8), call.kill(), call.wait()]


def test_staging_is_fail_closed_before_inputs(tmp_path):
    # No active profile lookup or preview switch in this test.
    origin = "https://staging.invalid"
    prof = cloud.Profile(tmp_path, {"bay_id": "test"}, (origin, "tenant", "device"))
    policy = {"origin": origin, "tenant": "tenant", "bay": "id:test"}
    cfg = fake.local_config(tmp_path / "fake-gspro-input", 1234, "test")
    prof.config.write_text(json.dumps(cfg))
    for changed in ({"origin": "https://other.invalid"}, {"tenant": "other"}, {"bay": "id:live"}):
        with pytest.raises(ValueError, match="allowlisted"):
            fake.check_target(prof, policy | changed, 1, 1)
    for budget in [(None, None), (2, 1), (1, 2)]:
        with pytest.raises(ValueError, match="budgets"):
            fake.check_target(prof, policy, *budget)
    fake.check_target(prof, policy, 1, 1)
    prof.logs.mkdir()
    db = sqlite3.connect(prof.db)
    try:
        db.executescript("CREATE TABLE round_records (uuid, kind, state, started_at); "
                         "CREATE TABLE cloud_uploads (uuid, revision);")
        for source in ({"club_feeds": True}, {}):
            cfg["source"].pop("club_feeds", None)
            cfg["source"].update(source)
            prof.config.write_text(json.dumps(cfg))
            with pytest.raises(ValueError, match="club_feeds: false"):
                fake.staging_inputs(prof)
        cfg["source"]["club_feeds"] = False
        prof.config.write_text(json.dumps(cfg))
        assert fake.staging_inputs(prof) == tmp_path / "fake-gspro-input"
        db.execute("INSERT INTO round_records VALUES ('another', 'round', 'finished', NULL)")
        db.commit()
        with pytest.raises(ValueError, match="pending upload"):
            fake.staging_inputs(prof)
    finally:
        db.close()
    cfg["source"]["gspro_log"] = str(tmp_path / "real-simulator/Player.log")
    prof.config.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="dedicated"):
        fake.staging_inputs(prof)
    assert not (tmp_path / "fake-gspro-input").exists()


def test_staging_refuses_enabled_overlay_on_macos(tmp_path, monkeypatch):
    prof = cloud.Profile(tmp_path, {"bay_id": "test"}, ("https://staging.invalid", "tenant", "device"))
    cfg = fake.local_config(tmp_path / "fake-gspro-input", 1234, "test")
    cfg["overlay"]["enabled"] = True
    prof.config.write_text(json.dumps(cfg))
    monkeypatch.setattr(fake, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(ValueError, match=r"macOS requires overlay\.enabled: false"):
        fake.staging_inputs(prof)


def test_existing_work_dir_does_not_claim_staging_inputs(tmp_path, monkeypatch):
    origin = "https://staging.invalid"
    prof = cloud.Profile(tmp_path, {"bay_id": "test"}, (origin, "tenant", "device"))
    allowlist = tmp_path / "allowlist.json"
    allowlist.write_text(json.dumps({"origin": origin, "tenant": "tenant", "bay": "id:test"}))
    inputs = tmp_path / "fake-gspro-input"
    monkeypatch.setenv(cloud.PREVIEW_ENV, "1")
    monkeypatch.setattr(cloud, "locate", lambda: prof)
    monkeypatch.setattr(cloud, "running", lambda *a, **kw: contextlib.nullcontext(prof))
    monkeypatch.setattr(fake, "staging_inputs", lambda _: inputs)
    with pytest.raises(FileExistsError):
        fake.main(["--mode", "staging", "--work-dir", str(tmp_path), "--allowlist", str(allowlist),
                   "--hole-budget", "1", "--player-budget", "1"])
    assert not inputs.exists()


@pytest.mark.parametrize("uploads", [False, True])
@pytest.mark.parametrize("platform,interrupt", [("posix", False), ("posix", True), ("nt", True)])
def test_staging_failure_quits_and_waits_for_its_upload(tmp_path, monkeypatch, capsys, uploads, platform, interrupt):
    db = tmp_path / "season.db"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE round_records (uuid, kind, state, started_at, course);
            INSERT INTO round_records VALUES ('fixture', 'round', 'in_progress', 1e12, 'Paynes Valley'),
                                             ('other', 'round', 'finished', 0, '');
            CREATE TABLE cloud_uploads (uuid, revision);
            INSERT INTO cloud_uploads VALUES ('other', 1);
            CREATE TABLE round_slots (round_uuid, name);
            CREATE TABLE shots (record_uuid);
            CREATE TABLE lines (record_uuid);
        """)
        if interrupt:
            conn.execute("INSERT INTO round_slots VALUES ('fixture', 'Alex')")
            conn.commit()
        proc = Mock()
        proc.poll.return_value = None

        group_flag = 0x200  # CREATE_NEW_PROCESS_GROUP is not defined on POSIX.
        monkeypatch.setattr(fake.subprocess, "CREATE_NEW_PROCESS_GROUP", group_flag, raising=False)
        monkeypatch.setattr(fake, "os", SimpleNamespace(name=platform, pathsep=fake.os.pathsep))

        def launch(*a, stdout, start_new_session, creationflags, **kw):
            assert start_new_session == (platform != "nt")
            assert creationflags == (group_flag if platform == "nt" else 0)
            (tmp_path / "ready").touch()
            print("booth: Booth on air", file=stdout, flush=True)
            return proc

        slept = []

        def on_wait(seconds):
            log = (tmp_path / "Player.log").read_text()
            if "End Round Button Click" not in log:
                assert interrupt and "Shot Fired!" in log
                raise KeyboardInterrupt
            assert not (proc.send_signal.called or proc.terminate.called or proc.wait.called)
            slept.append(seconds)
            if len(slept) == 1:
                conn.execute("UPDATE round_records SET state='abandoned' WHERE uuid='fixture'")
            elif uploads:
                conn.execute("INSERT INTO cloud_uploads VALUES ('fixture', 1)")
            conn.commit()

        monkeypatch.setattr(fake.subprocess, "Popen", launch)
        monkeypatch.setattr(fake, "time", SimpleNamespace(time=lambda: 100, monotonic=lambda: len(slept) * 100,
                                                          sleep=on_wait))
        error = pytest.raises(KeyboardInterrupt) if interrupt else pytest.raises(RuntimeError, match="expected only Alex")
        with error as failure:
            fake.play(tmp_path, tmp_path, db, [], {}, staging=True, timeout=10)
        assert len(slept) == (2 if uploads else 3)
        if not uploads:
            assert "quit and upload of fixture" in failure.value.__notes__[0]
        proc.wait.assert_called_once_with(timeout=8)
        assert "Round fixture: admission/charging is UNVERIFIED" in capsys.readouterr().out


@pytest.mark.parametrize("outcome,signame", [
    ("no_round", None), ("uploaded", None), ("stalled", None),
    ("stalled", "SIGHUP"), ("stalled", "SIGTERM"),
])
def test_unidentified_round_quits_and_drains_new_rounds(tmp_path, monkeypatch, request, outcome, signame):
    if signame:
        if fake.os.name != "posix":
            pytest.skip("POSIX driver signals")
        sig = getattr(signal, signame)
        previous = signal.signal(sig, signal.SIG_IGN)  # Never terminate pytest on a regression.
        request.addfinalizer(lambda: signal.signal(sig, previous))
    db, log = tmp_path / "season.db", tmp_path / "Player.log"
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.executescript("""
            CREATE TABLE round_records (uuid, kind, state, started_at, course);
            CREATE TABLE cloud_uploads (uuid, revision);
            INSERT INTO round_records VALUES ('older', 'round', 'finished', 99, ''),
                                             ('practice', 'practice', 'in_progress', 101, '');
        """)
        if outcome != "no_round":
            conn.execute("INSERT INTO round_records VALUES ('first', 'round', 'in_progress', 100, '')")
            conn.execute("INSERT INTO cloud_uploads VALUES ('first', 1)")
        proc = Mock(poll=lambda: None)

        def launch(*a, stdout, **kw):
            (tmp_path / "ready").touch()
            print("booth: Booth on air", file=stdout, flush=True)
            return proc

        ticks = 0

        def booth_tick(_seconds):
            nonlocal ticks
            if "End Round Button Click" not in log.read_text():
                assert "Loading course Paynes Valley" in log.read_text()
                if signame:
                    signal.raise_signal(sig)
                    pytest.fail(f"driver ignored {signame}")
                raise KeyboardInterrupt   # opening tee wasn't identified
            assert not (proc.send_signal.called or proc.terminate.called)
            ticks += 1
            if ticks == 1:
                conn.execute("UPDATE round_records SET state='abandoned' WHERE uuid='first'")
                conn.execute("INSERT INTO round_records VALUES ('second', 'round', 'abandoned', 101, '')")
            elif outcome == "uploaded":
                conn.execute("INSERT INTO cloud_uploads VALUES ('second', 1)")

        monkeypatch.setattr(fake.subprocess, "Popen", launch)
        monkeypatch.setattr(fake, "time", SimpleNamespace(time=lambda: 100, monotonic=lambda: ticks * 60,
                                                          sleep=booth_tick))
        with pytest.raises(KeyboardInterrupt) as failure:
            fake.play(tmp_path, tmp_path, db, [], {}, staging=True, timeout=10)
        assert log.read_text().splitlines()[-1] == "End Round Button Click"
        assert ticks == {"no_round": 0, "uploaded": 2, "stalled": 4}[outcome]
        if outcome == "stalled":
            assert "waiting for quit and upload of rounds started during this run" in failure.value.__notes__[0]
        if signame:
            assert signal.getsignal(sig) == signal.SIG_IGN
            proc.send_signal.assert_called_once_with(signal.SIGINT)
        proc.wait.assert_called_once_with(timeout=8)


async def air_opener(tmp_path, monkeypatch, caplog, mode):
    device = Mock()
    device.OutputStream.return_value = contextlib.nullcontext(SimpleNamespace(write=lambda _: False))
    if mode == "device_error":
        device.wait.side_effect = OSError("no output device")
    monkeypatch.setitem(sys.modules, "sounddevice", device)
    monkeypatch.setenv("SHOTCAST_FIXTURE_FRAME", str(tmp_path / "frame.png"))
    monkeypatch.setattr("commentator.speech._last_play_end", 0.0)
    caplog.set_level("INFO", logger="commentator.speech")
    samples = np.ones(0 if mode == "empty" else 20, dtype="float32")
    if mode in ("streamed", "partial"):
        clip = StreamedAudio(100)
        clip.push(samples)
        clip.finish(mode == "streamed")
    else:
        clip = Audio(samples, 100)
    speech = SpeechQueue(Config(), ConsoleTTS(), stopper=lambda: None)
    aired = asyncio.get_running_loop().create_future()
    speech.on_aired = lambda _line, began, _seconds: aired.set_result(began)
    speech.say_prepared(Line("pbp", "An opening drive."), clip)
    task = asyncio.create_task(speech.run())
    try:
        began = await asyncio.wait_for(aired, 2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    if isinstance(clip, StreamedAudio):
        assert clip.played == len(samples) > 0
    return began, "".join(f"{r.name}: {r.getMessage()}\n" for r in caplog.records)


@pytest.mark.parametrize("mode", ["buffered", "streamed", "partial", "empty", "device_error"])
async def test_staging_requires_played_samples_for_its_opener(tmp_path, monkeypatch, caplog, mode):
    db, output = tmp_path / "season.db", tmp_path / "booth.log"
    began, transcript = await air_opener(tmp_path, monkeypatch, caplog, mode)
    output.write_text(transcript)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE lines (record_uuid, kind, aired_at REAL)")
        conn.executemany("INSERT INTO lines VALUES (?, ?, ?)", [
            ("other", "opener", began), ("fixture", "shot", began), ("fixture", "opener", began - 1)])
        conn.commit()
        if mode == "device_error":
            with pytest.raises(RuntimeError, match="audio playback failed"):
                fake.opener_played(db, "other", output)
        else:
            assert not fake.opener_played(db, "fixture", output)
            assert fake.opener_played(db, "other", output) == (mode not in ("empty", "partial"))
            if mode == "partial":
                assert "Playback complete:" not in transcript
            else:
                assert f"samples_played={0 if mode == 'empty' else 20}\n" in transcript


@pytest.mark.parametrize("mode", ["partial", "streamed"])
async def test_driver_pickup_requires_completed_opener(tmp_path, monkeypatch, caplog, mode):
    began, transcript = await air_opener(tmp_path, monkeypatch, caplog, mode)
    db, log = tmp_path / "season.db", tmp_path / "Player.log"
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.executescript("""
            CREATE TABLE round_records (uuid, kind, state, started_at, course);
            INSERT INTO round_records VALUES ('fixture', 'round', 'in_progress', 100, 'Paynes Valley');
            CREATE TABLE round_slots (slot_id, round_uuid, name);
            INSERT INTO round_slots VALUES (1, 'fixture', 'Alex');
            CREATE TABLE shots (id, record_uuid, slot_id, player, mulligan, is_putt);
            CREATE TABLE shot_tracks (shot_id, gspro_shot_id);
            CREATE TABLE lines (record_uuid, kind, aired_at REAL);
            CREATE TABLE rounds (round_uuid, holes_played, scores, players);
            CREATE TABLE cloud_uploads (uuid, revision);
        """)

        def launch(*a, stdout, **kw):
            (tmp_path / "ready").touch()
            print("booth: Booth on air", file=stdout, flush=True)
            return Mock(poll=lambda: None)

        def booth_tick(_seconds):
            entries = json.loads((tmp_path / "currentRound.dat").read_bytes())
            if entries and not conn.execute("SELECT 1 FROM shots").fetchone():
                conn.execute("INSERT INTO shots VALUES (1, 'fixture', 1, 'Alex', 0, 0)")
                conn.execute("INSERT INTO shot_tracks VALUES (1, ?)", (entries[0]["ShotID"],))
                conn.execute("INSERT INTO lines VALUES ('fixture', 'opener', ?)", (began,))
                with (tmp_path / "booth.log").open("a") as output:
                    output.write(transcript)
            lines = log.read_text().splitlines()
            if "Round Is Complete" in lines or "End Round Button Click" in lines:
                conn.execute("UPDATE round_records SET state='finished'")
                conn.execute("""INSERT INTO rounds VALUES ('fixture', 1, '{"1":8}', '["Alex"]')""")
                conn.execute("INSERT INTO cloud_uploads VALUES ('fixture', 1)")

        monkeypatch.setattr(fake.subprocess, "Popen", launch)
        monkeypatch.setattr(fake, "time", SimpleNamespace(time=lambda: 100, monotonic=itertools.count().__next__,
                                                          sleep=booth_tick))
        if mode == "partial":
            with pytest.raises(TimeoutError, match="opener audio playback"):
                fake.play(tmp_path, tmp_path, db, [], {}, staging=True, timeout=5)
        else:
            assert fake.play(tmp_path, tmp_path, db, [], {}, staging=True, timeout=5) == "fixture"
        pickup = "ActivePlayer: 0  currentHole: 0  strokes: -1  Previous Score: 1"
        assert (pickup in log.read_text().splitlines()) == (mode == "streamed")


@pytest.mark.slow
def test_solo_drive_through_real_booth(tmp_path):
    pytest.importorskip("rapidocr", reason="real booth pixels need the capture extra")
    pytest.importorskip("onnxruntime")
    text = "Alex finds the rough off the tee."

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/api/chat":
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request["model"] == "fixture"
            answer = json.dumps({"lines": [{"speaker": "pbp", "text": text}]})
            body = json.dumps({"message": {"content": answer}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    work = tmp_path / "booth"
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        thread = threading.Thread(target=model.serve_forever)
        thread.start()
        try:
            rid = fake.main(["--work-dir", str(work), "--model", "fixture", "--ollama-port", str(model.server_port)])
        finally:
            model.shutdown()
            thread.join()
    assert fake.rows(work / "logs/season.db", "SELECT text FROM lines WHERE record_uuid=? "
                     "AND kind='shot' AND aired_at IS NOT NULL", (rid,)) == [(text,)]
