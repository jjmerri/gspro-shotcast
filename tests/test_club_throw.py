"""Club throws: GSPro's Shift+C, told from typing, and the booth's line about it."""
import asyncio
import json
import time
from types import SimpleNamespace

from commentator.club_throw import VK_C, VK_SHIFT, ThrowFilter
from commentator.hud import Hud
from commentator.models import Shot
from commentator.state import ShotRecord
from tests.test_round import _engine

SHIFT, C, O, R = VK_SHIFT, VK_C, 0x4F, 0x52
LINES = [{"speaker": "pbp", "text": "And there goes the club, straight into the gallery."},
         {"speaker": "color", "text": "That driver had it coming after that swing, to be fair."}]


def _keys(filt, frames, front=True):
    """Feed (time, held keys) frames; the throws confirmed by the end."""
    out = []
    for t, held in frames:
        out += filt.feed(t, held, lambda: front)
    return out


def test_shift_c_in_gspro_is_a_throw():
    frames = [(0.0, []), (0.1, [SHIFT]), (0.2, [SHIFT, C]), (0.3, []), (1.1, []), (1.25, [])]
    assert _keys(ThrowFilter(), frames) == [0.2]


def test_typing_a_name_with_a_capital_c_is_not_a_throw():
    # "Corey": Shift+C then o, r, e, y within the second.
    frames = [(0.0, [SHIFT]), (0.1, [SHIFT, C]), (0.2, [O]), (0.3, [R]), (0.4, []), (2.0, [])]
    assert _keys(ThrowFilter(), frames) == []
    # "Mac": typed just before.
    frames = [(0.0, [0x4D]), (0.1, []), (0.3, [SHIFT]), (0.4, [SHIFT, C]), (0.5, []), (2.0, [])]
    assert _keys(ThrowFilter(), frames) == []


def test_c_without_shift_or_outside_gspro_is_not_a_throw():
    assert _keys(ThrowFilter(), [(0.0, [C]), (0.1, []), (2.0, [])]) == []
    assert _keys(ThrowFilter(), [(0.0, [SHIFT]), (0.1, [SHIFT, C]), (0.2, []), (2.0, [])], front=False) == []


def test_held_c_is_one_press_and_repeats_each_count():
    filt = ThrowFilter()
    frames = [(0.0, [SHIFT]), (0.1, [SHIFT, C]), (0.2, [SHIFT, C]), (0.3, [SHIFT]), (0.4, [SHIFT, C]),
              (0.5, [SHIFT]), (2.0, [])]
    assert _keys(filt, frames) == [0.1, 0.4]


def test_shift_let_go_before_c_is_not_a_throw():
    assert _keys(ThrowFilter(), [(0.0, [SHIFT]), (0.025, [C]), (0.1, []), (2.0, [])]) == []


class _ThrowLLM:
    provider, model = "fake", "fake"

    def __init__(self):
        self.prompts = []

    async def complete_json(self, system, user, schema, images=None, **_):
        from commentator.llm.base import LLMResult
        self.prompts.append(user)
        return LLMResult(text=json.dumps({"lines": LINES}), input_tokens=10, output_tokens=10)


def _booth(tmp_path):
    e = _engine(tmp_path)
    e.live_llm = _ThrowLLM()
    e.commentary_on = True
    e.speech.is_idle = lambda: True
    e._gspro_idx = lambda name, scores=False: {"Paul": 0, "Dan": 1}.get(name)
    e.gspro.active_player = 0   # Paul up
    e.round = SimpleNamespace(
        id=1, ended=False, is_league=False, is_tournament=False, course="Pebble Beach", seq=4, format="stroke",
        roster={"Paul": "Paul", "Dan": "Dan"}, colour_teams=False, anonymous_players=lambda: set(), league_aliases={},
        standing_fact=lambda through: f"On the card after {through} holes: Paul leads by 2 shots.",
        sides=[SimpleNamespace(label="Paul", players=["Paul"], key="Paul")],
        side_for=lambda p: SimpleNamespace(label="Paul", players=["Paul"], key="Paul") if p == "Paul" else None,
        par_type_to_par=lambda side, through, recs: {4: (2, 3)}, renamed={})
    e.round.current_name = lambda g: e.round.renamed.get(g, g)
    e.hole_number = 4
    return e


def _shot(e, n, ago, **kw):
    rec = ShotRecord(player="Paul", shot=Shot(club="DR", carry=212.0), hole="hole 4 par 4",
                     hud=Hud(lie="Deep Rough", to_pin="190 yds"), round_id=1, hole_seq=4, par=4,
                     lie_before="Tee", shot_number=n, impact_at=time.monotonic() - ago, **{"tags": [], **kw})
    e.state.shots.append(rec)
    return rec


async def _throw(e):
    e._throw_last_at = None   # (GSPro's gap between throws, long past)
    e._club_thrown(time.monotonic())
    await e._throw_task


def _said(e):
    return [tuple(r) for r in e.store.db.execute("SELECT kind, text FROM lines")]


async def test_a_throw_after_a_bad_drive_is_about_that_drive(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=5)
    await _throw(e)
    prompt = e.live_llm.prompts[0]
    assert "Paul just threw the club in frustration." in prompt
    assert "Paul's last shot (5 seconds before the throw): stroke 1, a driver from the tee that carried 212 yards and " \
           "finished in the deep rough." in prompt
    assert "The hole is a par 4." in prompt
    assert "Paul is 2 over par through 3 holes." in prompt and "Paul leads by 2 shots" in prompt
    assert "never keys, buttons, a game or a simulator" in prompt
    assert _said(e) == [("club-throw", LINES[0]["text"]), ("club-throw", LINES[1]["text"])]

    # Again on the same hole: counted, but one word a hole is enough.
    await _throw(e)
    assert len(e.live_llm.prompts) == 1
    # A later hole: the habit is in the facts.
    e.round.seq = e.hole_number = 5
    await _throw(e)
    assert "That's Paul's third club throw this round." in e.live_llm.prompts[1]


async def test_a_throw_before_any_shot_says_so(tmp_path):
    e = _booth(tmp_path)
    e.round.seq = e.hole_number = 1
    e._last_setup = (Hud(player_text="Paul", shot_number=1, to_pin="410 yds", lie="Tee"), e._shot_seq, None, time.monotonic() - 1)
    await _throw(e)
    prompt = e.live_llm.prompts[0]
    assert "Paul hasn't hit a shot yet this round" in prompt
    assert "Up next: Paul is up" in prompt
    assert len(_said(e)) == 2


async def test_no_call_outside_a_round_off_air_or_once_a_ball_is_struck(tmp_path):
    e = _booth(tmp_path)
    e.round.ended = True
    e._club_thrown(time.monotonic())
    assert e._throw_task is None
    e.round.ended, e.commentary_on, e._throw_last_at = False, False, None
    e._club_thrown(time.monotonic())
    assert e._throw_task is None

    e.commentary_on, e._throw_last_at = True, None
    e._club_thrown(time.monotonic())
    e._shot_seq += 1   # the next ball is struck before the line is written
    await e._throw_task
    assert e.live_llm.prompts == [] and _said(e) == []

    # Struck in the second between the press and its confirmation: not the throw's shot either.
    e._throw_last_at = None
    pressed = time.monotonic() - 0.5
    _shot(e, 2, ago=0.2)
    e._impact_times[e._shot_seq] = time.monotonic() - 0.2
    e._club_thrown(pressed)
    await e._throw_task
    assert e.live_llm.prompts == []


async def test_a_busy_booth_drops_the_line(tmp_path):
    e = _booth(tmp_path)
    e.THROW_IDLE_WAIT = 0.2
    e.speech.is_idle = lambda: False
    _shot(e, 2, ago=3)
    await _throw(e)
    assert e.live_llm.prompts == [] and _said(e) == []   # (not even written: its prompt would be stale)


async def test_the_shot_in_the_air_is_called_before_the_throw(tmp_path):
    e = _booth(tmp_path)
    called = asyncio.Event()
    shot_task = asyncio.create_task(called.wait())
    e._shot_tasks.add(shot_task)
    e._club_thrown(time.monotonic())
    await asyncio.sleep(0.3)
    assert e.live_llm.prompts == []
    _shot(e, 1, ago=2)
    called.set()
    await e._throw_task
    assert "stroke 1, a driver" in e.live_llm.prompts[0]

    # Still being called when the wait runs out: no throw line.
    e.round.seq = 5
    e.THROW_SHOT_WAIT = 0.1
    e._shot_tasks.add(asyncio.create_task(asyncio.sleep(5)))
    await _throw(e)
    assert len(e.live_llm.prompts) == 1


async def test_a_throw_while_the_last_is_being_written_is_called_next(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=5)
    e._club_thrown(time.monotonic())
    while not e.live_llm.prompts:
        await asyncio.sleep(0.01)
    e._throw_last_at, e.round.seq = None, 5   # (a throw on the next hole, for the test)
    e._club_thrown(time.monotonic())
    await e._throw_task
    assert "second club throw" in e.live_llm.prompts[-1] and "second club throw" not in e.live_llm.prompts[0]


async def test_a_mulligan_is_still_the_swing_that_set_it_off(tmp_path):
    e = _booth(tmp_path)
    other = _shot(e, 1, ago=20)
    other.player = "Dan"
    _shot(e, 1, ago=4, mulligan=True)
    await _throw(e)
    prompt = e.live_llm.prompts[0]
    assert "Paul just threw" in prompt and "then taken back, a mulligan" in prompt


async def test_a_held_shot_is_called_before_the_throw(tmp_path):
    # GSPro's log source: struck and counted, but no shot handler or record until the ball stops.
    e = _booth(tmp_path)
    e._shot_seq = 1
    e._impact_times[1] = time.monotonic() - 1
    e._club_thrown(time.monotonic())
    await asyncio.sleep(0.3)
    assert e.live_llm.prompts == []
    _shot(e, 1, ago=1, impact_seq=1)
    await e._throw_task
    assert "stroke 1, a driver" in e.live_llm.prompts[0]


async def test_a_press_before_the_round_started_is_not_called(tmp_path):
    e = _booth(tmp_path)
    e._round_started_at = time.monotonic()
    e._club_thrown(e._round_started_at - 0.5)
    assert e._throw_task is None


async def test_joined_partway_never_claims_no_shot_yet(tmp_path):
    e = _booth(tmp_path)   # hole 4 of the round, no strokes seen
    e._last_setup = (Hud(player_text="Paul", shot_number=3, to_pin="120 yds", lie="Fairway"), e._shot_seq, None, time.monotonic() - 1)
    await _throw(e)
    assert "hasn't hit a shot" not in e.live_llm.prompts[0] and "last shot" not in e.live_llm.prompts[0]


async def test_presses_closer_than_gspros_gap_are_one_throw(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=3)
    now = time.monotonic()
    e._club_thrown(now - 4)
    e._club_thrown(now)               # GSPro throws one club every 5 seconds at most
    await e._throw_task
    assert len(e.live_llm.prompts) == 1 and e._throws == {1: {"Paul": 1}}


async def test_a_metric_carry_is_told_in_yards(tmp_path):
    e = _booth(tmp_path)
    rec = _shot(e, 1, ago=3)
    rec.shot = Shot(club="7I", carry=150.0, units="Meters")
    await _throw(e)
    assert "a 7-iron from the tee that carried 164 yards" in e.live_llm.prompts[0]


async def test_an_old_swing_and_no_setup_at_the_press_leave_it_anonymous(tmp_path):
    e = _booth(tmp_path)
    e.gspro.active_player = None      # GSPro's log not followed
    _shot(e, 1, ago=120)              # Paul's swing, two minutes ago
    pressed = time.monotonic()
    # Dan's setup, read only after the press: not who was over the ball then.
    e._last_setup = (Hud(player_text="Dan", shot_number=1, to_pin="400 yds", lie="Tee"), e._shot_seq, None, pressed + 0.5)
    e._club_thrown(pressed)
    await e._throw_task
    prompt = e.live_llm.prompts[0]
    assert "The player just threw the club" in prompt and "Paul just threw" not in prompt
    assert "last shot" not in prompt and "hasn't hit" not in prompt and e._throws == {1: {}}


async def test_a_setup_from_before_gspro_switched_players_is_not_the_thrower(tmp_path):
    e = _booth(tmp_path)
    e._last_setup = (Hud(player_text="Paul", shot_number=1, to_pin="400 yds", lie="Tee"), e._shot_seq, "Paul",
                     time.monotonic() - 2)
    e._last_setup = (*e._last_setup[:2], 0, e._last_setup[3])
    e.gspro.active_player = 2         # a slot that isn't anyone the round knows
    await _throw(e)
    assert "The player just threw the club" in e.live_llm.prompts[0]


async def test_the_active_player_threw_it_not_whoever_just_swung(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=3)                # Paul's drive; GSPro has moved on to Dan
    e.gspro.active_player = 1
    await _throw(e)
    prompt = e.live_llm.prompts[0]
    assert "Dan just threw" in prompt and "driver" not in prompt and "hasn't hit" not in prompt
    assert e._throws == {1: {"Dan": 1}}


async def test_the_corrected_lie_is_told(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=3, rest_lie="Fairway", synced=True)
    await _throw(e)
    assert "Paul's last shot" in e.live_llm.prompts[0] and "finished in the fairway" in e.live_llm.prompts[0]


async def test_a_throw_whose_line_went_stale_still_counts(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=3)
    e._club_thrown(time.monotonic())
    e._shot_seq += 1
    await e._throw_task
    assert e.live_llm.prompts == [] and e._throws == {1: {"Paul": 1}}


async def test_no_throw_on_the_range_or_in_practice_nor_a_call_for_a_shot_never_recorded(tmp_path):
    e = _booth(tmp_path)
    e._practice = True
    e._club_thrown(time.monotonic())
    assert e._throw_task is None
    e._practice = False

    # Dan swung first; Paul's stroke is struck but GSPro's log never delivers it in time.
    _shot(e, 1, ago=20).player = "Dan"
    e.THROW_SHOT_WAIT, e._shot_seq = 0.2, 2
    e._impact_times[2] = time.monotonic() - 0.05
    await _throw(e)
    assert e.live_llm.prompts == [] and e._throws == {1: {"Paul": 1}}


async def test_club_throws_turned_off_calls_nothing(tmp_path):
    e = _booth(tmp_path)
    e.cfg.commentary.club_throws = False
    e._club_thrown(time.monotonic())
    assert e._throw_task is None and e._throws == {1: {"Paul": 1}}   # (still on the tally, should it come back on)


async def test_a_splash_is_told_and_only_the_aired_call_is_in_the_prompt(tmp_path):
    from commentator.models import Line
    e = _booth(tmp_path)
    _shot(e, 1, ago=4, tags=["in_water"])
    e.state.record_lines([Line("pbp", "Hooking left... and that is wet.")])
    await _throw(e)
    prompt = e.live_llm.prompts[0]
    assert "carried 212 yards, into the water." in prompt and "deep rough" not in prompt
    assert prompt.index("that is wet") > prompt.index("Recent lines")


async def test_a_practice_swing_long_ago_does_not_hold_up_a_throw(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=200)
    e._shot_seq = 2
    e._impact_times[2] = time.monotonic() - 90   # struck in practice mode: never recorded
    e._last_setup = (Hud(player_text="Paul", shot_number=2, to_pin="150 yds", lie="Fairway"), 2, None,
                     time.monotonic() - 1)
    await _throw(e)
    assert "Paul just threw" in e.live_llm.prompts[0]


async def test_the_player_up_at_the_keypress_threw_it_not_the_next_one(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=3)
    pressed = time.monotonic()
    e._throw_down(pressed)            # Paul up as Shift+C goes down
    e.gspro.active_player = 1         # GSPro moves on to Dan before it's told from typing
    e._club_thrown(pressed)
    await e._throw_task
    assert "Paul just threw" in e.live_llm.prompts[0] and e._throws == {1: {"Paul": 1}}


async def test_a_muted_throw_still_starts_gspros_gap_and_a_queued_one_keeps_its_hole(tmp_path):
    e = _booth(tmp_path)
    e.speech.muted = True
    now = time.monotonic()
    e._club_thrown(now - 2)
    e.speech.muted = False
    e._club_thrown(now)               # GSPro ignored this one
    assert e._throw_task is None

    # Thrown on hole 4, called once the round's on hole 5: hole 5's throw is still to come.
    e._throw_last_at = None
    e._club_thrown(time.monotonic())
    e.round.seq = 5
    await e._throw_task
    assert e.live_llm.prompts == [] and (1, 5) not in e._throw_holes
    assert e._throws == {1: {"Paul": 2}}    # (the muted one counts too)


async def test_a_throw_told_from_typing_on_the_next_hole_is_the_last_holes(tmp_path):
    e = _booth(tmp_path)
    pressed = time.monotonic()
    e._throw_down(pressed)            # on hole 4
    e.round.seq = 5                   # the next hole comes up before it's confirmed
    e._club_thrown(pressed)
    await e._throw_task
    assert e.live_llm.prompts == [] and (1, 5) not in e._throw_holes and e._throws == {1: {"Paul": 1}}


async def test_muted_while_writing_leaves_the_hole_open(tmp_path):
    e = _booth(tmp_path)
    compose = e._compose

    async def muted_meanwhile(*a, **kw):
        e.speech.muted = True
        return await compose(*a, **kw)
    e._compose = muted_meanwhile
    await _throw(e)
    assert _said(e) == [] and e._throw_holes == set()


async def test_a_reaction_nobody_heard_leaves_the_hole_open(tmp_path):
    from commentator.models import queue_line, settle_line
    e = _booth(tmp_path)
    queued = []
    e.speech.say = lambda lines, **kw: [queue_line(x) or queued.append(x) for x in lines]
    await _throw(e)
    assert e._throw_holes == {(1, 4)}       # held while it's queued
    settle_line(queued[0], True)
    settle_line(queued[1], False)
    assert e._throw_holes == {(1, 4)}       # half of it was heard
    e._throw_holes.clear()
    await _throw(e)
    for x in queued[2:]:
        settle_line(x, False)               # (a voice that never came)
    assert e._throw_holes == set()


async def test_off_air_and_back_while_writing_drops_the_line(tmp_path):
    e = _booth(tmp_path)
    compose = e._compose

    async def off_and_back(*a, **kw):
        e.set_commentary(False)
        e.set_commentary(True)
        return await compose(*a, **kw)
    e._compose = off_and_back
    await _throw(e)
    assert _said(e) == [] and e._throw_holes == set()


async def test_a_confirmed_misread_slot_is_still_the_thrower(tmp_path):
    e = _booth(tmp_path)
    e.round.roster = {"Pau1": "Paul", "Dan": "Dan"}
    e._gspro_idx = lambda name, scores=False: {"Pau1": 0, "Dan": 1}.get(name)
    await _throw(e)
    assert "Paul just threw" in e.live_llm.prompts[0]


async def test_a_press_in_practice_confirmed_back_in_the_round_is_not_a_throw(tmp_path):
    e = _booth(tmp_path)
    pressed = time.monotonic()
    e._practice = True
    e._throw_down(pressed)
    e._practice = False
    e._club_thrown(pressed)
    assert e._throw_task is None and e._throws == {}


async def test_a_throw_confirmed_once_in_practice_still_counts(tmp_path):
    e = _booth(tmp_path)
    pressed = time.monotonic()
    e._throw_down(pressed)            # on hole 4, in the round
    e._practice = True
    e._club_thrown(pressed)
    assert e._throw_task is None and e._throws == {1: {"Paul": 1}}
    # Or the round ends meanwhile.
    e._practice, e._throw_last_at, pressed = False, None, time.monotonic()
    e._throw_down(pressed)
    e.round.ended = True
    e._club_thrown(pressed)
    assert e._throw_task is None and e._throws == {1: {"Paul": 2}}


async def test_a_name_corrected_midround_keeps_the_players_tally(tmp_path):
    e = _booth(tmp_path)
    e.round.roster = {"Pau1": None, "Dan": "Dan"}
    e._gspro_idx = lambda name, scores=False: {"Pau1": 0, "Dan": 1}.get(name)
    await _throw(e)
    e.round.roster["Pau1"] = "Paul"   # the players confirmed who Pau1 is
    e.round.seq = 5
    await _throw(e)
    assert "That's Paul's second club throw" in e.live_llm.prompts[1] and e._throws == {1: {"Pau1": 2}}


async def test_a_respelled_guest_and_a_shared_league_name_keep_each_slots_tally(tmp_path):
    e = _booth(tmp_path)
    e.round.roster = {"Pau1": None, "Dan": "Dan"}
    e._gspro_idx = lambda name, scores=False: {"Pau1": 0, "Paul": 0, "Dan": 1}.get(name)
    await _throw(e)
    e.round.roster, e.round.renamed = {"Paul": None, "Dan": "Dan"}, {"Pau1": "Paul"}   # respelled
    e.round.seq = 5
    await _throw(e)
    assert "That's Paul's second club throw" in e.live_llm.prompts[1]

    # Two GSPro slots for the same member: the slot up is the one counted.
    e.round.roster = {"Mike": "Mike", "MikeD": "Mike"}
    e._gspro_idx = lambda name, scores=False: {"Mike": 0, "MikeD": 1}.get(name)
    e.gspro.active_player = 1
    e.round.seq = 6
    await _throw(e)
    assert e._throws[1].get("MikeD") == 1 and "Mike" not in e._throws[1]


async def test_the_player_box_spelling_picks_the_slot_when_two_share_a_member(tmp_path):
    e = _booth(tmp_path)
    e.gspro.active_player = None
    e.round.roster = {"Mike": "Mike", "MikeD": "Mike"}
    e._player = lambda *texts: "Mike"
    e._last_setup = (Hud(player_text="MikeD", shot_number=2, to_pin="150 yds", lie="Fairway"), e._shot_seq, None,
                     time.monotonic() - 1)
    await _throw(e)
    assert e._throws == {1: {"MikeD": 1}}


async def test_a_transcript_failure_still_frees_the_hole_if_nothing_is_heard(tmp_path):
    from commentator.models import queue_line, settle_line
    e = _booth(tmp_path)
    queued = []
    e.speech.say = lambda lines, **kw: [queue_line(x) or queued.append(x) for x in lines]

    def broken(*a, **kw):
        raise OSError("disk full")
    e._write_transcript = broken
    await _throw(e)
    for x in queued:
        settle_line(x, False)
    assert len(queued) == 2 and e._throw_holes == set()
