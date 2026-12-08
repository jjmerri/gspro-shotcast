"""Run one solo hole through a real booth, without a simulator.

    python -m tools.fake_gspro_round --model llama3.2

Local: needs the booth's capture/OCR extra and Ollama on loopback. Console speech,
transcript and season DB are in the private run directory printed at startup.
Stage 1 is a drive then a pickup at double par, not eight swings.
Local synthetic faults (no Ollama or private recording needed): --fault NAME.
first-tee-restart is expected to fail until the booth forgets its last setup on round end.
TODO (staging only): dropped CONNECT relay, allowance refusal, double charge on restart.
Recorded front nine (local only, built-in loopback fixture model):
    --replay-round SEASON.db UUID --recording rec-YYYYMMDD-HHMMSS --holes 1-9
    --setup-at PLAYERS MATCH LOAD [--session-start EPOCH] [--video-offset SEC]
    [--game-crop W:H:X:Y]
Setup times are seconds into the recording. Crop away stream padding, not game UI.
On Intel Macs the capture extra needs onnxruntime<=1.23; version 1.32 has no
macOS x86_64 wheel.

Staging (owner only): use a dedicated, already paired Mac account and test bay,
with streaming off, commentary and the opener enabled. In the profile config set
source.type=gspro_log, source.gspro_log_truth=true, source.club_feeds=false, and
source.gspro_log to the absolute <profile home>/fake-gspro-input/Player.log.
That directory must NOT exist. On macOS also set overlay.enabled=false: the Tk
ON AIR badge cannot create a window from the booth's background thread.
Set SHOTCAST_CLOUD_PREVIEW=1 and supply --mode staging --allowlist FILE
--hole-budget 1 --player-budget 1 (or --fault scripted-nine with --hole-budget 9
--player-budget 2: two players, mulligans, water and OB penalties, gimmes, uploaded). FILE is an independently provisioned JSON object
with origin (exact HTTPS staging origin), tenant (ID) and bay ("id:..." or "name:...").
On failure while driving the booth, the driver sends GSPro's quit and waits up to
four minutes for the booth to close and upload that round (or all rounds started
during the run if the UUID is unknown). A refusal is still a failure. If cleanup
fails, keep the inputs and booth.log; use the paired booth's normal end-round
and upload recovery for any affected round before retrying. Never edit or
reset the DB, pair, switch profiles, or reuse a simulator directory. Once no round
is active or pending upload, move fake-gspro-input aside and use a new work dir.
"""

import argparse
import contextlib
import gzip
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from PIL import Image

from commentator import cloud
from commentator.config import DEFAULT_REGIONS, load_config
from commentator.fixtures import load_screen

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
TEE = FIXTURES / "screens" / "3.1.6.20-1920x1080-tee"


def rows(db, sql, args=()):
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(sql, args).fetchall()


def check_target(prof, allowed, holes, players, budget=(1, 1)):
    if (holes, players) != budget:
        raise ValueError(f"this run requires explicit budgets of {budget[0]} hole(s) and {budget[1]} player(s)")
    if not prof or not prof.connected or not prof.bound:
        raise ValueError("a healthy, pre-paired test profile is required")
    target = {"origin": prof.origin, "tenant": prof.bound[1], "bay": cloud.bay_of(prof.rec)}
    if (not all(target.values()) or not prof.origin.startswith("https://") or target != allowed):
        raise ValueError("profile is not the allowlisted staging origin, tenant and bay")


def pending_rounds(db, since=None):
    return rows(db, """
        SELECT 1 FROM round_records r LEFT JOIN cloud_uploads u ON u.uuid=r.uuid
        WHERE r.kind='round' AND (? IS NULL OR r.started_at >= ?)
        AND (r.state='in_progress' OR coalesce(u.revision,0)=0) LIMIT 1""", (since, since))


def staging_inputs(prof):
    folder = prof.home / "fake-gspro-input"
    cfg = load_config(prof.config)
    if cfg.source.club_feeds:
        raise ValueError("staging requires source.club_feeds: false")
    if sys.platform == "darwin" and cfg.overlay.enabled:
        raise ValueError("staging on macOS requires overlay.enabled: false")
    if (cfg.source.type != "gspro_log" or not cfg.source.gspro_log_truth or not cfg.screen.ocr
            or cfg.source.gspro_log != str(folder / "Player.log") or cfg.live.enabled):
        raise ValueError("staging profile must read only the dedicated fake input, with OCR and no stream")
    if pending_rounds(prof.db):
        raise ValueError("staging profile has an active round or pending upload")
    return folder


def drive():
    with gzip.open(FIXTURES / "round_files" / "single_1696.dat.gz", "rt", encoding="utf-8-sig") as f:
        original = json.load(f)[0]
    # Keep the real launch and path, not the recording's identifiers or other players' data.
    entry = {k: original[k] for k in (
        "ShotResult", "HoleResult", "Hole", "HoleShot", "DistanceToPin", "GlobalShotNumber",
        "StartingSurface", "EndingSurface", "BallSpeed", "StartingPOS", "EndingPOS", "HolePar",
        "TotalDistance", "ClubIndex", "activeShot")}
    entry.update(PlayerName="Alex", UserGuid=str(uuid.uuid4()), ShotID=str(uuid.uuid4()),
                 RoundID=uuid.uuid4().int % 2**31, CourseKey="paynes_valley_gsp",
                 GhostData={k: original["GhostData"][k] for k in ("sp", "el", "az", "ts", "sa", "cy", "id")})
    return entry


def replace(tmp, path):
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05)  # a Windows reader may still have the previous file open


def publish(path, contents):
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(contents)
    replace(tmp, path)


def show(path, image):
    tmp = path.with_suffix(".tmp")
    image.save(tmp, format="PNG")
    replace(tmp, path)


def append(log, *lines):
    with log.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def local_config(folder, port, model):
    return {
        "source": {"type": "gspro_log", "gspro_log": str(folder / "Player.log"), "club_feeds": False,
                   "gspro_courses_dirs": []},
        "llm": {"live": {"provider": "ollama", "model": model, "base_url": f"http://127.0.0.1:{port}"}},
        "tts": {"provider": "console", "console_simulate_duration": True},
        "commentary": {"interest_threshold": 0, "routine_comment_rate": 1, "opener": False, "closer": False,
                       "preshot": False, "in_flight": False, "pre_reactions": False},
        "backup": {"enabled": False}, "health": {"enabled": False}, "overlay": {"enabled": False},
        "notify": {"provider": "none"},
        "perf_log": False,
    }


def opener_played(db, rid, output):
    transcript = output.read_text(errors="replace")
    if "commentator.speech: Audio playback failed\n" in transcript:
        raise RuntimeError(f"audio playback failed; see {output}")
    played = set(re.findall(r"commentator\.speech: Playback complete: aired_at=(\S+) samples_played=[1-9]\d*$",
                            transcript, re.MULTILINE))
    starts = rows(db, "SELECT aired_at FROM lines WHERE record_uuid=? AND kind='opener'", (rid,))
    return bool(starts) and all(at is not None and str(at) in played for (at,) in starts)


def stop_booth(proc):
    if proc.poll() is None:
        if os.name == "nt":
            proc.terminate()
        else:
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=8)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            proc.kill()
            proc.wait()
            if isinstance(exc, KeyboardInterrupt):
                raise


@contextlib.contextmanager
def interrupt_on_shutdown():
    with contextlib.ExitStack() as restore:
        if hasattr(signal, "SIGHUP"):
            for sig in (signal.SIGHUP, signal.SIGTERM):
                previous = signal.signal(sig, signal.default_int_handler)
                restore.callback(signal.signal, sig, previous)
        yield


def start_booth(work, cmd, env, transcript):
    env.update(SHOTCAST_FIXTURE_FRAME=str(work / "frame.png"), SHOTCAST_READY_FILE=str(work / "ready"),
               PYTHONPATH=os.pathsep.join(map(str, [ROOT, ROOT / "scoring/src"])), PYTHONUNBUFFERED="1")
    return subprocess.Popen([sys.executable, "-m", "commentator", *cmd, "run"], cwd=work, env=env,
                            start_new_session=os.name != "nt",
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                            stdin=subprocess.DEVNULL, stdout=transcript, stderr=subprocess.STDOUT)


def wait_for(proc, output, label, probe, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"booth exited ({proc.returncode}) waiting for {label}; see {output}")
        if found := probe():
            return found
        time.sleep(0.2)
    raise TimeoutError(f"waiting for {label}; see {output}")


@interrupt_on_shutdown()
def play(work, inputs, db, cmd, env, staging, timeout):
    tee, _ = load_screen(TEE)
    # The recorded tee has a second player's row below Alex. Remove its pixels,
    # not its OCR result: the booth must actually see a solo round.
    x, y, w, h = DEFAULT_REGIONS["others"].to_pixels(*tee.size)
    tee.paste("black", (x, y, x + w, y + h))
    frame = work / "frame.png"
    blank = Image.new("RGB", tee.size)
    show(frame, blank)
    log, dat = inputs / "Player.log", inputs / "currentRound.dat"
    tape = (FIXTURES / "logs" / "3.59.11-two-players-quit" / "output_log.txt").read_text().splitlines()
    append(log, tape[0])
    publish(dat, b"[]")
    entry = drive()
    ready = work / "ready"
    began = time.time()
    output = work / "booth.log"
    with output.open("w") as transcript:
        proc = start_booth(work, cmd, env, transcript)

        def wait(label, probe, seconds=timeout):
            return wait_for(proc, output, label, probe, seconds)

        rid = None
        failure = None

        def uploaded():
            if rid is None:
                return not pending_rounds(db, since=began)
            return rows(db, """SELECT 1 FROM round_records r JOIN cloud_uploads u ON u.uuid=r.uuid
                WHERE r.uuid=? AND r.state!='in_progress' AND u.revision=1""", (rid,))

        try:
            wait("booth readiness", ready.exists)
            if staging:
                # The paired engine starts off air. Its first successful allowance sync
                # switches commentary on; the CLI's earlier "On air" greeting does not.
                wait("paired allowance sync", lambda: ": Booth on air\n" in output.read_text(errors="replace"))
            append(log, *tape[1:3])
            show(frame, tee)
            opened = wait("opening tee", lambda: rows(db, """
                SELECT uuid FROM round_records WHERE kind='round' AND state='in_progress'
                AND started_at >= ? AND course='Paynes Valley'""", (began,)))
            [(rid,)] = opened
            if staging:
                print(f"Round {rid}: admission/charging is UNVERIFIED by this tool; check server-side.", flush=True)
            if rows(db, "SELECT name FROM round_slots WHERE round_uuid=?", (rid,)) != [("Alex",)]:
                raise RuntimeError("expected only Alex at the tee; refusing to fire")
            if rows(db, "SELECT 1 FROM shots WHERE record_uuid=?", (rid,)):
                raise RuntimeError("not a fresh opening tee; refusing to fire")
            if staging and rows(db, "SELECT 1 FROM lines WHERE record_uuid=?", (rid,)):
                raise RuntimeError("paired commentary before play; refusing to fire")
            append(log, *tape[3:5])
            time.sleep(1.2)  # impact snapshot precedes the write at rest
            publish(dat, json.dumps([entry]).encode())
            wait("the drive matched to GSPro's file", lambda: rows(db, """
                SELECT 1 FROM shots s JOIN shot_tracks t ON t.shot_id=s.id JOIN round_slots p ON p.slot_id=s.slot_id
                WHERE s.record_uuid=? AND t.gspro_shot_id=? AND s.player='Alex' AND NOT s.mulligan
                AND NOT s.is_putt AND p.round_uuid=s.record_uuid AND p.name='Alex'""", (rid, entry["ShotID"])))
            if staging:
                wait("opener audio playback", lambda: opener_played(db, rid, output))
            else:
                wait("aired shot", lambda: rows(db, """
                    SELECT 1 FROM lines WHERE record_uuid=? AND kind='shot' AND aired_at IS NOT NULL""", (rid,)))
            # Real GSPro pickup: take the played stroke back in the score only, write
            # the cap less one, then add the conceding stroke. There is no second fire.
            append(log, tape[7], *[f"ActivePlayer: 0  currentHole: 0  strokes: {delta}  Previous Score: {prev}"
                                   for delta, prev in [(-1, 1), (7, 0), (1, 7)]],
                   "Round Is Complete", '[{"par":4,"active":true}]')
            show(frame, blank)
            card = wait("finished scorecard", lambda: rows(db, """
                SELECT scores,players FROM rounds JOIN round_records ON uuid=round_uuid
                WHERE uuid=? AND state='finished' AND holes_played=1""", (rid,)))
            if (len(card) != 1 or json.loads(card[0][0]) != {"1": 8} or json.loads(card[0][1]) != ["Alex"]
                    or rows(db, "SELECT count(*) FROM shots WHERE record_uuid=?", (rid,)) != [(1,)]):
                raise RuntimeError(f"wrong card or stroke count for {rid}; see {output}")
            if staging:
                wait("upload of this round", uploaded, 240)
            return rid
        except (Exception, KeyboardInterrupt) as exc:
            failure = exc
            if staging:
                scope = rid if rid is not None else "rounds started during this run"
                try:
                    try:
                        show(frame, blank)
                    except OSError as cleanup:
                        failure.add_note(f"Could not clear the tee: {cleanup}")
                    append(log, "End Round Button Click")
                    wait(f"quit and upload of {scope}", uploaded, 240)
                except (OSError, RuntimeError, sqlite3.Error, KeyboardInterrupt) as cleanup:
                    failure.add_note(f"Staging cleanup for {scope} failed: {cleanup}")
            raise
        finally:
            try:
                stop_booth(proc)
            except OSError as cleanup:
                if failure is None:
                    raise
                failure.add_note(f"Could not stop booth {proc.pid}: {cleanup}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("local", "staging"), default="local")
    parser.add_argument("--work-dir", type=Path, help="new private directory; never an existing one")
    parser.add_argument("--model", default="llama3.2")
    parser.add_argument("--ollama-port", type=int, default=11434)
    parser.add_argument("--allowlist", type=Path)
    parser.add_argument("--hole-budget", type=int)
    parser.add_argument("--player-budget", type=int)
    parser.add_argument("--fault", choices=("back-nine", "water-drop", "hidden-hud", "quit",
                                           "booth-restart", "gspro-restart", "first-tee-restart", "scripted-nine"))
    parser.add_argument("--replay-round", nargs=2, metavar=("DB", "UUID"))
    parser.add_argument("--recording", type=Path)
    parser.add_argument("--holes", choices=["1-9"])
    parser.add_argument("--setup-at", nargs=3, type=float, metavar=("PLAYERS", "MATCH", "LOAD"))
    parser.add_argument("--session-start", type=float, metavar="EPOCH",
                        help="if omitted, interpret rec-YYYYMMDD-HHMMSS in this machine's local time")
    parser.add_argument("--video-offset", type=float, help="seconds to add to DB time minus recording epoch")
    parser.add_argument("--game-crop", help="game viewport W:H:X:Y inside the recorded frame")
    args = parser.parse_args(argv)
    if args.fault:
        staged = args.fault == "scripted-nine" and args.mode == "staging"
        if (args.mode != "local" and not staged) or any(x is not None for x in (
                args.replay_round, args.recording, args.holes, args.setup_at, args.session_start,
                args.video_offset, args.game_crop)) or (not staged and any(x is not None for x in (
                    args.allowlist, args.hole_budget, args.player_budget))):
            parser.error("fault tapes are local only (scripted-nine may run on staging); no recording options")
        from tools.fake_gspro_faults import run_fault

        return run_fault(args.fault, args.work_dir, staging=args if staged else None)
    if args.replay_round:
        if args.mode != "local" or any(x is not None for x in (args.allowlist, args.hole_budget, args.player_budget)):
            parser.error("recorded replay is local only; no staging profile or budget")
        if not args.recording or not args.setup_at:
            parser.error("recorded replay requires --recording and --setup-at")
        from tools.fake_gspro_replay import replay

        return replay(args)
    if any(x is not None for x in (args.recording, args.holes, args.setup_at, args.session_start,
                                   args.video_offset, args.game_crop)):
        parser.error("recording options require --replay-round")
    with contextlib.ExitStack() as held:
        return run(args, held)


def new_work_dir(path):
    if path is None:
        return Path(tempfile.mkdtemp(prefix="fake-gspro-"))
    work = path.resolve()
    work.mkdir(mode=0o700)
    return work


def open_staging(args, held, budget=(1, 1)):
    if os.environ.get(cloud.PREVIEW_ENV) != "1" or not args.allowlist:
        raise ValueError("staging requires preview and an explicit --allowlist")
    prof = cloud.locate()
    allowed = json.loads(args.allowlist.read_text())
    check_target(prof, allowed, args.hole_budget, args.player_budget, budget)
    # Don't drive anyone else's running booth. The child takes and rechecks its own lock.
    held.enter_context(cloud.running(prof, "tray", wait=0))
    with cloud.running(prof, "run", wait=0) as locked:
        check_target(locked, allowed, args.hole_budget, args.player_budget, budget)
        inputs = staging_inputs(locked)
        if args.work_dir and args.work_dir.resolve() == inputs.resolve():
            raise ValueError("staging work dir must be separate from fake-gspro-input")
        work = new_work_dir(args.work_dir)
        inputs.mkdir(mode=0o700)
    env = dict(os.environ)
    env[cloud.EXPECT_ENV] = cloud.expectation(prof)
    return prof, inputs, work, env


def run(args, held):
    staging = args.mode == "staging"
    env = dict(os.environ)
    if staging:
        prof, inputs, work, env = open_staging(args, held)
        db, cmd = prof.db, []
    else:
        if any(x is not None for x in (args.allowlist, args.hole_budget, args.player_budget)):
            raise ValueError("staging options are not local-mode inputs")
        env.pop(cloud.PREVIEW_ENV, None)
        env[cloud.EXPECT_ENV] = "self-hosted"
        work = new_work_dir(args.work_dir)
    print(f"Booth artifacts: {work}", flush=True)
    if not staging:
        # A future always-enabled build also sees an empty local home, not the owner's profile.
        env.update(HOME=str(work), LOCALAPPDATA=str(work), NO_PROXY="127.0.0.1,localhost")
        inputs = work
        config = work / "config.yaml"
        config.write_text(json.dumps(local_config(inputs, args.ollama_port, args.model)))
        db, cmd = work / "logs/season.db", ["-c", str(config)]
    rid = play(work, inputs, db, cmd, env, staging, timeout=120)
    print(f"{rid}: Alex, hole 1, one file-matched drive, commentary aired, pickup for 8")
    return rid


if __name__ == "__main__":
    main()
