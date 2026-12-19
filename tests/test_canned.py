import io
import json
import random
import zipfile

import numpy as np
import pytest
import soundfile as sf

from commentator import canned
from commentator.canned import Packs
from commentator.config import CannedConfig, Config
from commentator.engine import Engine
from commentator.flight_pick import FlightPlan
from commentator.hud import Hud
from commentator.league import League
from commentator.llm.base import LLMClient, LLMResult
from commentator.models import Line


def _clip() -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.zeros((2400, 2), dtype=np.float32), 24000, format="OGG", subtype="VORBIS")
    return buf.getvalue()


def make_pack(root, ptype: str, cells: dict[str, list[list[tuple]]], pack: str = "broadcast"):
    """Add line type `ptype` to the pack's zip (made if it isn't there): each cell's items are lists of
    (speaker, text, voiced[, needs])."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"en-{pack}.zip"
    files, man = {}, {"pack": f"en-{pack}", "version": 1, "types": {}}
    if path.exists():
        with zipfile.ZipFile(path) as z:
            files = {n: z.read(n) for n in z.namelist() if n != "manifest.json"}
            man = json.loads(z.read("manifest.json"))
    man["types"][ptype] = {"cells": {}}
    n = len(files)
    for cell, items in cells.items():
        out = []
        for item in items:
            lines = []
            for speaker, text, voiced, *needs in item:
                n += 1
                files[f"audio/{n}.ogg"] = _clip()
                lines.append({"speaker": speaker, "text": text, "voiced": voiced, "audio": f"audio/{n}.ogg"})
                if needs:
                    lines[-1]["needs"] = needs[0]
            out.append(lines)
        man["types"][ptype]["cells"][cell] = {"items": out}
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
        z.writestr("manifest.json", json.dumps(man))


def _one(text, voiced=None, speaker="pbp"):
    return [(speaker, text, voiced or text)]


def test_on_needs_the_kind_canned_english_and_every_zip_of_it(tmp_path):
    cfg = CannedConfig(dir=str(tmp_path), preset="custom", custom=["flight", "reactions"])
    make_pack(tmp_path, "flight", {"flight/tee/on_target": [_one("Up it goes.")]})
    make_pack(tmp_path, "lie", {"lie/tee/fairway": [_one("Fairway.")]})
    assert Packs(cfg).on("flight")
    assert not Packs(cfg).on("reactions")   # (putt and holed_reply zips missing: stays live)
    assert not Packs(cfg).on("segment")      # (not canned)
    assert not Packs(cfg, language="fr").on("flight")
    assert Packs(cfg).pick("segment", "segment/par/par4") is None
    with pytest.raises(ValueError):
        Packs(cfg).pick("flight", "lie/tee/fairway")


def test_pick_rests_an_item_until_most_of_its_cell_has_aired_and_remembers_across_sessions(tmp_path):
    cfg = CannedConfig(dir=str(tmp_path), preset="cheapest")
    make_pack(tmp_path, "flight", {"flight/tee/on_target": [_one(f"Line {i}.") for i in range(4)]})
    packs = Packs(cfg, rng=random.Random(3))
    first = [packs.pick("flight", "flight/tee/on_target")[0][0].text for _ in range(4)]
    assert len(set(first)) == 4   # rest = 3 of 4: nothing back within four picks
    later = Packs(cfg, rng=random.Random(3))   # a new session reads played.json
    assert later.pick("flight", "flight/tee/on_target")[0][0].text == first[0]   # the only one rested enough
    replay = Packs(cfg, rng=random.Random(3), remember=False)
    before = (tmp_path / "played.json").read_text()
    replay.pick("flight", "flight/tee/on_target")
    assert (tmp_path / "played.json").read_text() == before


def test_an_item_that_says_where_the_ball_finished_is_picked_only_for_such_a_shot(tmp_path):
    cfg = CannedConfig(dir=str(tmp_path), preset="cheapest")
    make_pack(tmp_path, "shot", {
        "shot/short/poor": [_one("Ugly."), _one("Ugly again."), [("pbp", "Never got there.", "Never got there.", "short")],
                            [("pbp", "Raced through.", "Raced through.", "past")]],
        "shot/short/green": [[("pbp", "Through the back.", "Through the back.", "past")]],
        "shot/short/any": [_one("On it.")],
    })
    packs = Packs(cfg, rng=random.Random(1), remember=False)
    said = lambda cells, reach: packs.pick("shot", cells, reach=reach)[0][0].text  # noqa: E731
    assert {said("shot/short/poor", "short") for _ in range(20)} == {"Ugly.", "Ugly again.", "Never got there."}
    assert {said("shot/short/poor", None) for _ in range(20)} == {"Ugly.", "Ugly again."}   # (unread: neither)
    assert packs.has("shot/short/poor") and not packs.has("shot/short/green")   # (one that plays for any shot)
    # A cell with nothing for the shot gives way to the next.
    assert said(["shot/short/green", "shot/short/any"], "short") == "On it."
    assert said(["shot/short/green", "shot/short/any"], "past") == "Through the back."
    # Each reach's items rest among themselves, however many of the cell's others aired since.
    rests = Packs(cfg, rng=random.Random(2), remember=False)
    make_pack(tmp_path, "shot", {"shot/short/poor": [
        [("pbp", f"Short {i}.", f"Short {i}.", "short")] for i in range(2)] + [_one(f"Any {i}.") for i in range(8)]})
    first = rests.pick("shot", "shot/short/poor", reach="short")[0][0].text
    for _ in range(8):
        rests.pick("shot", "shot/short/poor")
    assert rests.pick("shot", "shot/short/poor", reach="short")[0][0].text != first


def test_finish_reach_is_where_the_ball_stopped_along_the_line_to_the_hole():
    assert canned.finish_reach(30, 40, 10) == "past"
    assert canned.finish_reach(30, 20, 10) == "short"
    assert canned.finish_reach(100, 100, 20) is None   # (level with the hole, well wide of it)
    assert canned.finish_reach(3, 2.6, 0.5) == "short"   # (a putt left a foot and a half short)
    assert canned.finish_reach(30, 40, 0) is None
    assert canned.finish_reach(2, 4, 1.2) is None   # (no one shot's: went further than start and finish allow)   # (in the hole: a finish read before the roll's end)
    assert canned.finish_reach(None, 20, 10) is None and canned.finish_reach(30, None, 10) is None \
        and canned.finish_reach(30, 20, None) is None


def test_with_a_speech_queue_only_a_heard_pick_counts_as_played(tmp_path):
    cfg = CannedConfig(dir=str(tmp_path), preset="cheapest")
    make_pack(tmp_path, "flight", {"flight/tee/on_target": [_one(f"Line {i}.") for i in range(4)]})
    packs = Packs(cfg, rng=random.Random(3))
    packs.deferred = True
    unheard = {packs.pick("flight", "flight/tee/on_target")[0][0].text for _ in range(20)}
    assert len(unheard) == 4 and not (tmp_path / "played.json").exists()   # (branches never taken)
    heard = packs.pick("flight", "flight/tee/on_target")[0][0]
    packs.aired(heard)
    assert json.loads((tmp_path / "played.json").read_text()) == {"en-broadcast/1/flight/tee/on_target":
                                                                    [int(heard.text[5])]}
    assert heard.text not in {packs.pick("flight", "flight/tee/on_target")[0][0].text for _ in range(20)}


def test_a_pick_still_to_air_is_held_from_another_setups_plan(tmp_path, monkeypatch):
    from commentator import canned as canned_mod

    cfg = CannedConfig(dir=str(tmp_path), preset="cheapest")
    make_pack(tmp_path, "flight", {"flight/tee/on_target": [_one(f"Line {i}.") for i in range(3)]})
    packs = Packs(cfg, rng=random.Random(3))
    packs.deferred = True
    now = [100.0]
    monkeypatch.setattr(canned_mod.time, "monotonic", lambda: now[0])
    for _ in range(2):   # (two of three aired: one left to pick)
        packs.aired(packs.pick("flight", "flight/tee/on_target")[0][0])
    first = packs.pick("flight", "flight/tee/on_target")[0][0].text   # (the first player's plan, unheard)
    assert packs.pick("flight", "flight/tee/on_target")[0][0].text == first   # (none else: the held one)
    packs = Packs(cfg, rng=random.Random(3), remember=False)   # (no history)
    packs.deferred = True
    picks = {packs.pick("flight", "flight/tee/on_target")[0][0].text for _ in range(3)}
    assert len(picks) == 3   # (each setup's its own while the others wait to air)
    now[0] += canned_mod.HOLD_SECONDS   # (a plan's branches that never aired: free again)
    assert packs.pick("flight", "flight/tee/on_target") is not None and len(packs._held) == 1


def test_a_heard_line_credits_only_its_own_pick_even_when_another_opens_the_same(tmp_path):
    cfg = CannedConfig(dir=str(tmp_path), preset="cheapest")
    make_pack(tmp_path, "flight", {"flight/tee/on_target": [_one("Right at it.")],
                                   "flight/approach/on_target": [_one("Right at it.")]})
    packs = Packs(cfg)
    packs.deferred = True
    tee = packs.pick("flight", "flight/tee/on_target")[0][0]
    packs.pick("flight", "flight/approach/on_target")
    packs.aired(tee)
    assert list(json.loads((tmp_path / "played.json").read_text())) == ["en-broadcast/1/flight/tee/on_target"]
    packs.aired(Line("color", "Right at it."))   # (the booth's own words: no pick's)
    assert len(json.loads((tmp_path / "played.json").read_text())) == 1
    rebuilt = Line("pbp", "Right at it.")
    rebuilt._from_plan = True
    packs.aired(rebuilt)   # (rebuilt from a canned plan's words: the newest pick's)
    assert len(json.loads((tmp_path / "played.json").read_text())) == 2


def test_a_canned_plan_is_stale_for_another_stroke_par_length_or_kind():
    from commentator.engine.shot import _canned_stale
    putt = FlightPlan(player="Tony", to_pin="5 yards", canned=True, canned_stroke=3, canned_par=4)
    at = lambda pin, stroke=3: Hud(shot_number=stroke, to_pin=pin, lie="green")
    assert not _canned_stale(putt, at("5 yards"), 4, True) and not _canned_stale(putt, at("5.2 yards"), 4, True)
    assert _canned_stale(putt, at("5 yards"), 3, True) and _canned_stale(putt, at("5 yards", 2), 4, True)
    assert _canned_stale(putt, at("12 yards"), 4, True)   # (36 ft: another band)
    six = FlightPlan(player="Tony", to_pin="6 feet", canned=True, canned_stroke=3, canned_par=4)
    assert _canned_stale(six, at("8 feet"), 4, True)   # (same band, but six feet said for eight)
    seven = FlightPlan(player="Tony", to_pin="7 feet", canned=True, canned_stroke=3, canned_par=4)
    assert not _canned_stale(seven, at("8 feet"), 4, True)   # (the pack's voice says no feet)
    assert _canned_stale(seven, at("8 feet"), 4, True, feet_said=True)   # (the booth's would say seven)
    assert not _canned_stale(FlightPlan(player="Tony", to_pin="5 yards"), at("9 yards", 2), 3, True)   # (written)
    full = FlightPlan(player="Tony", to_pin="400 yards", canned=True, canned_stroke=3, canned_par=4, canned_shot="approach")
    assert not _canned_stale(full, Hud(shot_number=3, to_pin="400 yards", lie="fairway"), 4, False)
    assert _canned_stale(full, Hud(shot_number=3, to_pin="400 yards", lie="tee"), 4, False)   # (a re-tee)
    unread = FlightPlan(player="Tony", to_pin="400 yards", canned=True, canned_par=4, canned_shot="approach")
    assert _canned_stale(unread, Hud(shot_number=3, to_pin="400 yards", lie="tee"), 4, False)   # (no stroke read)


def test_pick_falls_through_cells_and_voices_by_the_pack_or_the_booth(tmp_path):
    make_pack(tmp_path, "segment", {"segment/birdie/par4": [[
        ("pbp", "Birdie for {name}.", "Birdie there."), ("color", "Lovely.", "Lovely.")]]})
    cfg = CannedConfig(dir=str(tmp_path), preset="cheapest")
    packs = Packs(cfg)
    packs.speakers = ["nigel", "duke"]
    got = packs.pick("segment", ["segment/birdie/final", "segment/birdie/par4"], {"name": "Tony"})
    # The pack's voice: the words heard are the words shown, each line carrying its mono clip.
    assert [(line.speaker, line.text) for line, _ in got] == [("nigel", "Birdie there."), ("duke", "Lovely.")]
    line, clip = got[0]
    assert line._clip is clip and clip.samples.ndim == 1 and clip.samples.dtype == np.float32 and clip._pack

    cfg.voice = "live"
    got = packs.pick("segment", "segment/birdie/par4", {"name": "Tony"})
    assert [(line.text, clip) for line, clip in got] == [("Birdie for Tony.", None), ("Lovely.", None)]
    assert packs.pick("segment", "segment/birdie/par4", {})[0][0].text == "Birdie there."   # (no name to fill)


@pytest.mark.parametrize("kw, cells", [
    (dict(putt=True, start_yards=12, result="holed"), ["shot/putt/holed_long"]),
    (dict(putt=True, start_yards=None, result="holed"), []),   # (a make of unread length)
    (dict(putt=True, start_yards=8, result="holed"), []),   # (24 feet: neither long nor short)
    (dict(putt=True, start_yards=2, result="holed"), ["shot/putt/holed_short"]),
    (dict(putt=True, start_yards=12, result="conceded"), ["shot/putt/given_lag"]),   # (the hole's over: no "easy one left")
    (dict(putt=True, start_yards=2, result="conceded", putt_number=2), ["shot/putt/three_putt"]),
    (dict(putt=True, start_yards=2, result="conceded", putt_number=1), ["shot/putt/given_short"]),   # (a two-putt)
    (dict(putt=True, start_yards=None, result="conceded"), []),   # (of unread length: short or a lag, no telling)
    (dict(putt=True, start_yards=2, result="missed", putt_number=2), ["shot/putt/missed_short"]),   # (not over yet)
    (dict(putt=True, start_yards=12, result="missed", finish_yards=1), ["shot/putt/lag_close"]),
    (dict(putt=True, start_yards=12, result="missed", finish_yards=1, after_lie="sand"), []),   # (off the green)
    (dict(putt=True, start_yards=12, result="missed", finish_yards=3), []),
    (dict(putt=True, start_yards=2, result="missed", cup="lip_out", roll_yards=2.1),
     ["shot/putt/lip_out", "shot/putt/missed_short"]),
    (dict(putt=True, start_yards=5, result="missed", roll_yards=2), ["shot/putt/left_short", "shot/putt/missed_mid"]),
    (dict(stroke=1, par=4, start_yards=400, after_lie="fairway", tags=["big_hook_or_draw", "first_shot_of_night"]),
     ["shot/tee/curve_left", "shot/tee/fairway", "shot/tee/first_of_night"]),
    (dict(stroke=1, par=4, start_yards=400, after_lie="fairway", tags=["in_water"]), ["shot/tee/penalty"]),
    (dict(stroke=3, par=4, start_yards=12, before_lie="fringe", tags=["in_water"]), []),   # (a chip's isn't an approach's)
    (dict(stroke=2, par=4, start_yards=150, after_lie="water"), ["shot/approach/water"]),   # (the lie's, untagged)
    (dict(stroke=2, par=4, start_yards=150, after_lie="hazard", tags=["in_hazard"]), []),   # (no water said)
    (dict(stroke=1, par=4, start_yards=400, after_lie="out of bounds", tags=["in_out_of_bounds"]),
     ["shot/tee/penalty"]),   # (the HUD's out of bounds, no log to say so)
    (dict(stroke=1, par=3, start_yards=160, result="holed"), ["shot/big/ace"]),
    (dict(stroke=2, par=4, start_yards=150, after_lie="rough", finish_yards=12), ["shot/approach/just_off"]),
    (dict(stroke=2, par=4, start_yards=150, after_lie="rough", finish_yards=45), []),
    (dict(stroke=3, par=4, start_yards=20, before_lie="sand", after_lie="green", close_feet=3),
     ["shot/short/sand_out", "shot/short/stiff"]),
    (dict(stroke=3, par=4, start_yards=25, after_lie="sand", close_feet=3), ["shot/short/poor"]),   # (no tap-in)
    (dict(stroke=3, par=5, start_yards=180, before_lie="trees", after_lie="fairway"), ["shot/recovery/escape"]),
    (dict(stroke=3, par=4, start_yards=20, before_lie="rough", after_lie="green", result="conceded"),
     ["shot/short/given"]),   # (the hole's over)
    (dict(stroke=3, par=4, start_yards=20, after_lie="green", result="conceded"), []),   # (maybe a putt)
    (dict(stroke=2, par=4, start_yards=150, after_lie="green", result="conceded"), ["shot/approach/given"]),
    (dict(stroke=2, par=4, start_yards=150, after_lie="green", result="conceded", tags=["wrong_green"]), []),
    (dict(stroke=1, par=4, start_yards=400, after_lie="cart path"), []),
    (dict(stroke=2, par=5, start_yards=280, after_lie="sand", finish_yards=12),
     ["shot/approach/bunker"]),   # (no safe lay-up)
    (dict(stroke=2, par=5, start_yards=300, after_lie="sand", finish_yards=145), []),   # (a fairway bunker)
    (dict(stroke=2, par=4, start_yards=150, after_lie="sand"), []),   # (where it finished not known)
    (dict(stroke=2, par=5, start_yards=280, after_lie="fairway", finish_yards=100), ["shot/approach/layup"]),
    (dict(stroke=3, par=4, start_yards=6, result="holed"), []),   # (from where, unread: maybe the green)
    (dict(stroke=3, par=4, start_yards=6, before_lie="rough", result="holed"), ["shot/short/holed"]),
    (dict(stroke=None, par=4, start_yards=400, after_lie="fairway", finish_yards=150), []),   # (a drive or a lay-up: unread stroke and lie)
    (dict(stroke=2, par=5, start_yards=285, after_lie="fairway", finish_yards=280), []),   # (barely moved)
    (dict(stroke=1, par=None, start_yards=400, before_lie="tee", after_lie="fairway", finish_yards=135), []),
    (dict(stroke=1, par=None, start_yards=160, after_lie="green", result="holed"), ["shot/big/ace"]),
    (dict(stroke=3, par=4, start_yards=8, before_lie="green", after_lie="green", result="holed"), []),
    (dict(stroke=2, par=4, start_yards=None, before_lie="fairway", after_lie="green", result="holed"), []),
    (dict(stroke=1, par=4, start_yards=270, after_lie="sand", finish_yards=8), []),   # (greenside, off the tee)
    (dict(stroke=1, par=4, start_yards=420, after_lie="sand", finish_yards=150), ["shot/tee/bunker"]),
    (dict(stroke=3, par=4, start_yards=400, before_lie="tee", after_lie="fairway"), ["shot/tee/fairway"]),   # (a re-tee)
    (dict(stroke=2, par=4, start_yards=150, before_lie="trees", after_lie="green", tags=["wrong_green"]), []),
    (dict(stroke=2, par=4, start_yards=150, after_lie="green", result="picked_up"), []),
    (dict(stroke=3, par=4, start_yards=30, after_lie=None), []),   # (no resting lie read)
    (dict(stroke=3, par=5, start_yards=180, before_lie="trees", after_lie="stone"),
     ["shot/recovery/failed", "shot/approach/trouble"]),
    (dict(stroke=2, par=5, start_yards=220, before_lie="rough", result="holed"), ["shot/approach/holed"]),
    (dict(stroke=4, par=4, start_yards=120, before_lie="fairway", result="holed"), ["shot/approach/holed"]),
    (dict(stroke=2, par=4, start_yards=150, before_lie="fairway", result="holed"), ["shot/big/holeout"]),
    (dict(stroke=2, par=4, start_yards=150, before_lie="deep rough", after_lie=None), []),
    (dict(stroke=1, par=4, start_yards=400, after_lie="waste area"), []),   # (not a bunker)
    (dict(stroke=3, par=4, start_yards=30, before_lie="desert", after_lie="green"), ["shot/short/green"]),
])
def test_shot_cells(kw, cells):
    args = dict(putt=False, stroke=2, par=4, start_yards=None, before_lie=None, after_lie=None, tags=[], result=None)
    assert canned.shot_cells(**{**args, **kw}) == cells


def test_round_moments_as_cells():
    assert canned.segment_cells(-1, 4, 9, 9) == ["segment/birdie/final", "segment/birdie/par4"]
    assert canned.segment_cells(3, 5, 10, 18) == ["segment/double/turn", "segment/double/par5"]
    assert canned.segment_cells(0, None, 4, 18) == []
    # Net of the handicap on 18; gross on the looser bands, scaled to nine holes.
    assert [canned.round_grade(n, 18, True) for n in (-5, -1, 2, 9, 10)] == \
        ["great", "good", "middling", "rough", "disaster"]
    assert canned.round_grade(6, 9, False) == "middling" and canned.round_grade(12, 9, False) == "disaster"
    assert canned.opener_cells(False, 2, 20) == "opener/casual/evening"
    assert canned.opener_cells(True, 2, 9) == "opener/league/morning"
    assert canned.names(["Tony", "Josh", "Corey"]) == "Tony, Josh and Corey"
    assert canned.names(["a", "b", "c", "d"]) is None
    assert [canned.putt_for(n) for n in (-3, -2, 0, 2, 3, None)] == [None, "eagle", "par", "double_bogey", "blowup", None]


class RecordingLLM(LLMClient):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.users: list[str] = []

    async def complete_json(self, system, user, schema, images=None):
        self.users.append(user)
        return LLMResult(text=json.dumps({"lines": []}))


def _engine(tmp_path, **canned_cfg):
    cfg = Config(log_dir=str(tmp_path))
    cfg.canned = CannedConfig(dir=str(tmp_path / "packs"), **canned_cfg)
    llm = RecordingLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=llm, segment_llm=llm, speech=None)
    return engine, llm


async def test_a_canned_clip_plays_in_turn_behind_what_is_queued_and_is_never_voiced(tmp_path):
    import asyncio
    import contextlib

    from commentator.speech import SpeechQueue
    from commentator.tts.base import TTS, Audio

    voiced: list[str] = []
    played: list[object] = []

    class SlowTTS(TTS):
        async def synthesize(self, text, voice, instructions=None):
            voiced.append(text)
            await asyncio.sleep(0.02)
            return Audio(samples=None, sample_rate=1)

    async def play(audio):
        played.append(audio)

    speech = SpeechQueue(Config(), SlowTTS(), player=play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "The last putt drops.")])
    closer = Line("pbp", "That's the round.")
    closer._clip = Audio(samples=None, sample_rate=2)
    speech.say([closer])   # (the closer: queued behind the call, not cutting it off)
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert voiced == ["The last putt drops."]
    assert len(played) == 2 and played[1] is closer._clip

    # Behind a prepared exchange (a holed putt and its reply) it waits its turn, not dropped.
    played.clear()
    task = asyncio.create_task(speech.run())
    speech.say_prepared_sequence([(Line("pbp", "In!"), Audio(samples=None, sample_rate=1)),
                                  (Line("color", "Lovely."), Audio(samples=None, sample_rate=1))])
    closer = Line("pbp", "That's the round.")
    closer._clip, closer._canned = Audio(samples=None, sample_rate=2), True
    speech.say([closer])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert len(played) == 3 and played[2] is closer._clip


async def test_canned_flight_and_results_skip_the_setup_calls_and_fill_the_plan(tmp_path):
    engine, llm = _engine(tmp_path, preset="custom", custom=["flight", "reactions", "preshot"])
    packs = tmp_path / "packs"
    make_pack(packs, "flight", {"flight/approach/on_target": [_one("Right at it.")]})
    make_pack(packs, "lie", {"lie/approach/semi_rough": [_one("Just off.")]})
    make_pack(packs, "putt", {})
    make_pack(packs, "holed_reply", {})
    make_pack(packs, "preshot", {"preshot/fairway/scoring": [_one("A look at the green for {name}.", "A look.")]})
    engine.current_par, engine.state.current_hole = 4, "Hole 3, par 4"
    hud = Hud(player_text="Tony", shot_number=2, to_pin="150 yards", lie="fairway")
    calls, _ = await engine._preshot_model(hud, "Tony", [])
    assert llm.users == [] and json.loads(calls["branches"]) == {"flight_lines": {}, "reaction_lines": {}}

    plan = FlightPlan(player="Tony", to_pin=hud.to_pin, lines={"left": "written"}, audio={"left": object()})
    await engine._canned_plan(plan, hud, False, "Tony")
    assert plan.lines == {"on_target": "Right at it."} and set(plan.audio) == {"on_target"} \
        and (plan.canned_stroke, plan.canned_par, plan.canned_shot) == (2, 4, "approach")
    assert plan.reactions == {"semi rough": "Just off."} and set(plan.reaction_audio) == {"semi rough"}
    assert [line.text for line, _ in engine._canned_setup(hud, "Tony", False)] == ["A look."]
    # No line without a lie to go on.
    assert engine._canned_setup(Hud(player_text="Tony", shot_number=2, to_pin="150 yards"), "Tony", False) is None
    assert engine._canned_setup(Hud(player_text="Tony", shot_number=2, to_pin="30 yards", lie="waste area"),
                                "Tony", False) is None
    assert engine._canned_setup(Hud(player_text="Tony", shot_number=3, lie="sand"), "Tony", False) is None
    assert engine._canned_setup(Hud(player_text="Tony", shot_number=2, lie="fairway"), "Tony", False) is None
    # One short of par: an approach needs a save, a chip for par stays routine, a recovery saves bogey.
    asked = []
    engine._canned_pick = lambda kind, cell, fill, *a, **k: asked.append(cell)
    for shot, to_pin, lie in ((3, "100 yards", "fairway"), (3, "100 yards", "rough"), (3, "30 yards", "fairway"),
                              (3, "100 yards", "deep rough"), (2, "200 yards", "fairway"), (4, "100 yards", "fairway")):
        engine._canned_setup(Hud(player_text="Tony", shot_number=shot, to_pin=to_pin, lie=lie), "Tony", False)
    # From the tee after a penalty (stroke three), and a putt for a triple bogey or worse, its score unnamed.
    engine._canned_setup(Hud(player_text="Tony", shot_number=3, to_pin="400 yards", lie="tee"), "Tony", False)
    engine._canned_setup(Hud(player_text="Tony", shot_number=7, to_pin="3 yards"), "Tony", True)
    assert asked == ["preshot/fairway/save", "preshot/rough/save", "preshot/chip/regulation",
                     "preshot/recovery/scramble", "preshot/fairway/regulation", "preshot/fairway/scramble",
                     "preshot/tee/retee", "preshot/putt/short/blowup"]
    del engine._canned_pick
    assert engine._canned_hole_par(None, None) is None   # (a held shot's unread hole isn't the live one)
    from types import SimpleNamespace
    carded = SimpleNamespace(course_card=SimpleNamespace(par={1: 4, 2: 5}))
    assert engine._canned_hole_par("Hole 1, par 5, 530 yards", carded) is None   # (the card and banner at odds)
    assert engine._canned_hole_par("Hole 1, par 4, 400 yards", carded) == 4
    assert engine._canned_hole_par("Hole 3, par 4", carded, also=(5,)) is None   # (GSPro's par at odds)
    assert engine._canned_hole_par("Hole 3", None, also=(4, None)) == 4
    carded.id = 7
    assert engine._canned_hole_par("Hole 5", carded, also=(4,), doubt=True) == 4   # (GSPro's par alone)
    # GSPro's file had another par for it: the hole's quiet from then on, its wrap's included.
    assert engine._canned_hole_par("Hole 4, par 4", carded, also=(5,), doubt=True) is None
    assert engine._canned_hole_par("Hole 4, par 4", carded) is None and engine._canned_hole_par("Hole 3, par 3", carded) == 3
    # GSPro's round file's par for a live round's hole, whichever handler matched it: the wrap's too.
    live_round, engine.round = engine.round, carded
    engine._file_live = lambda: True
    engine._file_round_test = lambda r: lambda t: t.round_id == 1
    engine._file_tracks = [SimpleNamespace(hole=6, par=5, round_id=1), SimpleNamespace(hole=8, par=3, round_id=2),
                           SimpleNamespace(hole=9, par=4, round_id=1)]
    assert engine._canned_hole_par("Hole 6, par 4", carded) is None and engine._canned_hole_par("Hole 6, par 5", carded) is None
    assert engine._canned_hole_par("Hole 8, par 4", carded) == 4 and engine._canned_hole_par("Hole 9", carded) == 4
    assert engine._canned_hole_par("par 4, 380 yards", carded, also=(5,), doubt=True, hole=10) is None
    assert engine._canned_hole_par("Hole 10, par 4", carded) is None   # (GSPro's number for an unnumbered banner's)
    engine.round = live_round
    assert engine._canned_hole_par("Hole 2", carded) == 5 and engine._canned_hole_par("Hole 3, par 3", carded) == 3
    engine.state.current_hole = "Hole 4"   # (a banner without its par: not hole 3's four)
    assert engine._canned_hole_par() is None
    assert engine._canned_setup(hud, "Tony", False) is None


@pytest.mark.parametrize("mix", [["flight"], ["reactions"]])
async def test_a_plans_flight_calls_are_marked_a_packs_apart_from_its_results(tmp_path, mix):
    engine, _ = _engine(tmp_path, preset="custom", custom=mix)
    packs = tmp_path / "packs"
    make_pack(packs, "flight", {"flight/approach/on_target": [_one("Right at it.")]})
    for kind in ("lie", "putt", "holed_reply"):
        make_pack(packs, kind, {"lie/approach/semi_rough": [_one("Just off.")]} if kind == "lie" else {})
    engine.current_par, engine.state.current_hole = 4, "Hole 3, par 4"
    hud = Hud(player_text="Tony", shot_number=2, to_pin="150 yards", lie="fairway")
    plan = FlightPlan(player="Tony", to_pin=hud.to_pin, lines={"left": "written"})
    await engine._canned_plan(plan, hud, False, "Tony")
    assert (plan.canned_flights, plan.canned) == (mix == ["flight"], mix == ["reactions"])


def test_a_mulligan_setup_takes_the_packs_mulligan_call_but_a_misread_putt_does_not(tmp_path):
    engine, _ = _engine(tmp_path, preset="custom", custom=["preshot", "shot"])
    packs = tmp_path / "packs"
    make_pack(packs, "preshot", {"preshot/putt/short/birdie": [_one("A look for birdie.")]})
    make_pack(packs, "shot", {"shot/event/mulligan": [_one("Again, then.")]})
    engine.current_par, engine.state.current_hole = 4, "Hole 3, par 4"
    hud = Hud(player_text="Tony", shot_number=3, to_pin="2 yards", lie="green")
    hud._mulligan = True
    assert [line.text for line, _ in engine._canned_setup(hud, "Tony", True)] == ["Again, then."]
    hud._misread = True
    assert [line.text for line, _ in engine._canned_setup(hud, "Tony", True)] == ["A look for birdie."]


async def test_cheapest_never_calls_a_model_even_with_a_pack_missing(tmp_path):
    engine, llm = _engine(tmp_path, preset="cheapest")   # (no packs installed at all)
    engine.current_par = 4
    hud = Hud(player_text="Tony", shot_number=2, to_pin="150 yards", lie="fairway")
    calls, _ = await engine._preshot_model(hud, "Tony", [b"image"])
    for call in calls.values():
        await call if hasattr(call, "__await__") else None
    assert llm.users == []


def test_cheapest_reads_no_news_scores_or_trivia_no_aside_would_use(tmp_path):
    for preset, built in (("cheapest", False), ("cheaper", True)):
        cfg = Config(log_dir=str(tmp_path))
        cfg.canned = CannedConfig(dir=str(tmp_path / "packs"), preset=preset)
        cfg.news.enabled = cfg.scores.enabled = cfg.trivia.enabled = True
        llm = RecordingLLM(cfg.llm.live)
        engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                        live_llm=llm, segment_llm=llm, speech=None)
        assert (engine.news is not None, engine.scores is not None, engine.trivia is not None) == (built,) * 3


async def test_console_prints_a_canned_clip_rather_than_playing_it(tmp_path):
    import asyncio
    import contextlib

    from commentator.speech import SpeechQueue
    from commentator.tts.console_tts import ConsoleTTS
    from commentator.tts.base import Audio

    played: list[object] = []

    async def play(audio):
        played.append(audio)

    cfg = Config()
    cfg.tts.provider, cfg.tts.console_simulate_duration = "console", False
    speech = SpeechQueue(cfg, ConsoleTTS(), player=play, stopper=lambda: None)
    aired: list[str] = []
    speech.on_aired = lambda line, began, seconds: aired.append(line.text)
    task = asyncio.create_task(speech.run())
    line = Line("pbp", "That's the round.")
    line._clip, line._canned = Audio(samples=None, sample_rate=2), True
    speech.say([line])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert played == [] and aired == ["That's the round."]   # (printed, and so heard: the pick's played)


async def test_a_canned_booth_with_no_voice_drops_stock_lines_and_keeps_the_packs_clips():
    from commentator.speech import SpeechQueue
    from commentator.tts.base import Audio
    from commentator.tts.console_tts import NoVoiceTTS

    cfg = Config()
    speech = SpeechQueue(cfg, NoVoiceTTS("no key"))
    clip = Line("pbp", "Into the trees.")
    clip._clip = Audio(samples=None, sample_rate=2)
    assert await speech.prepare_exchange([clip, Line("colour", "Unvoiced stock.")]) == ([clip], [clip._clip])
    assert await speech.prepare_exchange([Line("pbp", "Off the tree!")]) == ([], [])   # (not silence over a call)


def test_a_live_voiced_canned_line_says_the_on_air_name(tmp_path):
    from types import SimpleNamespace

    engine, _ = _engine(tmp_path, preset="custom", custom=["segment"], voice="live")
    make_pack(tmp_path / "packs", "segment", {"segment/birdie/par4": [[("pbp", "Birdie for {name}.", "Birdie.")]]})
    engine._on_air = lambda about=None: SimpleNamespace(spoken=lambda text: text.replace("David", "Dave"))
    got = engine._canned_pick("segment", "segment/birdie/par4", {"name": "David"})
    assert [line.text for line, _ in got] == ["Birdie for Dave."]


def test_a_canned_putt_fills_its_length_with_the_unit(tmp_path):
    engine, _ = _engine(tmp_path, preset="custom", custom=["segment"], voice="live")
    assert engine._canned_fill(None, 12.4)["feet"] == "12 feet"
    assert engine._canned_fill(None, 1.2)["feet"] == "1 foot"
    assert engine._canned_fill(None, 0.5)["feet"] is None


def test_the_canned_wrap_scores_the_hole_the_card_just_finished(tmp_path, monkeypatch):
    from types import SimpleNamespace

    engine, _ = _engine(tmp_path, preset="custom", custom=["segment"], voice="live")
    make_pack(tmp_path / "packs", "segment", {"segment/par/par4": [[("pbp", "Par for {name}.", "Par.")]],
                                              "segment/double/par4": [[("pbp", "Double.", "Double.")]]})
    monkeypatch.setattr(engine, "_on_air", lambda about=None: SimpleNamespace(spoken=lambda text: text))
    monkeypatch.setattr(engine, "_apply_log_corrections", lambda: None)
    monkeypatch.setattr(engine, "_display", lambda p: p)
    aired = []
    monkeypatch.setattr(engine, "_air_lines", lambda kind, lines, *a: aired.append([l.text for l in lines]))
    side = SimpleNamespace(players=["David"], label="David")
    # Hole 5 (par 5) just finished in five; the last banner seen was hole 4's, a par 3.
    r = SimpleNamespace(ended=False, seq=6, holes=18, holes_confirmed=True, sides=[side], par={5: 5},
                        hole_number=lambda q: q,
                        card_score=lambda s, q: 5 if q == 5 else None)
    engine.round = r
    assert not engine._canned_wrap("Hole 4 Par 3", "Hole 6 Par 4") and aired == []
    assert engine._canned_wrap("Hole 5 Par 5", "Hole 6 Par 4") and aired == [["Par for David."]]
    r.par = {}   # (no card: the banner's par, once it's the finished hole's)
    assert engine._canned_wrap("Hole 5 Par 5", "Hole 6 Par 4")
    r.par = {5: 4}   # (carried over from the hole before, with no par on the banner)
    assert not engine._canned_wrap("Hole 5", "Hole 6 Par 4")
    r.hole_number = lambda q: None   # (start hole not known: the banner can't be matched)
    assert not engine._canned_wrap("Hole 5 Par 5", "Hole 6 Par 4")
    # Into the ninth of a nine the setup only guessed: not "the last hole", as it may run on.
    make_pack(tmp_path / "packs", "segment", {"segment/par/par4": [[("pbp", "Par.", "Par.")]],
                                              "segment/par/final": [[("pbp", "Last.", "Last.")]]})
    r.seq, r.holes, r.holes_confirmed, r.par, r.hole_number = 9, 9, False, {8: 5}, lambda q: q
    r.card_score = lambda s, q: 5 if q == 8 else None
    aired.clear()
    assert engine._canned_wrap("Hole 8 Par 5", "Hole 9 Par 4") and aired == [["Par."]]
    r.holes_confirmed = True
    assert engine._canned_wrap("Hole 8 Par 5", "Hole 9 Par 4") and aired[-1] == ["Last."]


async def test_a_canned_wrap_after_speech_holds_no_one_up_and_drops_once_play_moves_on(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    engine, _ = _engine(tmp_path, preset="custom", custom=["segment"], voice="live")
    make_pack(tmp_path / "packs", "segment", {"segment/par/par4": [[("pbp", "Par.", "Par.")]]})
    monkeypatch.setattr(engine, "_on_air", lambda about=None: SimpleNamespace(spoken=lambda text: text))
    monkeypatch.setattr(engine, "_apply_log_corrections", lambda: None)
    monkeypatch.setattr(engine, "_display", lambda p: p)
    aired, gate = [], asyncio.Event()
    monkeypatch.setattr(engine, "_air_lines", lambda kind, lines, *a: aired.append([l.text for l in lines]))

    async def drain(timeout):
        await gate.wait()

    async def no_banter():
        pass

    monkeypatch.setattr(engine, "_drain_speech", drain)
    monkeypatch.setattr(engine, "_wait_out_held_banter", no_banter)
    side = SimpleNamespace(players=["David"], label="David")
    engine.round = r = SimpleNamespace(ended=False, seq=6, holes=18, holes_confirmed=True, sides=[side], par={5: 5},
                                       hole_number=lambda q: q, card_score=lambda s, q: 5 if q == 5 else None)
    engine.state.current_hole = "Hole 6 Par 4"
    assert engine._canned_wrap("Hole 5 Par 5", "Hole 6 Par 4", after_speech=True) and aired == []   # (not waited on)
    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert aired == [["Par."]]
    gate.clear()
    aired.clear()
    assert engine._canned_wrap("Hole 5 Par 5", "Hole 6 Par 4", after_speech=True)
    engine._shot_seq += 1   # (the next tee shot struck before the last hole's call finished)
    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert aired == []
    # A tee shot struck while the hole change waited on the last shot: counted from the change.
    gate.clear()
    seq = engine._shot_seq
    engine._shot_seq += 1
    assert engine._canned_wrap("Hole 5 Par 5", "Hole 6 Par 4", after_speech=True, shot_seq=seq)
    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert aired == []
    # A hole correction taking play back before the round's count moves.
    gate.clear()
    assert engine._canned_wrap("Hole 5 Par 5", "Hole 6 Par 4", after_speech=True)
    engine.state.current_hole = "Hole 5 Par 5"
    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert aired == []
    # A banner that flipped and flipped back while the wrap waited: the same hole now, but changed since.
    gate.clear()
    engine.state.current_hole = "Hole 6 Par 4"
    assert engine._canned_wrap("Hole 5 Par 5", "Hole 6 Par 4", after_speech=True)
    engine._hole_changes += 2
    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert aired == []


def test_the_canned_closer_grades_practice_on_the_index_and_features_the_better_side(tmp_path, monkeypatch):
    from types import SimpleNamespace

    engine, _ = _engine(tmp_path, preset="custom", custom=["closer"], voice="live")
    make_pack(tmp_path / "packs", "closer", {
        f"closer/{fmt}/{g}": [[("pbp", f"{g} for {{name}}.", g)]] for fmt in ("practice", "league") for g in ("great", "good", "middling", "rough", "disaster")})
    monkeypatch.setattr(engine, "_on_air", lambda about=None: SimpleNamespace(spoken=lambda text: text))

    def stats(gross_to_par, holes=18):
        pars = {q: 4 for q in range(1, holes + 1)}
        scores = {q: 4 for q in pars}
        scores[1] += gross_to_par
        return SimpleNamespace(holes_scored=holes, scores=scores, pars=pars, gross=sum(scores.values()), par=4 * holes)

    card = SimpleNamespace(par={h: 4 for h in range(1, 40)})   # (every hole's par certain: the card's)

    # Solo practice, a 28 index, 26 over: two better than the index says ("good"), not a disaster.
    tony = SimpleNamespace(players=["Tony"], label="Tony")
    r = SimpleNamespace(sides=[tony], is_league=False, is_tournament=False, holes=18, id=1, course_card=card, hole_number=lambda seq: seq, start_hole_assumed=False,  course="Pebble", side_stats=lambda s, shots: stats(26),
                        gross_side=lambda s: False, net_to_par_played=lambda s, st: None,
                        net_to_par=lambda s, st: None)
    monkeypatch.setattr(engine.league, "handicap", lambda p: 28.0)
    assert [line.text for line in engine._canned_closer(r)] == ["good for Tony."]
    # Nine holes of a planned eighteen, 14 over: what half the index says, as on a planned nine (not
    # graded on the gross, a disaster).
    r.side_stats = lambda s, shots: stats(14, holes=9)
    assert [line.text for line in engine._canned_closer(r)] == ["good for Tony."]

    # Two league sides both "good": the one further under names the closer.
    a, b = SimpleNamespace(players=["Ann"], label="Ann"), SimpleNamespace(players=["Bob"], label="Bob")
    r = SimpleNamespace(sides=[a, b], is_league=True, is_tournament=False, holes=18, id=1, course_card=card, hole_number=lambda seq: seq, start_hole_assumed=False,  course="Pebble", side_stats=lambda s, shots: stats(0),
                        gross_side=lambda s: False, net_to_par_played=lambda s, st: -1 if s is a else -3)
    assert [line.text for line in engine._canned_closer(r)] == ["good for Bob."]
    # A whole league round with its strokes but no per-hole share: net on the total, not the gross.
    r = SimpleNamespace(sides=[tony], is_league=True, is_tournament=False, holes=18, id=1, course_card=card, hole_number=lambda seq: seq, start_hole_assumed=False,  course="Pebble",
                        side_stats=lambda s, shots: stats(23), gross_side=lambda s: False,
                        net_to_par_played=lambda s, st: None, net_to_par=lambda s, st: st.gross - 25 - st.par)
    assert [line.text for line in engine._canned_closer(r)] == ["good for Tony."]
    # A played hole whose par is in doubt: no grade to go on.
    r.id, r.start_hole_assumed, r.hole_number = 9, False, lambda seq: seq + 9
    engine._par_doubts.add((9, 30))   # (another hole's)
    assert [line.text for line in engine._canned_closer(r)] == ["good for Tony."]
    engine._par_doubts.add((9, 12))
    assert engine._canned_closer(r) == []
    # (a first shot's label from before the start hole was put right names another hole: not the one checked)
    engine.state.shots.append(SimpleNamespace(round_id=9, hole_seq=3, hole="Hole 3, par 4"))
    assert engine._canned_closer(r) == []
    engine.state.shots.pop()
    engine._par_doubts.clear()
    r.course_card = SimpleNamespace(par={})   # (no card: a par the stats carried over from the hole before isn't sure)
    assert engine._canned_closer(r) == []
    r.course_card = card
    keep = r.side_stats
    def unpar(s, shots):   # (a scored hole the stats have no par for: grading without it skews the round)
        st = keep(s, shots)
        st.pars.pop(2)
        return st
    r.side_stats = unpar
    assert engine._canned_closer(r) == []
    r.side_stats = keep
    r.is_tournament = True   # (the pack's are league or practice)
    assert engine._canned_closer(r) == []
    # Off air, no pick (nor a history entry): an opener made then isn't taken as aired.
    r.is_tournament, engine.commentary_on = False, False
    assert engine._canned_closer(r) == []


def test_a_pack_item_is_played_only_once_its_line_settles_as_heard(tmp_path):
    from commentator.models import queue_line, settle_line

    engine, _ = _engine(tmp_path, preset="cheapest")
    make_pack(tmp_path / "packs", "flight", {"flight/tee/on_target": [_one("Line 0."), _one("Line 1.")]})
    engine.packs.deferred = True
    played = tmp_path / "packs" / "played.json"
    line = engine.packs.pick("flight", "flight/tee/on_target")[0][0]
    queue_line(line)
    engine._line_aired(line, 0.0, 0.0)   # (started, then the device failed)
    settle_line(line, False)
    assert not played.exists()
    line = engine.packs.pick("flight", "flight/tee/on_target")[0][0]
    queue_line(line)
    engine._line_aired(line, 0.0, 1.0)
    settle_line(line, True)
    assert played.exists()


def test_a_lie_the_round_file_corrected_is_told_apart_from_a_misread_of_the_same_place():
    from commentator.engine.shot import _lie_agrees

    assert _lie_agrees("Fringe", "green") and _lie_agrees("fringe", "fairway") and _lie_agrees("deep rough", "rough")
    assert _lie_agrees(None, "rough") and _lie_agrees("Green", None) and _lie_agrees("Waste Area", "sand")
    assert not _lie_agrees("green", "rough") and not _lie_agrees("fairway", "sand")


def test_another_language_keeps_every_line_live_whatever_the_preset():
    from commentator.config import Config

    fr = Config(commentary={"language": "fr"}, canned={"preset": "cheapest"})
    assert fr.canned.kinds() == () and not fr.canned.model_free
    assert Config(canned={"preset": "cheapest"}).canned.model_free


def test_a_pack_whose_manifest_has_no_cells_is_unreadable_not_an_error(tmp_path):
    import zipfile

    cfg = CannedConfig(dir=str(tmp_path), preset="custom", custom=["flight"])
    with zipfile.ZipFile(tmp_path / "en-broadcast.zip", "w") as z:
        z.writestr("manifest.json", '{"pack": "en-broadcast", "version": 1}')
    assert Packs(cfg).pick("flight", "flight/tee/on_target") is None
    assert not Packs(cfg).has("flight/tee/on_target") and not Packs(cfg).on("flight")
    # nor the old layout, one zip per line type with its cells at the top
    with zipfile.ZipFile(tmp_path / "en-broadcast.zip", "w") as z:
        z.writestr("manifest.json", json.dumps({"pack": "en-broadcast", "version": 1, "cells": {}}))
    assert not Packs(cfg).on("flight")
    # an item whose line is missing its words is never picked
    with zipfile.ZipFile(tmp_path / "en-broadcast.zip", "w") as z:
        z.writestr("manifest.json", json.dumps({"pack": "en-broadcast", "version": 1, "types": {"flight": {"cells": {
            "flight/tee/on_target": {"items": [[{"speaker": "pbp", "text": "Go.", "voiced": [], "audio": "audio/a.ogg"}]]}}}}}))
    assert Packs(cfg).on("flight") and Packs(cfg).pick("flight", "flight/tee/on_target") is None
    # nor one damaged so zipfile takes it for encrypted (a RuntimeError, not BadZipFile)
    path = tmp_path / "en-broadcast.zip"
    data = bytearray(path.read_bytes())
    data[data.rindex(b"PK\x01\x02") + 8] |= 1
    path.write_bytes(bytes(data))
    assert Packs(cfg).pick("flight", "flight/tee/on_target") is None


def test_a_canned_opener_names_players_not_guessed_teams(tmp_path, monkeypatch):
    from types import SimpleNamespace

    engine, _ = _engine(tmp_path, preset="custom", custom=["opener"], voice="live")
    make_pack(tmp_path / "packs", "opener", {
        f"opener/casual/{t}": [[("pbp", "Welcome {name}.", "Welcome.")]] for t in ("morning", "afternoon", "evening")})
    make_pack(tmp_path / "packs", "first_tee", {"first_tee/par4": [[("pbp", "To the tee.", "To the tee.")]]})
    monkeypatch.setattr(engine, "_on_air", lambda about=None: SimpleNamespace(spoken=lambda text: text))
    sides = [SimpleNamespace(players=["Josh", "Sam"], label="Aces"), SimpleNamespace(players=["Tony"], label="Duffers")]
    r = SimpleNamespace(sides=sides, is_league=False, is_tournament=False, course="Pebble", course_card=None,
                        start_hole=None, start_hole_assumed=True, teams_guessed=lambda: True)
    assert [line.text for line in engine._canned_opener(r, preround=True)] == ["Welcome Josh, Sam and Tony."]
    r.teams_guessed = lambda: False
    assert [line.text for line in engine._canned_opener(r, preround=True)] == ["Welcome Aces and Tony."]
    # The first tee's call by its par: none where the course card and the banner disagree on it.
    engine.state.current_hole, r.start_hole, r.start_hole_assumed = "Hole 1, par 4, 400 yards", 1, False
    r.course_card = SimpleNamespace(par={1: 4})
    lines = engine._canned_opener(r)
    assert [line.text for line in lines] == ["Welcome Aces and Tony.", "To the tee."]
    assert [getattr(line, "_opener_intro", False) for line in lines] == [True, False]   # (a tournament's held one drops it)
    assert getattr(engine._canned_opener(r, "Sam")[-1], "_starter", None) == "Sam"   # (held: dropped for another starter)
    assert getattr(lines[-1], "_tee_par", None) == 4   # (and for another opening par once the start's confirmed)
    r.course_card = SimpleNamespace(par={1: 5})
    assert "To the tee." not in [line.text for line in engine._canned_opener(r)]
    r.start_hole_assumed = True   # (a numbered banner's hole: its card par checked all the same)
    assert "To the tee." not in [line.text for line in engine._canned_opener(r)]


def test_banter_asides_wait_for_the_booth_to_be_on_air(tmp_path, monkeypatch):
    from types import SimpleNamespace

    engine, _ = _engine(tmp_path, preset="custom", custom=["banter"], voice="live")
    make_pack(tmp_path / "packs", "banter", {"banter/weather": [[("pbp", "Nice day.", "Nice day."),
                                                                   ("colour", "Lovely.", "Lovely.")]]})
    started = []
    monkeypatch.setattr(engine, "_aside_task", lambda coro, name: (coro.close(), started.append(name)))
    r = SimpleNamespace(ended=False, seq=2)
    engine.news = object()   # (another aside service up from an on-air start)
    engine.commentary_on = False
    engine._maybe_prep_asides(r)
    assert started == [] and engine._aside_nines == set()
    engine.commentary_on, r.seq = True, 3
    engine._maybe_prep_asides(r)
    assert started == ["aside-prep"] and engine._aside_nines == {0}


async def test_banter_a_nine_could_not_pick_off_air_is_picked_at_its_next_on_air_hole(tmp_path, monkeypatch):
    from types import SimpleNamespace

    engine, _ = _engine(tmp_path, preset="custom", custom=["banter"], voice="live")
    make_pack(tmp_path / "packs", "banter", {"banter/weather": [[("pbp", "Nice day.", "Nice day."),
                                                                   ("colour", "Lovely.", "Lovely.")],
                                                                  [("pbp", "Windy.", "Windy."),
                                                                   ("colour", "Very.", "Very.")]]})
    monkeypatch.setattr(engine, "_on_air", lambda about=None: SimpleNamespace(spoken=lambda text: text))
    async def voiced(lines):
        return lines, [None] * len(lines)

    monkeypatch.setattr(engine, "_voice_ahead", voiced)
    monkeypatch.setattr(canned, "BANTER", ["weather"])
    tasks = []
    monkeypatch.setattr(engine, "_aside_task", lambda coro, name: tasks.append(coro))
    engine.round = r = SimpleNamespace(ended=False, seq=2)
    engine._aside_nines = {0}   # (its prep under way when the booth went off air)
    engine.commentary_on = False
    await engine._prepare_banter(r, 2, 0)
    assert engine._banter_owed == {0: 2} and not engine._news_bits
    r.seq = 3
    engine._maybe_prep_asides(r)
    assert tasks == []   # (still off air)
    engine.commentary_on = True
    engine._maybe_prep_asides(r)
    assert len(tasks) == 1 and engine._banter_owed == {}
    await tasks[0]
    assert [b.kind for b in engine._news_bits] == ["banter", "banter"]
