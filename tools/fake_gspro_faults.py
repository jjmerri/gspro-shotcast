"""Short local tapes for `python -m tools.fake_gspro_round --fault NAME`.

Only files and pixels cross into the booth. The oracle reads its output after the
last stroke, including unmatched and out-of-round rows. No private media needed.
"""

import contextlib
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import uuid

from PIL import Image, ImageDraw, ImageFont

from commentator.config import DEFAULT_REGIONS, NEW_UI_REGIONS
from commentator.fixtures import load_screen
from tools.fake_gspro_replay import fire_lines, fixture_model, hole_no, replay_env, result_lines, round_entry
from tools.fake_gspro_round import (
    ROOT, TEE, append, interrupt_on_shutdown, local_config, new_work_dir, publish, rows, show,
    start_booth, stop_booth, wait_for,
)

VERSION = "GSPro Version: 3.59.11 PUBLIC BETA"
PLAYERS = ("Alex", "Blake")


def expect(label, observed, expected):
    if observed != expected:
        raise AssertionError(f"{label}: expected {expected!r}, observed {observed!r}")


def address(player, hole, stroke, pair, hidden=False):
    image, _ = load_screen(TEE)
    draw = ImageDraw.Draw(image)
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


def stroke_entry(shot, game, ordinal, player, hole, stroke, wet):
    # A straight 358 m hole. The third stroke and its re-hit start at the same drop,
    # five metres short of the splash. The unstruck penalty never gets a launch.
    start = {1: 0, 2: 200, 3: 195}[stroke]
    end = {"holed": 358, "conceded": 357.4}.get(shot["outcome"], min(330, start + 200))
    speed = 100.0 + ordinal
    s = dict(shot, name=player, hole=f"Hole {hole}", shot_number=stroke, club="DR" if stroke == 1 else "7I",
             start_x=0, start_y=0, start_z=start, end_x=0, end_y=0, end_z=end, land_x=0, land_y=0, land_z=end - 2,
             flight=json.dumps([[0, 0, start, 0], [0, 12, (end + start) / 2, 1], [0, 0, end - 2, 2]]),
             flight_s=2, roll=json.dumps([[0, 0, end - 2, 2], [0, 0, end, 3]]),
             ball_speed=speed, launch_angle=18, start_direction=0, total_spin=3200, spin_axis=0,
             carry_raw=(end - 2 - start) * 1.09361, lie_before={1: "tee", 2: "fairway", 3: "drop zone"}[stroke],
             lie_after="water" if wet else "green" if shot["outcome"] else "fairway")
    course = SimpleNamespace(folder="paynes_valley_gsp", pars={hole: 4}, pins={hole: (0, 0, 358)})
    return round_entry(s, course, game, str(uuid.uuid4()))


class Tape:
    def __init__(self, work, port, opener):
        self.work = work
        self.db = work / "logs/season.db"
        self.frame = work / "frame.png"
        self.log = work / "Player.log"
        self.dat = work / "currentRound.dat"
        self.blank = Image.new("RGB", (1920, 1080))
        show(self.frame, self.blank)
        append(self.log, VERSION)
        publish(self.dat, b"[]")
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

    @contextlib.contextmanager
    def booth(self):
        self.boots += 1
        ready = self.work / "ready"
        ready.unlink(missing_ok=True)
        self.output = self.work / f"booth-{self.boots}.log"
        with self.output.open("w") as transcript:
            self.proc = start_booth(self.work, ["-c", str(self.config)], replay_env(self.work), transcript)
            try:
                self.wait("booth readiness", ready.exists)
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
            SELECT uuid FROM round_records WHERE kind='round' AND state='in_progress' AND course='Paynes Valley'"""))
        self.rounds.append(self.rid)
        expect("opening roster", rows(self.db, "SELECT seat,name FROM round_slots WHERE round_uuid=? ORDER BY seat",
                                      (self.rid,)), list(enumerate(PLAYERS if self.pair else PLAYERS[:1])))

    def opening(self, hole=1, pair=False):
        self.tee(hole, pair)
        self.opened()

    def swing(self, stroke, *, seat=0, hole=1, outcome=None, last=False, wet=False, hidden=False):
        player = PLAYERS[seat]
        show(self.frame, address(player, hole, stroke, self.pair))
        time.sleep(4)  # two HUD polls and the setup settle / pre-impact player buffer
        if hidden:
            show(self.frame, address(player, hole, stroke, self.pair, hidden=True))
        shot = dict(is_putt=False, outcome=outcome, seat=seat, gimme_yards=2 if outcome == "conceded" else None)
        [(floor,)] = rows(self.db, "SELECT coalesce(max(id),0) FROM shots")
        append(self.log, *fire_lines(shot))
        time.sleep(3)  # flight and roll; don't publish the stroke at impact
        if hidden:
            self.dat.rename(self.work / "previousRound.dat")
            publish(self.dat, b'[{"ShotID":')
            time.sleep(1.5)  # hold the partial revision across a non-Windows file poll
        entry = stroke_entry(shot, self.game, len(self.entries), player, hole, stroke, wet)
        self.entries.append(entry)
        if wet:
            append(self.log, "Hit_water")
            self.entries.append(dict(RoundID=self.game, PlayerName=player, Hole=hole - 1, ShotResult=2,
                                     ShotID=str(uuid.uuid4()), HoleShot=stroke + 1, EndingPOS=dict(x=0, y=0, z=195)))
        publish(self.dat, json.dumps(self.entries).encode())
        append(self.log, *result_lines(shot, entry, last, stroke + (2 if wet else 1)))
        [(row,)] = self.wait(f"file match, seat {seat} hole {hole} stroke {stroke}", lambda: rows(self.db, """
            SELECT s.id FROM shot_tracks t JOIN shots s ON s.id=t.shot_id
            WHERE t.gspro_shot_id=? AND s.id>? AND s.ball_speed=?""",
            (entry["ShotID"], floor, entry["BallSpeed"])))
        self.matches[row] = entry["ShotID"]
        if last:
            score = stroke + (outcome == "conceded")
            self.logged(f"{player} scored {score} on hole {hole} (GSPro's log)")
        return row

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
            ON p.round_uuid=s.record_uuid AND p.slot_id=s.slot_id LEFT JOIN shot_tracks t ON t.shot_id=s.id ORDER BY s.id""")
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
    t.card([("Alex", {"1": 2}, 2, 1, 0, 0)])


def gspro_restart(t):
    t.opening()
    first = t.swing(1)
    show(t.frame, t.blank)
    publish(t.dat, b"[]")
    publish(t.log, (VERSION + "\n").encode())  # new, shorter Player.log, no End Round
    t.closed()
    t.logged("GSPro restarted before it was complete")
    t.card([])
    time.sleep(6)  # menu through multiple HUD polls, then the same course/player/opening tee
    t.tee()
    time.sleep(8)
    second = t.swing(1)
    show(t.frame, address("Alex", 1, 2, False))

    def owner():
        return rows(t.db, """SELECT r.kind,r.state,r.uuid!=? FROM shots s LEFT JOIN round_records r
            ON r.uuid=s.record_uuid WHERE s.id=?""", (t.rid, second))

    try:
        t.wait("new round owning the post-reset drive", lambda: owner() == [("round", "in_progress", 1)])
    except TimeoutError as exc:
        raise AssertionError(f"post-reset drive (record kind, state, distinct UUID): {owner()}; see {t.output}") from exc
    t.opened()
    t.quit()
    t.shots([(first, 1, "Alex", 1, 1, 0), (second, 2, "Alex", 1, 1, 0)])
    t.card([])


@interrupt_on_shutdown()
def run_fault(name, path=None):
    if (path or Path(tempfile.gettempdir())).resolve().is_relative_to(ROOT):
        raise ValueError("fault work directory must be outside the checkout")
    work = new_work_dir(path)
    print(f"Private fault artifacts: {work}", flush=True)
    try:
        with fixture_model() as port:
            t = Tape(work, port, opener=name == "booth-restart")
            if name == "booth-restart":
                booth_restart(t)
            else:
                with t.booth():
                    {"back-nine": back_nine, "water-drop": water_drop, "hidden-hud": hidden_hud,
                     "quit": quit_mid_round, "gspro-restart": gspro_restart}[name](t)
            expect("round records", rows(t.db, """SELECT uuid,state FROM round_records
                WHERE kind='round' ORDER BY started_at"""), [(r, "abandoned") for r in t.rounds])
    except Exception:
        print(f"FAIL {name}; see {work}", flush=True)
        raise
    print(f"PASS {name}", flush=True)
