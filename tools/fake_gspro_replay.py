"""Private recorded-round input and oracle for tools.fake_gspro_round (front nine, alternate shot).

The backup supplies the sampled world-space paths, not GSPro's original file revisions or log.
Only physical strikes get a fire and a new ShotID. Penalties and concessions advance the shared
score; the DB can contain gimme rows backfilled long after the card. Keep those in the oracle.
The HLS player shows the game viewport at 1080p for OCR; it doesn't synthesize or label pixels.
"""

from collections import Counter
import contextlib
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid

from commentator import cloud
from commentator.round_file import CLUBS, SURFACES
from commentator.sources.gspro_log import M_TO_YD
from tools.fake_gspro_round import (
    ROOT, append, interrupt_on_shutdown, local_config, new_work_dir, publish, rows, start_booth,
    stop_booth, wait_for,
)

NINE = range(1, 10)
CARD_ONLY = 5


def hole_no(label):
    if not (m := re.match(r"Hole (\d+)\b", label or "")):
        raise ValueError("unrecognized hole label")
    return int(m[1])


@dataclass
class Nine:
    course: str
    folder: str
    slots: list[sqlite3.Row]
    shots: list[dict]
    scores: dict[int, int]
    pars: dict[int, int]
    pins: dict[int, tuple[float, float, float]]
    markers: dict[int, tuple[float, float, float, float] | None]
    started: float


def load_nine(db, rid):
    # A backup, not a live WAL database. Don't even create SQLite sidecars beside it.
    with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as c:
        c.row_factory = sqlite3.Row
        rec = c.execute("""SELECT r.*,folder FROM round_records r JOIN round_folders ON uuid=record_uuid
                           WHERE uuid=? AND kind='round' AND state='finished'""", (rid,)).fetchone()
        if not rec:
            raise ValueError("expected a finished source round with a recorded course folder")
        slots = list(c.execute("SELECT * FROM round_slots WHERE round_uuid=? ORDER BY seat", (rid,)))
        cards = list(c.execute("SELECT * FROM rounds WHERE round_uuid=?", (rid,)))
        if (len(cards) != 1 or cards[0]["format"] != "alternate" or [s["seat"] for s in slots] != [0, 1]
                or set(json.loads(cards[0]["players"])) != {s["player"] for s in slots}):
            raise ValueError("stage 2 requires a two-player alternate-shot card and both named seats")
        card = cards[0]
        scores, pars = ({int(h): v for h, v in json.loads(card[k]).items() if int(h) in NINE}
                        for k in ("scores", "hole_pars"))
        shots = [dict(s) for s in c.execute("""
            SELECT s.*,p.seat,p.name, t.land_x,t.land_y,t.land_z,t.end_x,t.end_y,t.end_z,t.flight,t.flight_s,t.roll
            FROM shots s LEFT JOIN round_slots p ON p.slot_id=s.slot_id AND p.round_uuid=s.record_uuid
            LEFT JOIN shot_tracks t ON t.shot_id=s.id WHERE s.record_uuid=? ORDER BY s.ts,s.id""", (rid,))
                 if hole_no(s["hole"]) in NINE]
        if scores.keys() != set(NINE) or pars.keys() != set(NINE) or {hole_no(s["hole"]) for s in shots} != set(NINE):
            raise ValueError("incomplete source front nine")
        for s in shots:
            if s["seat"] is None or s["mulligan"] or (s["outcome"] != "gimme" and
                    (not s["ball_speed"] or s["start_x"] is None or s["end_x"] is None or not s["rest_ts"])):
                raise ValueError(f"cannot reconstruct hole {hole_no(s['hole'])}, seat {s['seat']} from recorded track")
        pins = {h: (x, y, z) for h, x, y, z in c.execute("""SELECT hole,pin_x,pin_y,pin_z FROM hole_layouts
            WHERE session_id=? AND course=? AND ts BETWEEN ? AND ? ORDER BY ts""",
            (rec["session_id"], rec["course"], rec["started_at"], rec["ended_at"] + 5))}
        # An older cached map is not evidence of the tee/pin positions in this recording.
        markers = source_markers(c, rec)
        return Nine(rec["course"], rec["folder"], slots, shots, scores, pars, pins, markers, rec["started_at"])


def source_markers(conn, rec):
    return {h: tuple(xy) for h, *xy in conn.execute("""
        SELECT hole,ball_x,ball_y,pin_x,pin_y FROM hole_images WHERE course=? COLLATE NOCASE AND hole BETWEEN 1 AND 9
        AND session_id=? AND ts BETWEEN ? AND ?""",
        (rec["course"], rec["session_id"], rec["started_at"], rec["ended_at"])) if None not in xy}


def frame_times(ts, rest, epoch, offset):
    """Video seconds. Offset is positive when the stream shows the sim later than its wall clock."""
    fire = ts - epoch + offset
    stopped = rest - epoch + offset
    if fire < 4 or stopped < fire:
        raise ValueError("shot outside recording or rest precedes impact")
    return {"address": fire - 4, "impact": fire, "rest": stopped, "card": stopped + 5}


def show_recording(frame, src, at, crop, moving=False):
    view = (f"crop={crop}," if crop else "") + "scale=-2:1080"
    base = ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,crypto",
            "-ss", f"{at:.3f}", "-i", str(src), "-an", "-c:v", "png", "-compression_level", "1"]
    if moving:
        # Actual moving grid during the booth's burst, not the same still twenty times.
        progress = subprocess.check_output([*base, "-y", "-vf", f"fps=25,{view},realtime", "-t", "4",
                                            "-progress", "pipe:1", "-update", "1", "-atomic_writing", "1",
                                            str(frame)], timeout=30)
        if re.findall(rb"^frame=(\d+)$", progress, re.M)[-1:] != [b"100"]:
            raise ValueError(f"incomplete four-second address clip at {at:.2f}s")
    else:
        png = subprocess.check_output([*base, "-vf", view, "-frames:v", "1", "-f", "image2pipe", "-"], timeout=30)
        if not png:
            raise ValueError(f"no recorded frame at {at:.2f}s")
        publish(frame, png)


def xyz(point):
    return dict(zip("xyz", point[:3], strict=True))


def round_entry(s, nine, game_id, shot_id):
    h = hole_no(s["hole"])
    start, end = (tuple(s[f"{prefix}_{axis}"] for axis in "xyz") for prefix in ("start", "end"))
    holed = s["outcome"] == "holed"
    dist = (math.dist(start, end) if holed else math.dist(end, nine.pins[h]) if h in nine.pins
            else s["finish_yards"] / M_TO_YD if s["finish_yards"] is not None else None)
    flight = json.loads(s["flight"] or "[]")
    sd = {"isPutt": bool(s["is_putt"]), "isHoled": holed, "pos": [xyz(p) for p in flight],
          "path": [{"pos": xyz(p), "time": p[3]} for p in json.loads(s["roll"] or "[]")]}
    if s["land_x"] is not None:
        sd["tdpoint"] = xyz([s[f"land_{a}"] for a in "xyz"])
    ghost = {k: s[col] for k, col in (("sp", "ball_speed"), ("el", "launch_angle"), ("az", "start_direction"),
             ("ts", "total_spin"), ("sa", "spin_axis"), ("cy", "carry_raw")) if s[col] is not None}

    def code(mapping, value):
        return next((k for k, v in mapping.items() if v == value), None)

    return {"ShotID": shot_id, "RoundID": game_id, "CourseKey": nine.folder, "PlayerName": s["name"],
            "Hole": h - 1, "HoleShot": s["shot_number"], "ShotResult": 0, "HolePar": nine.pars[h],
            "HoleResult": 7 if holed or s["outcome"] == "conceded" else 3, "DistanceToPin": dist,
            "StartingPOS": xyz(start), "EndingPOS": xyz(end), "StartingSurface": code(SURFACES, s["lie_before"]),
            "EndingSurface": code(SURFACES, s["lie_after"]), "ClubIndex": code(CLUBS, s["club"]),
            "BallSpeed": s["ball_speed"], "GhostData": ghost, "activeShot": {"tdTime": s["flight_s"], "sd": sd}}


def fire_lines(s):
    if s["outcome"] == "gimme":
        raise ValueError("a conceded tap-in is not a fire")
    return [" * ------- Shot Fired! ------- *", f"LaunchExt - {'Putting' if s['is_putt'] else 'Regular'} Mode"]


def result_lines(s, entry, last, next_number, withhold=CARD_ONLY):
    h, n, seat = entry["Hole"], entry["HoleShot"], s["seat"]

    def credit(previous):
        return f"ActivePlayer: {seat}  currentHole: {h}  strokes: 1  Previous Score: {previous}"

    if last and h + 1 == withhold:
        return ["Real putt made and all players done - AllPlayersHoledOut"]
    lines = ["Hole out !!!"] if s["outcome"] == "holed" else []
    lines += [credit(n - 1), f"Selecting shot for player: {seat}"]
    if entry["DistanceToPin"] is not None and s["gimme_yards"] is not None:
        lines.append(f"Logging tdist: {entry['DistanceToPin']} and ActiveGameGimmieDistance: "
                     f"{s['gimme_yards'] / M_TO_YD}")
    if s["outcome"] == "conceded":
        lines += ["Select Shot - active user ball is within Gimmie distance", credit(n)]
    elif not last:
        # A re-tee has a penalty stroke, not a second impact.
        lines += [credit(i) for i in range(n, next_number - 1)]
    if last:
        lines.append("Real putt made and all players done - AllPlayersHoledOut")
    return lines


def completion(nine):
    return ["Round Is Complete", json.dumps([{"par": nine.pars[h], "active": True} for h in NINE],
                                            separators=(",", ":"))]


@contextlib.contextmanager
def fixture_model():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/api/chat":
                self.send_error(404)
                return
            request = self.rfile.read(int(self.headers["Content-Length"]))
            text = "Welcome to the broadcast." if b"Open the broadcast:" in request else "The ball is down."
            answer = json.dumps({"lines": [{"speaker": "pbp", "text": text}]})
            body = json.dumps({"message": {"content": answer}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def replay_env(work):
    env = {k: v for k, v in os.environ.items() if k.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}}
    env.pop(cloud.PREVIEW_ENV, None)
    return {**env, "HOME": str(work), "LOCALAPPDATA": str(work), "NO_PROXY": "*", "no_proxy": "*",
            cloud.EXPECT_ENV: "self-hosted"}


def team_card_putts(nine):
    total = 0
    for h, score in nine.scores.items():
        shots = [s for s in nine.shots if hole_no(s["hole"]) == h]
        swings = [s for s in shots if s["outcome"] != "gimme"]
        green = sum(s["lie_before"] == "green" or (s["lie_before"] is None and bool(s["is_putt"])) for s in swings)
        total += green
        # The replay has no pickups. Count strokes on the card beyond the last swing once
        # the ball reached the green, even if the source never materialized a gimme row.
        last = max(swings, key=lambda s: s["shot_number"])
        if (green or any(s["is_putt"] for s in swings) or last["lie_after"] == "green"
                or last["outcome"] == "conceded" or any(s["outcome"] == "gimme" for s in shots)):
            total += max(0, score - last["shot_number"])
    return total


def compare(nine, db, rid, ids):
    problems = []

    def check(label, wanted, got, **location):
        if wanted != got:
            problems.append(dict(check=label, expected=wanted, observed=got, **location))

    def name(s):
        return " ".join(s.casefold().split()) if s else s

    check("roster (seat, display, player)", [(s["seat"], name(s["name"]), s["player"]) for s in nine.slots],
          [(seat, name(display), player) for seat, display, player in rows(db, """
            SELECT seat,name,player FROM round_slots WHERE round_uuid=? ORDER BY seat""", (rid,))])
    played = rows(db, """SELECT p.seat,s.player,s.hole,s.shot_number,s.is_putt,s.outcome,s.mulligan,t.gspro_shot_id
        FROM shots s LEFT JOIN round_slots p ON p.slot_id=s.slot_id AND p.round_uuid=s.record_uuid
        LEFT JOIN shot_tracks t ON t.shot_id=s.id WHERE s.record_uuid=? ORDER BY s.ts,s.id""", (rid,))

    def observed_hole(label):
        try:
            return hole_no(label)
        except ValueError:
            return None

    actual = {key: (seat, player, observed_hole(h), n, putt, out, mul)
              for seat, player, h, n, putt, out, mul, key in played if key}
    check("stored shot rows (including takes and concessions)", len(nine.shots), len(played))
    for s in nine.shots:
        if s["id"] in ids:
            h, n = hole_no(s["hole"]), s["shot_number"]
            check(f"swing {n} (seat, player, hole, stroke, putt, outcome, mulligan)",
                  (s["seat"], s["player"], h, n, s["is_putt"], s["outcome"], 0),
                  actual.get(ids[s["id"]]), hole=h, seat=s["seat"])
    want = Counter((s["seat"], s["player"], hole_no(s["hole"]), s["shot_number"])
                   for s in nine.shots if s["outcome"] == "gimme")
    got = Counter((seat, p, observed_hole(h), n) for seat, p, h, n, _, out, mul, _ in played
                  if not mul and out == "gimme")
    for key in want.keys() | got.keys():
        seat, player, h, n = key
        check(f"gimme stroke {n} for {player}", want[key], got[key], hole=h, seat=seat)
    cards = rows(db, """SELECT format,players,holes,holes_played,complete,gross,scores,hole_pars,putts FROM rounds
                        WHERE round_uuid=?""", (rid,))
    check("number of team cards", 1, len(cards))
    for fmt, players, holes, finished, complete, gross, scores, pars, putts in cards:
        check("team card", ("alternate", sorted(s["player"] for s in nine.slots), 9, 9, 1, sum(nine.scores.values())),
              (fmt, sorted(json.loads(players or "[]")), holes, finished, complete, gross))
        check("team card putts", team_card_putts(nine), putts)
        for label, expected, data in (("score", nine.scores, scores), ("par", nine.pars, pars)):
            got = {int(h): v for h, v in json.loads(data or "{}").items()}
            for h in expected.keys() | got.keys():
                check(label, expected.get(h), got.get(h), hole=h)
    check("aired local commentary", True, bool(rows(db, """SELECT 1 FROM lines WHERE record_uuid=?
          AND kind='shot' AND aired_at IS NOT NULL LIMIT 1""", (rid,))))
    markers = {h: xy for h, *xy in rows(db, """SELECT hole,ball_x,ball_y,pin_x,pin_y FROM hole_images
        WHERE course=? COLLATE NOCASE AND hole BETWEEN 1 AND 9""", (nine.course,))}
    verified = 0
    for h in NINE:
        expected = nine.markers.get(h)
        got = markers.get(h)
        if expected is None:
            check("complete tee minimap", True, got is not None and None not in got, hole=h)
            continue
        if got is None or any(v is None or abs(v - e) > 0.02 for e, v in zip(expected, got)):
            check("tee minimap (2% tolerance)", expected, got, hole=h)
        else:
            verified += 1
    totals = {}
    for s in nine.slots:
        seat = s["seat"]
        expected = [x for x in nine.shots if x["seat"] == seat]
        got = [x for x in played if x[0] == seat and not x[6]]
        totals[seat] = {"expected_rows_putts": [len(expected), sum(x["is_putt"] for x in expected)],
                        "actual_rows_putts": [len(got), sum(x[4] for x in got)]}
        check("row/putt totals", totals[seat]["expected_rows_putts"], totals[seat]["actual_rows_putts"], seat=seat)
    unchecked = sum(nine.markers.get(h) is None for h in NINE)
    return {"mismatches": problems, "by_seat": totals, "expected_scores": nine.scores,
            "observed_scores": [json.loads(c[6] or "{}") for c in cards], "file_matches": len(actual),
            "tee_maps": sorted(markers), "markers_verified": verified, "markers_checked": len(NINE) - unchecked,
            "markers_unchecked": unchecked}


def play_nine(work, inputs, db, src, nine, epoch, args, cmd, env):
    log, dat = inputs / "Player.log", inputs / "currentRound.dat"
    output, frame = work / "booth.log", work / "frame.png"
    state = ""

    def show_at(at, label, moving=False):
        nonlocal state
        state = f"{label} (frame {at:.2f}s)"
        show_recording(frame, src, at, args.game_crop, moving)

    swings = [s for s in nine.shots if s["outcome"] != "gimme"]
    game_id = uuid.uuid4().int % 2**31
    ids = {s["id"]: str(uuid.uuid4()) for s in swings}
    entries = []
    append(log, "GSPro Version: 3.59.11 PUBLIC BETA")
    publish(dat, b"[]")
    players, match, load = args.setup_at
    show_at(players, "PLAYERS")
    ocr_score = None
    began = time.monotonic()
    with output.open("w") as transcript, contextlib.ExitStack() as held:
        proc = start_booth(work, cmd, env, transcript)
        held.callback(stop_booth, proc)

        def wait(label, probe, seconds=90):
            return wait_for(proc, output, f"{label} at {state}", probe, seconds)

        def logged(text):
            return text in output.read_text(errors="replace")

        wait("booth readiness", (work / "ready").exists)
        append(log, f"Selected Course: {nine.folder}")
        wait("setup roster", lambda: logged(" (raw slots "))
        time.sleep(2)  # second consecutive roster read
        show_at(match, "MATCH")
        wait("game mode", lambda: logged("Setup MATCH SETTINGS tab: game mode"))
        show_at(load, "load")
        append(log, f"Loading course {nine.course}")
        time.sleep(3)
        for i, s in enumerate(swings):
            h, n = hole_no(s["hole"]), s["shot_number"]
            times = frame_times(s["ts"], s["rest_ts"], epoch, args.video_offset or 0)
            last = i + 1 == len(swings) or hole_no(swings[i + 1]["hole"]) != h
            label = f"hole {h} seat {s['seat']} shot {n}"
            show_at(times["address"], f"{label} address", moving=bool(s["is_putt"]))
            if i == 0:
                [(rid,)] = wait("opening tee", lambda: rows(db, """SELECT uuid FROM round_records
                    WHERE kind='round' AND state='in_progress' AND course=?""", (nine.course,)))
            if not s["is_putt"]:
                time.sleep(4)  # address through two HUD polls and settle; the putt clip already did this
            show_at(times["impact"], f"{label} impact")
            append(log, *fire_lines(s))
            time.sleep(max(1.2, times["rest"] - times["impact"]))  # preserve the ball-in-flight and putt clocks
            entry = round_entry(s, nine, game_id, ids[s["id"]])
            entries.append(entry)
            show_at(times["rest"], f"{label} rest")
            publish(dat, json.dumps(entries, separators=(",", ":")).encode())
            append(log, *result_lines(s, entry, last, None if last else swings[i + 1]["shot_number"]))
            wait("file-matched stroke", lambda: rows(db, """SELECT 1 FROM shot_tracks t JOIN shots s ON s.id=t.shot_id
                 WHERE s.record_uuid=? AND t.gspro_shot_id=?""", (rid, entry["ShotID"])))
            if last:
                show_at(times["card"], f"hole {h} scorecard")
                time.sleep(6)  # card reread interval >5 s
                if h == CARD_ONLY:
                    # Observe the read now, independently of the score eventually stored.
                    try:
                        read = wait("withheld hole score from card OCR", lambda: re.search(
                            rf"Round \d+ scorecard: .*?\b{h}: (\d+)\b", output.read_text(errors="replace")), 15)
                        ocr_score = int(read[1])
                    except TimeoutError:
                        pass  # reported below as a missing OCR score; still check the stored card
                print(f"Hole {h}: played through shot {n}", flush=True)
        append(log, *completion(nine))
        wait("finished nine", lambda: rows(db, """SELECT 1 FROM round_records r JOIN rounds ON round_uuid=r.uuid
             WHERE uuid=? AND state='finished'""", (rid,)))
    minutes = (time.monotonic() - began) / 60
    report = compare(nine, db, rid, ids)
    problems = report["mismatches"]
    if ocr_score != nine.scores[CARD_ONLY]:
        problems.append(dict(check="withheld score OCR", hole=CARD_ONLY, expected=nine.scores[CARD_ONLY], observed=ocr_score))
    for h in re.findall(r"the scorecard read \d+ on hole (\d+) for .*?, GSPro's log says \d+; keeping the log's",
                        output.read_text(errors="replace")):
        problems.append(dict(check="scorecard disagreed with tape", hole=int(h)))
    cards = report["observed_scores"]
    stored = cards[0].get(str(CARD_ONLY)) if len(cards) == 1 else None
    report.update(round=rid, minutes=minutes, fires=len(swings), withheld_hole=CARD_ONLY,
                  ocr_read=ocr_score, stored_score=stored)
    result = work / "result.json"
    result.write_text(json.dumps(report, indent=2))
    print(f"Hole {CARD_ONLY}: OCR read {ocr_score if ocr_score is not None else 'missing'}; "
          f"stored score {stored if type(stored) is int else 'missing'}.", flush=True)
    summary = (f"{minutes:.2f} minutes per nine; {len(swings)} fires; {len(problems)} mismatches; "
               f"minimap coordinates verified {report['markers_verified']}/9 ({report['markers_unchecked']} unchecked)")
    print(summary, flush=True)
    if problems:
        locations = {" ".join(f"{k} {p[k]}" for k in ("hole", "seat") if type(p.get(k)) is int) for p in problems}
        raise AssertionError(f"{summary} ({', '.join(sorted(loc or 'round' for loc in locations))}); see {result}")
    print(f"Private report: {result}", flush=True)
    return rid


@interrupt_on_shutdown()
def replay(args):
    db, rid = args.replay_round
    recording = args.recording.resolve()
    src = recording / "full.m3u8"
    if not src.is_file() or (args.game_crop and not re.fullmatch(r"\d+:\d+:\d+:\d+", args.game_crop)):
        raise ValueError("expected local full.m3u8 and numeric W:H:X:Y game viewport")
    epoch = args.session_start
    if epoch is None:
        epoch = datetime.strptime(recording.name, "rec-%Y%m%d-%H%M%S").timestamp()
    nine = load_nine(Path(db), rid)
    if not 0 <= args.setup_at[0] < args.setup_at[1] < args.setup_at[2] < nine.started - epoch + (args.video_offset or 0):
        raise ValueError("expected ordered PLAYERS, MATCH, LOAD times before the opening tee")
    destination = (args.work_dir or Path(tempfile.gettempdir())).resolve()
    if any(destination.is_relative_to(p) for p in (ROOT, recording, Path(db).resolve().parent)):
        raise ValueError("private work directory must be outside the checkout and source fixture directories")
    work = new_work_dir(args.work_dir)
    print(f"Private replay artifacts: {work}", flush=True)
    league = work / "league.json"
    league.write_text(json.dumps({"teams": [{"name": "Replay", "players": [
        {"name": s["player"], "gspro_name": s["name"]} for s in nine.slots]}]}))
    with fixture_model() as port:
        cfg = local_config(work, port, "fixture")
        cfg["league_file"] = str(league)
        cfg["commentary"]["preround"] = False
        cfg["putt_read"] = {"enabled": True}
        config = work / "config.yaml"
        config.write_text(json.dumps(cfg))
        return play_nine(work, work, work / "logs/season.db", src, nine, epoch, args, ["-c", str(config)], replay_env(work))
