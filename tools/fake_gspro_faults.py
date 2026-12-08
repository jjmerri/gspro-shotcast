"""Short local tapes for `python -m tools.fake_gspro_round --fault NAME`.

Only files and pixels cross into the booth. The oracle reads its output after the
last stroke, including unmatched and out-of-round rows. No private media needed.
"""

import contextlib
import json
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace
import uuid

from PIL import Image, ImageDraw, ImageFont

from commentator.config import DEFAULT_REGIONS, NEW_UI_REGIONS
from commentator.fixtures import load_screen
from tools.fake_gspro_replay import completion, fire_lines, fixture_model, hole_no, replay_env, result_lines, round_entry
from tools.fake_gspro_round import (
    ROOT, TEE, append, interrupt_on_shutdown, local_config, new_work_dir, open_staging, publish, rows, show,
    start_booth, stop_booth, wait_for,
)

VERSION = "GSPro Version: 3.59.11 PUBLIC BETA"
PLAYERS = ("Alex", "Blake")
NINE_BUDGET = (9, 2)  # scripted-nine's holes and players: staging's --hole-budget/--player-budget


def expect(label, observed, expected):
    if observed != expected:
        raise AssertionError(f"{label}: expected {expected!r}, observed {observed!r}")


def club_name(code):
    # GSPro's club box words (hud.CLUB_WORDS reads them back to the code).
    kind = {"W": "Wood", "H": "Hybrid", "I": "Iron"}
    return {"DR": "Driver", "PT": "Putter"}.get(code) or (
        f"{code[0]} Wedge" if code.endswith("W") and code[0].isalpha() else f"{code[0]} {kind[code[1]]}")


def address(player, hole, stroke, pair, hidden=False, club=None):
    image, _ = load_screen(TEE)
    draw = ImageDraw.Draw(image)
    if club and club != "DR":  # the fixture's club box says Driver
        draw.rectangle((30, 906, 146, 944), fill="#0b1a17")
        draw.text((88, 925), club_name(club), anchor="mm", font=ImageFont.load_default(size=26), fill="white")  # 24: OCR misses "3 Wood"
    draw.rectangle((0, 90, 620, 395), fill="black")  # no opponent pixels from the fixture
    if player != "Alex":
        draw.rectangle((39, 27, 290, 63), fill="#001618")
        draw.text((43, 30), player, font=ImageFont.load_default(size=27), fill="white")
    if stroke != 1:
        draw.rectangle((34, 68, 120, 90), fill="#102731")
        draw.text((43, 70), f"Shot {stroke}", font=ImageFont.load_default(size=17), fill="white")
    if hole != 1:
        draw.rectangle((1504, 31, 1560, 89), fill="white")
        draw.text((1530, 60), str(hole), anchor="mm", font=ImageFont.load_default(size=41), fill="black")
    if pair:
        other = PLAYERS[1 - PLAYERS.index(player)]
        for x, text in ((40, other), (160, "391 YDS"), (300, "E")):
            draw.text((x, 111), text, font=ImageFont.load_default(size=21), fill="white")
    if hidden:
        draw.rectangle((0, 0, 620, 100), fill="black")
    return image


def players_setup():
    image = Image.new("RGB", (1920, 1080))
    draw = ImageDraw.Draw(image)
    for region, bg, text in (("setup_players_tab", "#0088ff", ""),
                             ("setup_course", "#627784", "Play Paynes Valley!"),
                             ("setup_slot_1", "#727880", PLAYERS[0]), ("setup_slot_2", "#727880", PLAYERS[1])):
        box = NEW_UI_REGIONS.get(region) or DEFAULT_REGIONS[region]
        x, y, w, h = box.to_pixels(*image.size)
        draw.rectangle((x, y, x + w - 1, y + h - 1), fill=bg)
        draw.text((x + w / 2, y + h / 2), text, anchor="mm", font=ImageFont.load_default(size=24), fill="white")
    return image


def stroke_entries(shot, game, ordinal, player, hole, stroke, wet, *, start=None, end=None, club=None,
                   lie_before=None, ob=False, splash=False, drop=195):
    # A straight 358 m hole. By default the third stroke and its re-hit start at the
    # same drop, five metres short of the splash.
    start = {1: 0, 2: 200, 3: 195}[stroke] if start is None else start
    end = end if end is not None else {"holed": 358, "conceded": 357.4}.get(shot["outcome"], min(330, start + 200))
    speed = 100.0 + ordinal
    putt = shot["is_putt"]
    flight = [[0, 0, start, 0], [0, 0, end - 2, 2]] if putt else [
        [0, 0, start, 0], [0, 12, (end + start) / 2, 1], [0, 0, end - 2, 2]]
    s = dict(shot, name=player, hole=f"Hole {hole}", shot_number=stroke,
             club=club or ("DR" if stroke == 1 else "7I"),
             start_x=0, start_y=0, start_z=start, end_x=0, end_y=0, end_z=end, land_x=0, land_y=0, land_z=end - 2,
             flight=json.dumps(flight), flight_s=2, roll=json.dumps([[0, 0, end - 2, 2], [0, 0, end, 3]]),
             ball_speed=speed, launch_angle=1 if putt else 18, start_direction=0, total_spin=0 if putt else 3200,
             spin_axis=0, carry_raw=0 if putt else (end - 2 - start) * 1.09361,
             lie_before=lie_before or {1: "tee", 2: "fairway", 3: "drop zone"}[stroke],
             lie_after="water" if wet or splash else "rough" if ob else
             "green" if shot["outcome"] or putt or end >= 345 else "fairway")
    course = SimpleNamespace(folder="paynes_valley_gsp", pars={hole: 4}, pins={hole: (0, 0, 358)})
    entry = round_entry(s, course, game, str(uuid.uuid4()))
    if wet or ob:
        # The penalty's own entry: the ball placed at the drop, or back on the tee to re-hit.
        at = dict(x=0, y=0, z=drop if wet else 0)
        copy = dict(entry, ShotID=str(uuid.uuid4()), HoleShot=stroke + 1, ShotResult=2 if wet else 3,
                    StartingPOS=at, EndingPOS=at)
    elif shot["outcome"] == "conceded":
        entry["HoleResult"] = 3  # only the copy is in the cup; both entries carry the struck ball's launch
        copy = dict(entry, ShotID=str(uuid.uuid4()), HoleShot=stroke + 1, HoleResult=7, EndingPOS=dict(x=0, y=0, z=358))
    else:
        return [entry]
    return [entry, copy]


class Tape:
    def __init__(self, work, port, opener, cloud=None):
        # cloud: (input folder, season DB, booth env) of an allowlisted paired staging profile.
        self.work = work
        self.cloud = cloud
        inputs, self.db, self.env = cloud or (work, work / "logs/season.db", None)
        self.frame = work / "frame.png"
        self.log = inputs / "Player.log"
        self.dat = inputs / "currentRound.dat"
        self.blank = Image.new("RGB", (1920, 1080))
        show(self.frame, self.blank)
        append(self.log, VERSION)
        publish(self.dat, b"[]")
        self.config = None
        if not cloud:
            cfg = local_config(work, port, "fixture")
            cfg["commentary"].update(opener=opener, preround=False)
            league = work / "league.json"
            league.write_text('{"teams":[]}')
            cfg["league_file"] = str(league)
            self.config = work / "config.yaml"
            self.config.write_text(json.dumps(cfg))
        self.rounds = []
        self.matches = {}
        self.boots = 0
        self.ordinal = 0
        self.finished = set()
        # A paired profile's DB already holds earlier runs; the oracle reads only rows after these.
        self.floor = rows(self.db, "SELECT coalesce(max(id),0) FROM shots")[0][0] if self.db.exists() else 0
        self.began = rows(self.db, "SELECT coalesce(max(started_at),0) FROM round_records")[0][0] if self.db.exists() else 0

    @contextlib.contextmanager
    def booth(self, *, verbose=False):
        self.boots += 1
        ready = self.work / "ready"
        ready.unlink(missing_ok=True)
        self.output = self.work / f"booth-{self.boots}.log"
        with self.output.open("w") as transcript:
            cmd = ["-c", str(self.config)] if self.config else []
            if verbose:
                cmd.append("-v")
            self.proc = start_booth(self.work, cmd, dict(self.env) if self.cloud else replay_env(self.work),
                                    transcript)
            try:
                self.wait("booth readiness", ready.exists)
                if self.cloud:
                    # The paired engine starts off air until its first allowance sync.
                    self.logged(": Booth on air\n")
                yield
            finally:
                stop_booth(self.proc)

    def wait(self, label, probe):
        return wait_for(self.proc, self.output, label, probe, 90)

    def logged(self, text):
        self.wait(text, lambda: text in self.output.read_text(errors="replace"))

    def tee(self, hole=1, pair=False):
        self.pair = pair
        self.entries = []
        self.game = uuid.uuid4().int % 2**31
        append(self.log, "Selected Course: paynes_valley_gsp")
        if pair:
            show(self.frame, players_setup())
            self.logged("roster ['Alex', 'Blake'] (raw slots")
            time.sleep(2)  # confirm the second roster read before leaving PLAYERS
        append(self.log, "Loading course Paynes Valley",
               *(f"Skipping hole {n}" for n in range(1, hole)))
        show(self.frame, address("Alex", hole, 1, pair))

    def opened(self):
        [(self.rid,)] = self.wait("opening tee", lambda: rows(self.db, """
            SELECT uuid FROM round_records WHERE kind='round' AND state='in_progress' AND course='Paynes Valley'
            AND started_at>?""", (self.began,)))
        self.rounds.append(self.rid)
        expect("opening roster", rows(self.db, "SELECT seat,name FROM round_slots WHERE round_uuid=? ORDER BY seat",
                                      (self.rid,)), list(enumerate(PLAYERS if self.pair else PLAYERS[:1])))

    def opening(self, hole=1, pair=False):
        self.tee(hole, pair)
        self.opened()

    def swing(self, stroke, *, seat=0, hole=1, outcome=None, last=False, wet=False, hidden=False, ob=False,
              splash=False, **where):
        # where: start, end, club, lie_before, drop (stroke_entries). splash: a ball in the
        # water that's taken back before GSPro's penalty lands (the next call is mulligan()).
        player, club = PLAYERS[seat], where.get("club")
        show(self.frame, address(player, hole, stroke, self.pair, club=club))
        time.sleep(4)  # two HUD polls and the setup settle / pre-impact player buffer
        if hidden:
            show(self.frame, address(player, hole, stroke, self.pair, hidden=True, club=club))
        putt = where.get("club") == "PT"
        shot = dict(is_putt=putt, outcome=outcome, seat=seat, gimme_yards=2 if outcome == "conceded" else None)
        [(floor,)] = rows(self.db, "SELECT coalesce(max(id),0) FROM shots")
        append(self.log, *fire_lines(shot))
        time.sleep(3)  # flight and roll; don't publish the stroke at impact
        if hidden:
            self.dat.rename(self.dat.with_name("previousRound.dat"))
            publish(self.dat, b'[{"ShotID":')
            self.logged("Can't read currentRound.dat yet: Expecting value")
        entries = stroke_entries(shot, self.game, self.ordinal, player, hole, stroke, wet, ob=ob, splash=splash,
                                 **where)
        self.ordinal += 1
        entry = entries[0]
        self.entries.extend(entries)
        if wet or splash:
            append(self.log, "Hit_water")
        publish(self.dat, json.dumps(self.entries).encode())
        append(self.log, *result_lines(shot, entry, last, stroke + (2 if wet or ob else 1), withhold=None))
        [(row,)] = self.wait(f"file match, seat {seat} hole {hole} stroke {stroke}", lambda: rows(self.db, """
            SELECT s.id FROM shot_tracks t JOIN shots s ON s.id=t.shot_id
            WHERE t.gspro_shot_id=? AND s.id>? AND s.ball_speed=?""",
            (entry["ShotID"], floor, entry["BallSpeed"])))
        self.matches[row] = entry["ShotID"]
        if last:
            score = stroke + (outcome == "conceded")
            self.logged(f"{player} scored {score} on hole {hole} (GSPro's log)")
        return row

    def mulligan(self, stroke, *, seat=0, hole=1):
        # GSPro marks the taken-back entry and logs the stroke removed before the re-hit.
        self.entries[-1]["ShotResult"] = 1
        publish(self.dat, json.dumps(self.entries).encode())
        append(self.log, f"ActivePlayer: {seat}  currentHole: {hole - 1}  strokes: -1  Previous Score: {stroke}")

    def finish(self, holes):
        show(self.frame, self.blank)
        append(self.log, *completion(SimpleNamespace(pars=dict.fromkeys(holes, 4))))
        self.wait("finished round", lambda: rows(self.db, """
            SELECT 1 FROM round_records WHERE uuid=? AND state='finished'""", (self.rid,)))
        self.finished.add(self.rid)

    def uploaded(self, rid):
        wait_for(self.proc, self.output, f"upload of {rid}", lambda: rows(self.db, """SELECT 1 FROM round_records r
            JOIN cloud_uploads u ON u.uuid=r.uuid WHERE r.uuid=? AND r.state!='in_progress' AND u.revision>=1""",
            (rid,)), 240)

    def drained(self, quit=False):
        # Every round this run started (its UUID known or not) closed and uploaded. quit: End Round again
        # for one still in progress, as a round the booth opened after the last quit would be.
        start = time.monotonic()
        sent = [start]

        def done():
            live = rows(self.db, """SELECT r.state='in_progress' FROM round_records r
                LEFT JOIN cloud_uploads u ON u.uuid=r.uuid WHERE r.kind='round' AND r.started_at>?
                AND (r.state='in_progress' OR coalesce(u.revision,0)=0)""", (self.began,))
            if quit and any(open_ for (open_,) in live) and time.monotonic() - sent[0] > 10:
                append(self.log, "End Round Button Click")
                sent[0] = time.monotonic()
            return not live and (not quit or time.monotonic() - start > 10)  # a queued start commits
        wait_for(self.proc, self.output, "this run's rounds closed and uploaded", done, 240)

    def quit(self):
        show(self.frame, self.blank)
        append(self.log, "End Round Button Click")
        self.closed()

    def closed(self):
        self.wait("stored round end", lambda: rows(self.db, """
            SELECT 1 FROM round_records WHERE uuid=? AND state!='in_progress'""", (self.rid,)))

    def shots(self, wanted):
        # Query ALL rows, not just matches: a phantom penalty, replay from backlog or
        # an orphan in practice must fail too. A gimme has a row but no physical track.
        stored = rows(self.db, """SELECT s.id,s.record_uuid,s.player,p.name,s.hole,s.shot_number,s.mulligan,
            s.outcome,s.is_putt,s.ball_speed,t.gspro_shot_id FROM shots s LEFT JOIN round_slots p
            ON p.round_uuid=s.record_uuid AND p.slot_id=s.slot_id LEFT JOIN shot_tracks t ON t.shot_id=s.id WHERE s.id>? ORDER BY s.id""", (self.floor,))
        actual = []
        for row, rid, player, slot, hole, n, mul, out, putt, speed, track in stored:
            if out == "gimme":
                expect("concession (putt, launch, track)", (putt, speed, track), (1, None, None))
            elif not mul:
                expect(f"file match retained on row {row}", track is not None and track == self.matches.get(row), True)
            actual.append((None if out == "gimme" else row, self.rounds.index(rid) + 1 if rid in self.rounds else None,
                           player, slot, hole_no(hole), n, mul))
        expect("shots (matched row, round, player, slot name, course hole, stroke, mulligan)", actual,
               [(row, rnd, p, p, h, n, mul) for row, rnd, p, h, n, mul in wanted])

    def card(self, expected):
        actual = [(p, json.loads(scores), gross, played, complete, pen) for p, scores, gross, played, complete, pen
                  in rows(self.db, """SELECT side,scores,gross,holes_played,complete,penalties FROM rounds
                      WHERE round_uuid=? ORDER BY side""", (self.rid,))]
        expect("stored cards (side, scores, gross, holes played, complete, penalties)", actual, expected)


def back_nine(t):
    t.opening(hole=10, pair=True)
    a = t.swing(1, hole=10, outcome="holed")
    b = t.swing(1, hole=10, seat=1, outcome="conceded", last=True)
    t.quit()
    t.shots([(a, 1, "Alex", 10, 1, 0), (b, 1, "Blake", 10, 1, 0), (None, 1, "Blake", 10, 2, 0)])
    t.card([("Alex", {"10": 1}, 1, 1, 0, 0), ("Blake", {"10": 2}, 2, 1, 0, 0)])
    t.logged("after 1 of 9 holes")


def water_drop(t):
    t.opening()
    wet = t.swing(1, wet=True)
    taken = t.swing(3)
    t.entries[-1]["ShotResult"] = 1
    publish(t.dat, json.dumps(t.entries).encode())
    append(t.log, "ActivePlayer: 0  currentHole: 0  strokes: -1  Previous Score: 3")
    rehit = t.swing(3, outcome="conceded", last=True)
    t.quit()
    t.shots([(wet, 1, "Alex", 1, 1, 0), (taken, 1, "Alex", 1, 3, 1), (rehit, 1, "Alex", 1, 3, 0),
             (None, 1, "Alex", 1, 4, 0)])
    t.card([("Alex", {"1": 4}, 4, 1, 0, 1)])


def hidden_hud(t):
    t.opening(pair=True)
    a = t.swing(1)
    b = t.swing(1, seat=1, hidden=True)
    t.quit()
    t.shots([(a, 1, "Alex", 1, 1, 0), (b, 1, "Blake", 1, 1, 0)])
    t.logged("player box hidden at impact on 1 of 2")


def quit_mid_round(t):
    t.opening()
    first = t.swing(1, outcome="holed", last=True)
    second = t.swing(1, hole=2)
    t.quit()
    t.shots([(first, 1, "Alex", 1, 1, 0), (second, 1, "Alex", 2, 1, 0)])
    t.card([("Alex", {"1": 1}, 1, 1, 0, 0)])
    t.logged("quit early in GSPro")


def booth_restart(t):
    with t.booth():
        t.opening()
        openers = t.wait("first aired opener", lambda: rows(t.db, """
            SELECT id FROM lines WHERE record_uuid=? AND kind='opener' AND aired_at IS NOT NULL""", (t.rid,)))
        expect("one fixture opener before restart", len(openers), 1)
        first = t.swing(1)
        show(t.frame, address("Alex", 1, 2, False))
    with t.booth():
        t.logged("joined mid-round")
        second = t.swing(2, outcome="holed", last=True)
        t.quit()
    t.shots([(first, 1, "Alex", 1, 1, 0), (second, 1, "Alex", 1, 2, 0)])
    expect("unchanged opener rows across restart", rows(t.db, "SELECT id FROM lines WHERE kind='opener'"), openers)
    spoken = sum(len(re.findall(r"commentator\.speech: Speaking \[[^]]+\]: Welcome to the broadcast\.$",
                                (t.work / f"booth-{boot}.log").read_text(), re.MULTILINE)) for boot in (1, 2))
    expect("spoken fixture openers across restart", spoken, 1)
    t.card([("Alex", {"1": 2}, 2, 1, 0, 0)])


def gspro_restart(t):
    t.opening()
    first = t.swing(1)
    show(t.frame, address("Alex", 1, 2, False))
    time.sleep(5)  # let the booth settle on Shot 2 before GSPro restarts
    show(t.frame, t.blank)
    publish(t.dat, b"[]")
    publish(t.log, (VERSION + "\n").encode())  # new, shorter Player.log, no End Round
    t.closed()
    t.logged("GSPro restarted before it was complete")
    t.card([])
    time.sleep(6)  # menu through multiple HUD polls, then the same course/player/opening tee
    t.opening()
    second = t.swing(1)
    t.quit()
    t.shots([(first, 1, "Alex", 1, 1, 0), (second, 2, "Alex", 1, 1, 0)])
    t.card([])


def first_tee_restart(t):
    t.opening()
    t.quit()  # End Round on the opening tee, without a swing
    t.shots([])
    t.card([])
    time.sleep(6)
    t.tee()
    time.sleep(8)  # allow the identical opening tee to start the next round before impact
    drive = t.swing(1)
    owner = rows(t.db, """SELECT r.kind FROM shots s JOIN round_records r ON r.uuid=s.record_uuid
                          WHERE s.id=?""", (drive,))
    if owner == [("practice",)]:
        return "identical opening tee was dropped; the file-matched drive belongs to practice"
    expect("record owning the next drive", owner, [("round",)])
    t.opened()
    t.quit()
    t.shots([(drive, 2, "Alex", 1, 1, 0)])
    t.card([])


# Two players, nine par-4 holes. Each stroke: "CLUB START-END [holed|conceded|water|ob|mulligan|splash]".
# water/ob draw a penalty (the next stroke is +2: from the drop, or re-teed); mulligan takes the
# stroke back and re-hits it; splash is a ball in the water taken back before GSPro's penalty lands.
NINE_SCRIPT = {
    1: (["DR 0-250", "9I 250-352", "PT 352-358 holed"], ["DR 0-240", "8I 240-356.5 conceded"]),
    2: (["DR 0-200 water", "7I 195-356.5 conceded"], ["DR 0-180 ob", "DR 0-245", "PW 245-352", "PT 352-358 holed"]),
    3: (["DR 0-150 mulligan", "DR 0-260", "PW 260-358 holed"], ["3W 0-230", "7I 230-340", "PT 340-356.5 conceded"]),
    4: (["5H 0-210", "6I 210-345", "PT 345-358 holed"], ["DR 0-200 splash", "DR 0-255", "GW 255-356.5 conceded"]),
    5: (["DR 0-270", "SW 270-358 holed"], ["DR 0-235", "4I 235-300", "SW 300-350 mulligan", "SW 300-356.5 conceded"]),
    6: (["2H 0-220", "7I 220-350", "PT 350-356.5 conceded"], ["DR 0-200 water", "6I 195-345", "PT 345-358 holed"]),
    7: (["DR 0-255", "8I 255-357 conceded"], ["DR 0-250", "9I 250-320 mulligan", "9I 250-352", "PT 352-358 holed"]),
    8: (["DR 0-170 ob", "3W 0-240", "9I 240-356.5 conceded"], ["DR 0-260", "PW 260-358 holed"]),
    9: (["DR 0-250", "GW 250-356.5 conceded"], ["DR 0-245", "8I 245-350", "PT 350-358 holed"]),
}


def scripted_nine(t, script=NINE_SCRIPT):
    holes, seats = NINE_BUDGET
    if list(script) != list(range(1, holes + 1)) or any(len(plays) != seats for plays in script.values()):
        raise ValueError(f"the script must be holes 1-{holes} for {seats} players (the staging budget)")
    t.opening(pair=True)
    wanted, cards, clubs = [], {p: ({}, [0]) for p in PLAYERS}, {}
    for hole, plays in script.items():
        if hole != 1:
            show(t.frame, address("Alex", hole, 1, True))
            time.sleep(6)  # the next tee through several HUD polls
        for seat, strokes in enumerate(plays):
            player, n, lie = PLAYERS[seat], 1, "tee"
            for i, step in enumerate(strokes):
                club, span, *flag = step.split()
                start, end = map(float, span.split("-"))
                kind = flag[0] if flag else None
                outcome = kind if kind in ("holed", "conceded") else None
                row = t.swing(n, seat=seat, hole=hole, outcome=outcome, club=club, start=start, end=end,
                              lie_before=lie, wet=kind == "water", ob=kind == "ob", splash=kind == "splash",
                              last=seat == len(plays) - 1 and i == len(strokes) - 1)
                wanted.append((row, 1, player, hole, n, int(kind in ("mulligan", "splash"))))
                clubs[row] = club
                if kind in ("mulligan", "splash"):
                    t.mulligan(n, seat=seat, hole=hole)
                    continue
                if kind == "conceded":
                    wanted.append((None, 1, player, hole, n + 1, 0))
                cards[player][1][0] += kind in ("water", "ob")
                lie = ("drop zone" if kind == "water" else "tee" if kind == "ob"
                       else "green" if end >= 345 else "fairway")
                n += 2 if kind in ("water", "ob") else 1
            cards[player][0][str(hole)] = n - 1 + (kind == "conceded")
    t.finish(script)
    t.shots(wanted)
    expect("clubs read off the HUD", dict(rows(t.db, f"""SELECT id,club FROM shots
        WHERE id IN ({",".join("?" * len(clubs))})""", tuple(clubs))), clubs)
    # The stored club can come from the file's when the screen read none; the HUD's own read is in the transcript.
    expect("clubs the HUD read at impact, in order", re.findall(r"\] impact HUD .* club ([^,]+),", t.output.read_text(
        errors="replace")), [step.split()[0] for plays in script.values() for strokes in plays for step in strokes])
    t.card([(p, scores, sum(scores.values()), len(scores), 1, pen) for p, (scores, [pen]) in cards.items()])
    expect("fairways hit (side, hit, tries)", rows(t.db, """SELECT side,fir_hit,fir_tries FROM rounds
        WHERE round_uuid=? ORDER BY side""", (t.rid,)), [(p, 7, 9) for p in PLAYERS])
    return None


@interrupt_on_shutdown()
def run_fault(name, path=None, staging=None):
    # staging: the CLI's args; open_staging checks the allowlist and budget, holds the profile's
    # locks for the run and makes the work dir. Only scripted-nine runs there.
    path = staging.work_dir if staging else path
    if (path or Path(tempfile.gettempdir())).resolve().is_relative_to(ROOT):
        raise ValueError("fault work directory must be outside the checkout")
    with contextlib.ExitStack() as held:
        cloud = None
        if staging:
            if name != "scripted-nine":
                raise ValueError("only scripted-nine runs on staging")
            prof, inputs, path, env = open_staging(staging, held, NINE_BUDGET)
            cloud = (inputs, prof.db, env)
        return _run_fault(name, path, cloud)


def _run_fault(name, path, cloud):
    if cloud:
        work = path
    else:
        work = new_work_dir(path)
    print(f"Private fault artifacts: {work}", flush=True)
    expected_failure = None
    try:
        with fixture_model() as port:
            t = Tape(work, port, opener=name == "booth-restart", cloud=cloud)
            if name == "booth-restart":
                booth_restart(t)
            else:
                with t.booth(verbose=name == "hidden-hud"):
                    try:
                        expected_failure = {"back-nine": back_nine, "water-drop": water_drop,
                                            "hidden-hud": hidden_hud, "quit": quit_mid_round,
                                            "gspro-restart": gspro_restart, "first-tee-restart": first_tee_restart,
                                            "scripted-nine": scripted_nine}[name](t)
                        if cloud:
                            t.drained()
                            for rid in t.rounds:
                                t.uploaded(rid)
                                print(f"Round {rid}: uploaded; check its admission and charge server-side.",
                                      flush=True)
                    except (Exception, KeyboardInterrupt) as exc:
                        if cloud:
                            try:
                                with contextlib.suppress(OSError):
                                    show(t.frame, t.blank)  # no tee left up to open another round
                                append(t.log, "End Round Button Click")
                                t.drained(quit=True)
                            except (Exception, KeyboardInterrupt) as cleanup:
                                exc.add_note(f"Staging cleanup of this run's rounds failed: {cleanup}")
                        raise
            expect("round records", rows(t.db, """SELECT uuid,state FROM round_records
                WHERE kind='round' AND started_at>? ORDER BY started_at""", (t.began,)),
                   [(r, "finished" if r in t.finished else "abandoned") for r in t.rounds])
    except Exception:
        print(f"FAIL {name}; see {work}", flush=True)
        raise
    if expected_failure:
        print(f"XFAIL {name} (expected booth failure): {expected_failure}", flush=True)
    elif name == "first-tee-restart":
        print(f"XPASS {name} (expected booth failure did not occur)", flush=True)
    else:
        print(f"PASS {name}", flush=True)
