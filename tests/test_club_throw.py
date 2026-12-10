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
    e.THROW_GROUP_SECONDS, e.THROW_CONFIRM_SECONDS = 0.05, 0.0
    e.speech.is_idle = lambda: True
    e.round = SimpleNamespace(
        id=1, ended=False, is_league=False, is_tournament=False, course="Pebble Beach", seq=4, format="stroke",
        roster={"Paul": "Paul"}, colour_teams=False, anonymous_players=lambda: set(), league_aliases={},
        standing_fact=lambda through: f"On the card after {through} holes: Paul leads by 2 shots.",
        sides=[SimpleNamespace(label="Paul", players=["Paul"], key="Paul")],
        side_for=lambda p: SimpleNamespace(label="Paul", players=["Paul"], key="Paul") if p == "Paul" else None,
        par_type_to_par=lambda side, through, recs: {4: (2, 3)})
    e.hole_number = 4
    return e


def _shot(e, n, ago, **kw):
    rec = ShotRecord(player="Paul", shot=Shot(club="DR", carry=212.0), hole="hole 4 par 4",
                     hud=Hud(lie="Deep Rough", to_pin="190 yds"), round_id=1, hole_seq=4, par=4,
                     lie_before="Tee", shot_number=n, impact_at=time.monotonic() - ago, **{"tags": [], **kw})
    e.state.shots.append(rec)
    return rec


async def _throw(e, presses=1):
    for _ in range(presses):
        e._club_thrown(time.monotonic())
    await e._throw_task


def _said(e):
    return [tuple(r) for r in e.store.db.execute("SELECT kind, text FROM lines")]


async def test_a_throw_after_a_bad_drive_is_about_that_drive(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=5)
    await _throw(e, presses=3)
    prompt = e.live_llm.prompts[0]
    assert "Paul just threw the club in frustration, 3 times in a row." in prompt
    assert "Paul's last shot (5 seconds before the throw): stroke 1, a driver from the tee that carried 212 yards and " \
           "finished in the deep rough." in prompt
    assert "The hole is a par 4." in prompt
    assert "Paul is 2 over par through 3 holes." in prompt and "Paul leads by 2 shots" in prompt
    assert "never keys, buttons, a game or a simulator" in prompt
    assert _said(e) == [("club-throw", LINES[0]["text"]), ("club-throw", LINES[1]["text"])]

    # Again on the same round: the habit is in the facts.
    await _throw(e)
    assert "That's Paul's second club throw this round." in e.live_llm.prompts[1]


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
    e.round.ended, e.commentary_on = False, False
    e._club_thrown(time.monotonic())
    assert e._throw_task is None

    e.commentary_on = True
    e._club_thrown(time.monotonic())
    e._shot_seq += 1   # the next ball is struck before the line is written
    await e._throw_task
    assert e.live_llm.prompts == [] and _said(e) == []

    # Struck in the second between the press and its confirmation: not the throw's shot either.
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


async def test_presses_still_being_confirmed_join_the_outburst(tmp_path):
    e = _booth(tmp_path)
    e.THROW_GROUP_SECONDS, e.THROW_CONFIRM_SECONDS = 0.5, 0.3
    now = time.monotonic()
    e._club_thrown(now - 0.3)
    await asyncio.sleep(0.2)          # the second press, made 0.3s later, is confirmed a moment after
    e._club_thrown(now)
    await e._throw_task
    assert len(e.live_llm.prompts) == 1 and "2 times in a row" in e.live_llm.prompts[0]


async def test_a_metric_carry_is_told_in_yards(tmp_path):
    e = _booth(tmp_path)
    rec = _shot(e, 1, ago=3)
    rec.shot = Shot(club="7I", carry=150.0, units="Meters")
    await _throw(e)
    assert "a 7-iron from the tee that carried 164 yards" in e.live_llm.prompts[0]


async def test_an_old_swing_and_no_setup_at_the_press_leave_it_anonymous(tmp_path):
    e = _booth(tmp_path)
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
    e.gspro.active_player = "Dan"
    await _throw(e)
    assert "The player just threw the club" in e.live_llm.prompts[0]


async def test_an_unknown_hitter_is_nobody_and_the_corrected_lie_is_told(tmp_path):
    e = _booth(tmp_path)
    rec = _shot(e, 1, ago=3, rest_lie="Fairway", synced=True)
    rec.player = "unknown"
    await _throw(e)
    await _throw(e)
    prompt = e.live_llm.prompts[-1]
    assert "The player's last shot" in prompt and "finished in the fairway" in prompt
    assert "second club throw" not in prompt and e._throws == {1: {}}


async def test_a_throw_whose_line_went_stale_still_counts(tmp_path):
    e = _booth(tmp_path)
    _shot(e, 1, ago=3)
    e._club_thrown(time.monotonic())
    e._shot_seq += 1
    await e._throw_task
    assert e.live_llm.prompts == [] and e._throws == {1: {"Paul": 1}}


async def test_no_throw_on_the_range_or_in_practice_and_none_charged_for_a_shot_never_recorded(tmp_path):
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
    assert e.live_llm.prompts == [] and e._throws == {}


async def test_club_throws_turned_off_calls_nothing(tmp_path):
    e = _booth(tmp_path)
    e.cfg.commentary.club_throws = False
    e._club_thrown(time.monotonic())
    assert e._throw_task is None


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
