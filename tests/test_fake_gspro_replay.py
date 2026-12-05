import contextlib
from datetime import datetime
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from PIL import Image
import pytest

from commentator.round_file import tracks
from commentator.sources.gspro_log import build_state, parse_events
from commentator.store import Store
from tools import fake_gspro_replay as replay
from tools import fake_gspro_round as driver


def test_child_overrides_both_proxy_bypass_lists_and_removes_proxies(monkeypatch, tmp_path):
    proxies = ["http_proxy", "https_proxy", "all_proxy"]
    for key in [*proxies, "no_proxy"]:
        monkeypatch.setenv(key, "inherited")
        monkeypatch.setenv(key.upper(), "inherited")
    env = replay.replay_env(tmp_path)
    assert env["no_proxy"] == env["NO_PROXY"] == "*"
    assert not any(key.lower() in proxies for key in env)


def test_timeline_includes_stream_delay_and_keeps_rest_independent_of_idle_time():
    assert replay.frame_times(1020.25, 1028.5, 1000, 2) == {
        "address": 18.25, "impact": 22.25, "rest": 30.5, "card": 35.5}
    with pytest.raises(ValueError):
        replay.frame_times(995, 1030, 1000, 0)
    with pytest.raises(ValueError):
        replay.frame_times(1020, 1010, 1000, 0)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="recorded pixels need ffmpeg")
def test_frame_clock_across_hls_segments(tmp_path):
    playlist, frame = tmp_path / "full.m3u8", tmp_path / "frame.png"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=5:d=8",
                    "-vf", "drawbox=color=blue:t=fill:enable='gte(t,4)'", "-c:v", "libx264", "-g", "10",
                    "-hls_time", "2", "-hls_list_size", "0", str(playlist)], check=True)
    times = replay.frame_times(104, 106, 100, 1)
    replay.show_recording(frame, playlist, times["address"], None)
    with Image.open(frame) as im:
        assert im.getpixel((0, 0))[0] > 240
    replay.show_recording(frame, playlist, times["address"], None, moving=True)
    with Image.open(frame) as im:
        assert im.getpixel((0, 0))[2] > 240
    with pytest.raises(ValueError, match="no recorded frame"):
        replay.show_recording(frame, playlist, times["card"], None)


def test_file_rewrites_decode_as_two_distinct_strokes_and_a_concession():
    nine = SimpleNamespace(folder="test_gsp", pins={2: (0, 1, 105)}, pars={2: 4})
    s = dict(hole="Hole 2, par 4", seat=1, name="A", shot_number=1, club="7I", is_putt=False,
             start_x=0, start_y=1, start_z=0, end_x=0, end_y=1, end_z=100, land_x=0, land_y=1, land_z=90,
             flight="[[0,1,0,0],[0,1,90,5]]", flight_s=5, roll="[[0,1,90,5],[0,1,100,7]]",
             ball_speed=80, launch_angle=18, start_direction=1, total_spin=3000, spin_axis=2, carry_raw=96,
             lie_before="tee", lie_after="green", outcome=None)
    drive = replay.round_entry(s, nine, 123, "first")
    putt = replay.round_entry(s | dict(shot_number=2, name="B", club="PT", is_putt=True, ball_speed=5,
                              start_z=100, end_z=104, flight=None, flight_s=None, land_x=None,
                              roll="[[0,1,100,0],[0,1,104,2]]", outcome="conceded", lie_before="green"),
                              nine, 123, "second")
    [one] = tracks([drive])
    first, second = tracks([drive, putt])
    assert first == one and first.hole == 2 and first.shot_number == 1 and first.land == (0, 1, 90)
    assert first.round_id == second.round_id == 123
    assert (second.shot_id, second.player, second.putt, second.dropped, second.in_cup, second.to_pin_m) == (
        "second", "B", True, True, False, 1)


def test_log_tape_counts_a_retee_and_a_gimme_without_phantom_fires():
    a = dict(is_putt=False, shot_number=1, seat=0, outcome=None, gimme_yards=None)
    b = a | dict(is_putt=True, shot_number=3, seat=1, outcome="conceded")
    entry = dict(Hole=0, HoleShot=1, DistanceToPin=10)
    tape = [*replay.fire_lines(a), *replay.result_lines(a, entry, False, 3), *replay.fire_lines(b),
            *replay.result_lines(b, entry | {"HoleShot": 3}, True, None)]
    state = build_state("\n".join(tape))
    assert state.fires == 2 and state.penalties(0) == 1 and state.hole_scores == {(1, 0): 4}
    with pytest.raises(ValueError, match="not a fire"):
        replay.fire_lines(b | {"outcome": "gimme"})
    withheld = replay.result_lines(b, entry | {"Hole": 4}, True, None)
    assert [event.kind for event in parse_events("\n".join(withheld))] == ["all_holed_out"]
    end, layout = parse_events("\n".join(replay.completion(SimpleNamespace(pars=dict.fromkeys(range(1, 10), 4)))))
    assert end.kind == "round_complete" and layout.active == [True] * 9


@pytest.mark.parametrize(("slot", "stroke"), [("s", 2), (None, 3)])
def test_gimme_at_wrong_stroke_or_without_slot_is_a_mismatch(tmp_path, slot, stroke):
    path = tmp_path / "season.db"
    with contextlib.closing(Store(str(path))) as store:
        store.db.execute("""INSERT INTO round_slots (round_uuid,slot_id,seat,name,player,matched_by)
                            VALUES ('r','s',1,'B','B','booth')""")
        store.db.execute("""INSERT INTO shots
            (record_uuid, session_id, ts, slot_id, player, hole, shot_number, outcome, is_putt)
            VALUES ('r', ?, 10, ?, 'B', 'Hole 1', ?, 'gimme', 1)""", (store.session_id, slot, stroke))
        store.db.commit()
    nine = SimpleNamespace(course="Test", markers={}, scores={}, slots=[dict(seat=1, name="B", player="B")],
                           shots=[dict(id=9, seat=1, player="B", hole="Hole 1", shot_number=3, outcome="gimme", is_putt=1)])
    problems = replay.compare(nine, path, "r", {})["mismatches"]
    assert any(p["check"].startswith("gimme") and p["expected"] == 1 and p["observed"] == 0
               and p["hole"] == 1 and p["seat"] == 1 for p in problems)
    assert any(p["check"] == "row/putt totals" for p in problems) == (slot is None)


@pytest.mark.parametrize(("lie", "putter", "putts"), [("fringe", 1, 1), ("green", 0, 2), (None, 1, 2)])
def test_team_card_putts_use_start_lie_and_count_concession_once(lie, putter, putts):
    swing = dict(hole="Hole 1", shot_number=2, lie_before=lie, lie_after="green", is_putt=putter, outcome="conceded")
    gimme = swing | dict(shot_number=3, lie_before="green", is_putt=1, outcome="gimme")
    for shots in ([swing], [swing, gimme], [swing | {"outcome": None}]):
        assert replay.team_card_putts(SimpleNamespace(shots=shots, scores={1: 3})) == putts


def test_in_window_minimap_mismatch_and_unchecked_holes(tmp_path):
    path = tmp_path / "season.db"
    with contextlib.closing(Store(str(path))) as store:
        store.db.executemany("""INSERT INTO hole_images
            (session_id,ts,course,hole,image,ball_x,ball_y,pin_x,pin_y) VALUES (?,?,'Test',?,X'',.1,.2,.3,.4)""",
            [(store.session_id, 11, 1), (store.session_id, 9, 2), (store.session_id, 12, 3)])
        markers = replay.source_markers(store.db, dict(course="Test", session_id=store.session_id,
                                                       started_at=10, ended_at=20))
        store.db.execute("UPDATE hole_images SET pin_y=.5 WHERE hole=1")
        store.db.execute("UPDATE hole_images SET ball_x=NULL WHERE hole=2")
        store.db.execute("""INSERT INTO hole_images (hole,course,image,ball_x,ball_y,pin_x,pin_y)
                            VALUES (4,'Test',X'',.4,.5,.6,.7)""")
        store.db.commit()
    nine = SimpleNamespace(course="Test", markers=markers, slots=[], scores={}, shots=[])
    report = replay.compare(nine, path, "test", {})
    assert (report["markers_verified"], report["markers_checked"], report["markers_unchecked"]) == (1, 2, 7)
    failures = [(p["hole"], p["check"]) for p in report["mismatches"] if "minimap" in p["check"]]
    assert failures == [(1, "tee minimap (2% tolerance)"), *((h, "complete tee minimap") for h in (2, 5, 6, 7, 8, 9))]


def test_replay_rejects_staging_before_reading_private_inputs(capsys):
    with pytest.raises(SystemExit):
        driver.main(["--mode", "staging", "--replay-round", "missing.db", "record", "--recording", "recording",
                     "--holes", "1-9", "--setup-at", "1", "2", "3"])
    assert "recorded replay is local only" in capsys.readouterr().err


@pytest.mark.slow
@pytest.mark.skipif(not os.getenv("SHOTCAST_PRIVATE_FIXTURES"), reason="owner's private recording not configured")
def test_private_front_nine(tmp_path):
    """The fixture folder holds one DB backup and one local HLS recording; no media or IDs in git."""
    private = Path(os.environ["SHOTCAST_PRIVATE_FIXTURES"]).resolve()
    [db], [rec] = list(private.glob("season-*.db")), list(private.glob("rec-*"))
    epoch = datetime.strptime(rec.name, "rec-%Y%m%d-%H%M%S").replace(tzinfo=ZoneInfo("America/New_York")).timestamp()
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as c:
        [(rid,)] = c.execute("""SELECT uuid FROM round_records WHERE kind='round' AND state='finished'
                                AND started_at BETWEEN ? AND ?""", (epoch, epoch + 300)).fetchall()
    driver.main(["--replay-round", str(db), rid, "--recording", str(rec), "--holes", "1-9",
                 "--session-start", str(epoch), "--setup-at", "17", "60", "120", "--video-offset", "2",
                 "--game-crop", "1152:720:64:0", "--work-dir", str(tmp_path / "booth")])
