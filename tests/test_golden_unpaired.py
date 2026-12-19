"""Golden tests: an unpaired (self-hosted) booth classifies rounds, builds its prompts and facts, and
replays exactly as it did before cloud mode's leagues (roundlocker-cloud's docs/dev/league-cloud.md, A2a).

What it produces for a fixed set of rounds and setup reads, with a seeded rng and a fixed clock, is
compared byte for byte with tests/data/golden_unpaired.json, recorded from main before the change.
Record it again only on purpose, for a change an unpaired booth is meant to see:
GOLDEN_RECORD=1 .venv/bin/python -m pytest -n0 tests/test_golden_unpaired.py"""
import asyncio
import copy
import datetime as _dt
import json
import os
import random
import time as _time
import types
from pathlib import Path

from commentator import prompts
from commentator.config import Config
from commentator.engine import Engine
from commentator.hud import Hud
from commentator.league import League
from commentator.models import RoundEndEvent, RoundStartEvent
from tests.engine_patch import patch_engine

GOLDEN = Path(__file__).parent / "data" / "golden_unpaired.json"
NOW = 1_795_000_000.0   # 2026-11-18 11:06 UTC (the engine's clock)
NOW_DT = _dt.datetime(2026, 11, 17, 19, 30)   # the prompts' local time

LEAGUE = {
    "league_name": "Golden League",
    "format": "two-person teams, nine holes a week",
    "prizes": ["1st - $300pp"],
    "pronunciations": {"Szabo": "Sah-bo"},
    "nicknames": {"GuestG": "The Visitor"},
    "teams": [
        {"name": "Aces", "aliases": ["The Aces"], "players": [
            {"name": "Mike", "gspro_name": "MikeD", "handicap": 12.0, "notes": "Built this booth"},
            {"name": "Sarah Szabo", "aliases": ["Sarah"], "handicap": 24.0, "nickname": "Sab"}]},
        {"name": "Duffers", "nickname": "The Duffs", "players": [
            {"name": "Tony", "handicap": 6.0, "notes": "Swings out of his shoes"},
            {"name": "Priya", "gspro_name": "PriyaS", "handicap": 9.0}]},
        {"name": "Solo Team", "players": [{"name": "Lone Wolf", "gspro_name": "LoneW", "handicap": 3.0}]},
    ],
    "schedule": [
        {"week": 1, "course": "Wynn", "format": "Alternate", "hole_count": 9, "start_hole": 1, "end_date": "2099-01-01"},
        {"week": 2, "course": "Pebble Beach", "format": "Best Ball", "hole_count": 9, "start_hole": 1,
         "end_date": "2099-01-01"},
        {"week": 3, "course": "Pebble Beach", "format": "Best Ball", "hole_count": 9, "start_hole": 1,
         "end_date": "2099-02-01"},
        {"week": 4, "course": "Old Course", "format": "Best Ball", "hole_count": 9, "start_hole": 1,
         "end_date": "2000-01-01"},
        {"week": 5, "course": "Torrey Pines", "format": "Best Ball", "hole_count": 9, "start_hole": 10,
         "holes": "Back 9", "end_date": "2099-01-01"},
        {"week": 6, "course": "Balsams Panorama", "gspro_course": "Wentworth by the Sea", "format": "Scramble",
         "hole_count": 9, "start_hole": 1, "end_date": "2099-01-01"},
    ],
}

INDIVIDUAL = {
    "league_name": "Stroke League",
    "teams": [{"name": n, "players": [{"name": n, "handicap": h}]} for n, h in
              (("Ann", 5.0), ("Bob", 11.0), ("Cy", 18.0))],
    "schedule": [{"week": 1, "course": "Bandon Dunes", "hole_count": 18, "start_hole": 1, "end_date": "2099-01-01"}],
}

# (label, names, course, setup holes)
CASES = [
    ("league", ["MikeD", "Sarah"], "Pebble Beach", None),
    ("league by alias and case", ["mikeD", "SARAH SZABO"], "pebble beach", None),
    ("practice off the schedule", ["MikeD", "Sarah"], "Augusta National", None),
    ("held past due", ["MikeD", "Sarah"], "Old Course", None),
    ("holes-only", ["MikeD", "Sarah"], "Torrey Pines", (1, 18)),
    ("holes match", ["MikeD", "Sarah"], "Torrey Pines", (10, 9)),
    ("a team one ball", ["MikeD"], "Wynn", None),
    ("a team by its name", ["The Aces"], "Wynn", None),
    ("alternate with two balls", ["MikeD", "Sarah"], "Wynn", None),
    ("a lone player", ["MikeD"], "Pebble Beach", None),
    ("not partners", ["MikeD", "Tony"], "Pebble Beach", None),
    ("a guest", ["MikeD", "GuestG"], "Pebble Beach", None),
    ("a one-player team", ["LoneW"], "Pebble Beach", None),
    ("a fuzzy read", ["Mikee D", "Sarahh"], "Pebble Beach", None),
    ("by gspro course", ["Tony", "PriyaS"], "Wentworth by the Sea", None),
    ("no course", ["MikeD", "Sarah"], None, None),
]
INDIVIDUAL_CASES = [
    ("individual", ["Ann", "Bob", "Cy"], "Bandon Dunes", None),
    ("individual twice", ["Ann", "Ann"], "Bandon Dunes", None),
    ("individual guest", ["Ann", "Zed"], "Bandon Dunes", None),
]


class _FixedDatetime(_dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW_DT if tz is None else NOW_DT.replace(tzinfo=tz)


def _fixed_time():
    t = types.ModuleType("time")
    t.__dict__.update({k: getattr(_time, k) for k in dir(_time) if not k.startswith("__")})
    t.time = lambda: NOW
    t.strftime = lambda fmt, tt=None: _time.strftime(fmt, _time.localtime(NOW) if tt is None else tt)
    t.localtime = lambda secs=None: _time.localtime(NOW if secs is None else secs)
    return t


def _clock(monkeypatch):
    patch_engine(monkeypatch, "time", _fixed_time())
    monkeypatch.setattr(prompts, "datetime", _FixedDatetime)


def _engine(tmp_path, data, replay=False):
    from commentator.sources.replay import ReplaySource
    from commentator.speech import SpeechQueue
    from commentator.tts.console_tts import ConsoleTTS
    from tests.test_core import FakeLLM

    cfg = Config(log_dir=str(tmp_path))
    cfg.commentary.preround = True
    if replay:
        cfg.source.type = "replay"
    llm = FakeLLM(cfg.llm.live)
    return Engine(cfg=cfg, league=League(copy.deepcopy(data)), source=ReplaySource("data/sample_shots.jsonl"),
                  live_llm=llm, segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0))


def _sides(r):
    return [[s.label, s.team, list(s.players), list(s.gspro), s.strokes] for s in r.sides]


def _captures(e):
    return {"league_text": e.league_text, "system_league": e._system_league,
            "system_practice": e._system_practice, "system_tournament": e._system_tournament,
            "examples": e.system_examples, "note_keys": {k: sorted(v) for k, v in e._note_keys.items()},
            "spoken": e.speech.spoken("Szabo's Szabos hit it; Sarah Szabo and Mike."),
            "on_air": e._on_air().spoken("Sarah said Mike and Sarah Szabo were in."),
            "players": e.league.players}


def _classify(e, cases):
    out = {}
    for label, names, course, holes in cases:
        e._setup_holes, e._setup_holes_read = holes, holes is not None
        entry, why = e._classify_round(list(names), course)
        row = {"entry": entry, "why": why, "course_week": e._course_week(course),
               "canonical": e._canonical_course(course), "round_players": sorted(e._round_players(list(names)))}
        r = e._build_round(list(names), course, entry, why is None)
        e._note_holes_only(r, list(names), course, why)
        row |= {"sides": _sides(r), "format": r.format, "holes": [r.start_hole, r.holes],
                "is_league": r.is_league, "league_if_holes": r.league_if_holes,
                "ctp": r.ctp_holes, "facts": e._opener_io(r, first=names[0])}
        out[label] = row
        e._setup_holes, e._setup_holes_read = None, False
    return out


async def _round_start(e):
    e.current_par = 4
    e.current_course = "Wynn"
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400.3 yards")))
    r = e.round
    return {"sides": _sides(r), "is_league": r.is_league, "schedule": r.schedule, "format": r.format,
            "opener": e.live_llm.prompts[-1] if e.live_llm.prompts else None}


async def _quit(e):
    """A holes-only practice round quit after exactly the week's nine: a league round after all."""
    names = ["MikeD", "Sarah"]
    e._setup_holes, e._setup_holes_read = (1, 18), True
    _, why = e._classify_round(names, "Torrey Pines")
    r = e._build_round(names, "Torrey Pines", {}, is_league=False)
    e._note_holes_only(r, names, "Torrey Pines", why)
    e._start_round(r)
    r.start_hole, r.start_hole_assumed = 10, False
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("MikeD", {q: 4 for q in range(1, 10)})
    r.set_log_scores("Sarah", {q: 5 for q in range(1, 10)})
    r.seq = 9

    async def no_sign_off(rr, stats):
        pass

    e._sign_off = no_sign_off
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    return {"why": why, "is_league": r.is_league, "schedule": r.schedule, "sides": _sides(r), "format": r.format}


def _two_weeks(e):
    """Two weeks on one course: posted once, then twice."""
    out = []
    for posted in ([], ["Pebble Beach"], ["Pebble Beach", "Pebble Beach"]):
        e.store.league_round_courses = lambda team, p=posted: list(p)
        out.append(e._classify_round(["MikeD", "Sarah"], "Pebble Beach"))
    return out


async def _replay(tmp_path, monkeypatch):
    from commentator.sources.replay import ReplaySource
    from commentator.speech import SpeechQueue
    from commentator.tts.console_tts import ConsoleTTS
    from tests.test_core import FakeLLM

    cfg = Config(log_dir=str(tmp_path))
    cfg.source.type = "replay"
    cfg.tts.provider = "console"
    cfg.tts.console_simulate_duration = False
    cfg.commentary.min_seconds_between_comments = 0
    cfg.commentary.routine_comment_rate = 1.0
    llm = FakeLLM(cfg.llm.live)
    # Which lines a 1000x replay drops before they print is down to the event loop's timing, and the
    # booth remembers only what aired: every line counts as said when queued, so the prompts don't vary.
    monkeypatch.setattr("commentator.speech.queue_line", lambda line: None)
    e = Engine(cfg=cfg, league=League.load("data/league.example.json"),
               source=ReplaySource("data/sample_shots.jsonl", speed=1000), live_llm=llm, segment_llm=llm,
               speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0), await_preshot=True)
    await e.run()
    return {"captures": _captures(e), "prompts": llm.prompts}


def snapshot(tmp_path, monkeypatch) -> dict:
    _clock(monkeypatch)
    out = {}
    e = _engine(tmp_path / "a", LEAGUE)
    out["captures"] = _captures(e)
    out["classify"] = _classify(e, CASES)
    out["two_weeks"] = _two_weeks(_engine(tmp_path / "b", LEAGUE))
    out["round_start"] = asyncio.run(_round_start(_engine(tmp_path / "c", LEAGUE)))
    out["quit"] = asyncio.run(_quit(_engine(tmp_path / "d", LEAGUE)))
    ind = _engine(tmp_path / "e", INDIVIDUAL)
    out["individual"] = {"captures": _captures(ind), "classify": _classify(ind, INDIVIDUAL_CASES)}
    rep = _engine(tmp_path / "f", LEAGUE, replay=True)
    out["replay_mode"] = {"captures": _captures(rep), "classify": _classify(rep, CASES)}
    out["replay"] = asyncio.run(_replay(tmp_path / "g", monkeypatch))
    return json.loads(json.dumps(out, sort_keys=True, default=repr))


def _dump(doc: dict) -> str:
    return json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def test_an_unpaired_booth_is_as_it_was(tmp_path, monkeypatch):
    got = _dump(snapshot(tmp_path, monkeypatch))
    if os.environ.get("GOLDEN_RECORD"):
        GOLDEN.write_text(got, encoding="utf-8")
    want = GOLDEN.read_text(encoding="utf-8")
    if got != want:   # (the first difference, readably)
        a, b = json.loads(want), json.loads(got)
        diffs = [k for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
        raise AssertionError(f"an unpaired booth changed in {diffs}")
    assert got == want
