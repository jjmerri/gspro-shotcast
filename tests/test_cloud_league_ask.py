"""A paired booth asks "League round?" when the players' answer would decide a round it can't
(engine/leagues.py, _ask_league_round): who's asked and when, what each answer does to the round
and the hint it sends, no answer, a restart, the question withdrawn; an unpaired booth or a replay
never asks."""
import asyncio

import pytest

from commentator import cloud_league
from commentator.cloud_league import LEAGUE, NOT_LEAGUE, UNDECIDED
from commentator.hud import Hud, OtherPlayer
from commentator.models import RoundEndEvent
from tests.test_cloud_league import L1, L2, _hint, _start, booth, keep, one, pack, setup


class Asked:
    """The questions put on screen (popup.Choice), each answerable as a press of its button."""

    def __init__(self):
        self.all = []

    def make(self, title, detail, options, on_answer, where=None):
        q = _Q(title, detail, options, on_answer)
        self.all.append(q)
        return q


class _Q:
    def __init__(self, title, detail, options, on_answer):
        self.title, self.detail, self.options, self.on_answer = title, detail, options, on_answer
        self.shown = self.closed = False

    def show(self):
        self.shown = True
        return self

    def close(self):
        self.closed = True

    async def press(self, text):
        self.on_answer(self.options.index(text))
        await asyncio.sleep(0)   # (handed to the booth's loop, as from the box's thread)


@pytest.fixture
def asked(monkeypatch):
    from commentator import popup

    got = Asked()
    monkeypatch.setattr(popup, "Choice", got.make)
    return got


def two(tmp_path, **kw):
    a, b = setup("A League"), setup("B League")
    return booth(tmp_path, {L1: a, L2: b}, {L1: pack(L1, a), L2: pack(L2, b)}, **kw)


def _slots(e, r):
    return dict(e.store.db.execute("SELECT name, slot_id FROM round_slots WHERE round_uuid = ?", (r.uuid,)).fetchall())


def _shot(e, r, who):
    """A shot of the round's, stored and in memory, under `who`."""
    from commentator.models import Shot
    from commentator.state import ShotRecord

    e.store.record_shot(player=who, hole="hole 1 par 4", shot=Shot(club="Dr"), before=Hud(shot_number=1),
                        after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None,
                        course="Pebble Beach", is_league=False, record=r.uuid)
    e.state.shots.append(ShotRecord(player=who, shot=Shot(club="Dr"), hole="hole 1 par 4", hud=Hud(), tags=[],
                                    round_id=r.id, hole_seq=1))


async def _end(e):
    async def no_sign_off(rr, stats):
        pass

    e._sign_off = no_sign_off
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))


# ---- when it's asked ---------------------------------------------------------------------------

async def test_two_leagues_passing_are_asked_which_and_a_league_answer_plays_it_as_that_week(tmp_path, asked):
    e = two(tmp_path)
    r = await _start(e)
    assert not r.is_league and len(asked.all) == 1
    q = asked.all[0]
    assert q.title == "League round?" and q.shown
    assert q.options == ["A League, week 1", "B League, week 1", "Practice"]
    assert "Aces's week 1 round of A League, or Aces's week 1 round of B League, on Pebble Beach" in q.detail
    kept = cloud_league.decision(e.store.db, r.uuid)
    assert kept["outcome"] == UNDECIDED and kept["asked"] == sorted([L1, L2]) and _hint(e, r) is None
    marked = []
    e.store.mark_league = lambda after, record=None: marked.append(record) or 0
    await q.press("B League, week 1")
    assert r.is_league and r.schedule["week"] == 1 and r.league.cloud_id == L2 and e.league is r.league
    assert e.league.week_id == "wk_1" and r.sides[0].strokes is not None   # (its week's handicaps: strokes)
    kept = cloud_league.decision(e.store.db, r.uuid)
    assert (kept["outcome"], kept["league_id"], kept["how"]) == (LEAGUE, L2, "asked")
    slots = _slots(e, r)
    assert _hint(e, r) == {"how": "asked", "league_id": L2, "week_id": "wk_1",
                           "teams": {slots["MikeD"]: "tm_a", slots["Sarah"]: "tm_a"}, "asked": sorted([L1, L2])}
    assert marked == [r.uuid]   # (its shots so far are league shots now)


async def test_a_practice_answer_keeps_it_practice_and_says_so(tmp_path, asked):
    e = two(tmp_path)
    r = await _start(e)
    await asked.all[0].press("Practice")
    assert not r.is_league
    kept = cloud_league.decision(e.store.db, r.uuid)
    assert (kept["outcome"], kept["how"]) == (NOT_LEAGUE, "asked")
    assert _hint(e, r) == _hint(e, r, unanswered=True) == {"how": "asked", "league_id": None, "asked": sorted([L1, L2])}


async def test_a_misread_name_is_asked_and_a_yes_takes_the_member_and_their_team(tmp_path, asked):
    e = one(tmp_path)
    r = await _start(e, player_text="Mikee D E Shot 1 400.3 YDS")
    assert not r.is_league and r.roster.get("Mikee D") is None
    q = asked.all[0]
    assert q.options == ["Yes, it's league", "No, practice"]
    assert "Aces's week 1 round of Tuesday League on Pebble Beach" in q.detail
    _shot(e, r, "Mikee D")
    await q.press("Yes, it's league")
    assert r.is_league and r.roster["Mikee D"] == "Mike" and r.schedule["week"] == 1
    slots = _slots(e, r)
    assert _hint(e, r)["teams"] == {slots["Mikee D"]: "tm_a", slots["Sarah"]: "tm_a"}
    assert _hint(e, r)["how"] == "asked"
    # Every read of the name is the member's from here, and so are the shots so far, stored and in
    # memory; the slot keeps GSPro's name.
    assert e._player("Mikee D E Shot 2 120.0 YDS") == "Mike"
    assert [x.player for x in e.state.shots] == ["Mike"]
    assert e.store.db.execute("SELECT s.player, t.name, t.player FROM shots s JOIN round_slots t ON t.slot_id = s.slot_id"
                              " WHERE s.record_uuid = ?", (r.uuid,)).fetchall()[0][:] == ("Mike", "Mikee D", "Mike")
    assert cloud_league.decision(e.store.db, r.uuid)["aliases"] == {"mikee d": "Mike"}


async def test_a_misread_answered_yes_is_the_member_after_a_restart(tmp_path, asked):
    e = one(tmp_path)
    r = await _start(e, player_text="Mikee D E Shot 1 400.3 YDS")
    await asked.all[0].press("Yes, it's league")
    e2 = booth(tmp_path)
    e2.store = e.store
    e2.store.records.mine.discard(r.uuid)
    e2.gspro.first_hole = e2.gspro.current_hole = 0
    e2.current_course = "Pebble Beach"
    await e2._join_round(Hud(player_text="Mikee D E Shot 1 400.3 YDS", shot_number=1, hole_number=1,
                             others=[OtherPlayer("Sarah", "400 yards", "E")]))
    r2 = e2.round
    assert r2.uuid == r.uuid and r2.is_league and r2.roster["Mikee D"] == "Mike" and len(asked.all) == 1
    assert e2._player("Mikee D E Shot 3") == "Mike" and r2.side_for("Mike") is not None
    assert {s.team for s in r2.sides} == {"Aces"}
    slots = _slots(e2, r2)
    assert _hint(e2, r2)["teams"] == {slots["Mikee D"]: "tm_a", slots["Sarah"]: "tm_a"}


async def test_a_league_passing_on_a_stale_or_soon_replaced_setup_is_asked(tmp_path, asked):
    s = setup()
    e = booth(tmp_path, {L1: s}, {})   # (no pack yet)
    r = await _start(e)
    assert len(asked.all) == 1 and "Tuesday League" in asked.all[0].detail
    await asked.all[0].press("Yes, it's league")
    assert r.is_league and r.league.cloud_id == L1 and _hint(e, r)["week_id"] == "wk_1"
    e = booth(tmp_path / "pending", {L1: s}, {L1: pack(L1, s)})
    keep(tmp_path / "pending", {L1: s}, {L1: pack(L1, s)}, pending=(L1,))
    r = await _start(e)
    assert len(asked.all) == 2 and cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED


async def test_nothing_to_confirm_is_never_asked(tmp_path, asked):
    e = one(tmp_path)
    await _start(e, course="Augusta National")            # every league fails on fresh data: auto-null
    e = booth(tmp_path / "stale", {L1: setup()}, {})
    r = await _start(e, player_text="Walker E Shot 1", others=("Ranger",))   # a stale league that fails
    assert cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED
    e = one(tmp_path / "unread")
    r = await _start(e, course=None)                       # the course unread
    assert cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED
    e = booth(tmp_path / "none")                           # no league kept
    await _start(e)
    e = one(tmp_path / "decided")                          # decided: nothing to ask
    await _start(e)
    assert asked.all == []


WEEKS = ["Tuesday League, week 1", "Tuesday League, week 2", "Practice"]


async def test_a_player_added_moving_the_week_is_asked_which_week(tmp_path, asked):
    e = one(tmp_path)
    r = await _start(e)
    assert r.is_league and asked.all == []
    e._week_moved(r, e.league.entry_of("wk_2"))
    q = asked.all[0]
    assert q.options == WEEKS and cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED
    await q.press("Tuesday League, week 2")
    assert r.is_league and r.schedule["week"] == 2 and _hint(e, r)["week_id"] == "wk_2"
    # The round's own week.
    e = one(tmp_path / "own")
    r = await _start(e)
    e._week_moved(r, e.league.entry_of("wk_2"))
    await asked.all[1].press("Tuesday League, week 1")
    assert r.is_league and r.schedule["week"] == 1
    assert cloud_league.decision(e.store.db, r.uuid)["how"] == "asked" and _hint(e, r)["week_id"] == "wk_1"
    # Practice instead: the league round is made practice.
    e = one(tmp_path / "practice")
    r = await _start(e)
    e._week_moved(r, e.league.entry_of("wk_2"))
    await asked.all[2].press("Practice")
    assert not r.is_league and _hint(e, r) == {"how": "asked", "league_id": None, "asked": [L1]}


async def test_an_answered_round_whose_week_moves_is_asked_once_more_its_answer_standing(tmp_path, asked):
    e = two(tmp_path)
    r = await _start(e)
    await asked.all[0].press("A League, week 1")
    e._week_moved(r, e.league.entry_of("wk_2"))
    q = asked.all[1]
    assert q.options == ["A League, week 1", "A League, week 2", "Practice"]
    kept = cloud_league.decision(e.store.db, r.uuid)
    assert (kept["outcome"], kept["week_id"], kept["how"]) == (LEAGUE, "wk_1", "asked")   # (until they answer)
    await q.press("A League, week 2")
    assert r.schedule["week"] == 2 and cloud_league.decision(e.store.db, r.uuid)["week_id"] == "wk_2"
    e._week_moved(r, e.league.entry_of("wk_1"))   # (once more only: then undecided, as the booth's own)
    assert len(asked.all) == 2 and cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED


# ---- once, and no answer -------------------------------------------------------------------------

async def test_asked_once_and_no_answer_by_the_end_is_no_decision(tmp_path, asked):
    e = two(tmp_path)
    r = await _start(e)
    e._ask_league_round(r, e._pick.asks)   # (again: once a round)
    assert len(asked.all) == 1
    q = asked.all[0]
    await _end(e)
    assert q.closed
    kept = cloud_league.decision(e.store.db, r.uuid)
    assert kept["outcome"] == UNDECIDED and kept["asked"] == sorted([L1, L2])
    assert _hint(e, r) is None   # (an older server: it would refuse the `unanswered` hint)
    # A server whose sync lists it: the leagues asked about, and no decision.
    assert _hint(e, r, unanswered=True) == {"how": "unanswered", "asked": sorted([L1, L2])}
    await q.press("A League, week 1")   # too late
    assert not r.is_league and cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED


async def test_an_auto_decision_after_an_unanswered_question_still_names_the_leagues_asked(tmp_path, asked):
    e = two(tmp_path)
    r = await _start(e)
    e._keep_decision(r, LEAGUE, L1, "wk_1")
    assert _hint(e, r)["how"] == "auto" and _hint(e, r)["asked"] == sorted([L1, L2])
    assert _hint(e, r, unanswered=True) == _hint(e, r)   # (decided: the same to any server)
    e._keep_decision(r, NOT_LEAGUE)
    assert _hint(e, r) == {"how": "auto", "league_id": None, "asked": sorted([L1, L2])}
    assert _hint(e, r, unanswered=True) == _hint(e, r)


async def test_an_answer_takes_up_the_league_as_kept_then_a_sync_since_or_not(tmp_path, asked):
    a, b = setup("A League"), setup("B League")
    e = two(tmp_path)
    r = await _start(e)
    before = next(lg for lg in e._leagues() if lg.cloud_id == L2)
    keep(tmp_path, {L1: a, L2: b}, {L1: pack(L1, a), L2: pack(L2, b, generation=2)})   # (L2's pack moved on)
    await asked.all[0].press("B League, week 1")
    now = next(lg for lg in e._leagues() if lg.cloud_id == L2)
    assert now is not before and r.league is now and e.league is now and r.schedule is now.entry_of("wk_1")
    # A league gone from what's kept since: the round's left as it was.
    e = two(tmp_path / "gone")
    r = await _start(e)
    keep(tmp_path / "gone", {L1: a}, {L1: pack(L1, a)})
    await asked.all[1].press("B League, week 1")
    assert not r.is_league and cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED


async def test_an_answer_that_fails_leaves_the_round_as_it_was(tmp_path, asked):
    e = two(tmp_path)
    r = await _start(e)

    def boom(*a, **kw):
        raise RuntimeError("no")

    e._take_up_league = boom
    await asked.all[0].press("B League, week 1")
    assert not r.is_league and cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED


async def test_the_question_comes_down_when_the_booth_decides_or_another_round_starts(tmp_path, asked):
    e = two(tmp_path)
    r = await _start(e)
    e._keep_decision(r, LEAGUE, L1, "wk_1")   # (decided another way: a quit after the week's holes, say)
    assert asked.all[0].closed and e._league_ask is None
    e = two(tmp_path / "next")
    await _start(e)
    q = asked.all[1]
    e.round.ended = True
    await _start(e)
    assert q.closed and len(asked.all) == 3


# ---- a restart -------------------------------------------------------------------------------------

async def _restarted(tmp_path, e, uuid):
    e2 = booth(tmp_path)
    e2.store = e.store
    e2.store.records.mine.discard(uuid)
    e2.gspro.first_hole = e2.gspro.current_hole = 0
    e2.current_course = "Pebble Beach"
    await e2._join_round(Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1, hole_number=1,
                             others=[OtherPlayer("Sarah", "400 yards", "E")]))
    assert e2.round.uuid == uuid
    return e2


async def test_an_answer_is_kept_across_a_restart_and_an_unanswered_question_is_asked_again(tmp_path, asked):
    e = two(tmp_path)
    r = await _start(e)
    await asked.all[0].press("B League, week 1")
    e2 = await _restarted(tmp_path, e, r.uuid)
    r2 = e2.round
    assert r2.is_league and r2.league.cloud_id == L2 and r2.schedule["week"] == 1 and len(asked.all) == 1
    assert cloud_league.decision(e2.store.db, r.uuid)["how"] == "asked"
    # Practice, kept the same way.
    e = two(tmp_path / "practice")
    r = await _start(e)
    await asked.all[1].press("Practice")
    e2 = await _restarted(tmp_path / "practice", e, r.uuid)
    assert not e2.round.is_league and len(asked.all) == 2
    # Not answered, and a fresh pick decides it now (its pack came, or a league's gone): asked with that.
    s = setup()
    e = booth(tmp_path / "pack", {L1: s}, {})
    r = await _start(e)
    keep(tmp_path / "pack", {L1: s}, {L1: pack(L1, s)})
    e2 = await _restarted(tmp_path / "pack", e, r.uuid)
    assert len(asked.all) == 4 and asked.all[3].options == ["Yes, it's league", "No, practice"]
    assert not e2.round.is_league   # (practice till they say)
    await asked.all[3].press("Yes, it's league")
    assert e2.round.is_league and cloud_league.decision(e2.store.db, r.uuid)["how"] == "asked"
    a = setup("A League")
    e = two(tmp_path / "one-left")
    r = await _start(e)
    keep(tmp_path / "one-left", {L1: a}, {L1: pack(L1, a)})
    await _restarted(tmp_path / "one-left", e, r.uuid)
    assert len(asked.all) == 6 and "A League" in asked.all[5].detail
    # Not answered when the booth stopped: the question's back.
    e = two(tmp_path / "unanswered")
    r = await _start(e)
    e2 = await _restarted(tmp_path / "unanswered", e, r.uuid)
    assert len(asked.all) == 8 and asked.all[7].options[-1] == "Practice"
    await asked.all[7].press("A League, week 1")
    assert e2.round.is_league and cloud_league.decision(e2.store.db, r.uuid)["league_id"] == L1


# ---- an unpaired booth, a replay ---------------------------------------------------------------------

async def test_an_unpaired_booth_or_a_replay_never_asks(tmp_path, asked):
    from tests.test_round import _engine

    e = _engine(tmp_path)   # (unpaired: no _cloud_from)
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", {}, False)
    e._start_round(r)
    e._ask_league_round(r, [(e.league, {"week": 1}, False)])
    assert asked.all == [] and e._league_ask is None


def test_a_decision_kept_before_asking_existed_reads_as_auto_and_takes_the_new_columns():
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE cloud_league_decisions (uuid TEXT PRIMARY KEY, outcome TEXT NOT NULL, league_id TEXT,
                  week_id TEXT, teams TEXT NOT NULL DEFAULT '{}', at REAL NOT NULL)""")   # (A2a's)
    db.execute("INSERT INTO cloud_league_decisions VALUES ('u1', 'not_league', NULL, NULL, '{}', 0)")
    assert cloud_league.decision(db, "u1")["how"] == "auto" and cloud_league.hint(db, "u1", []) == {
        "how": "auto", "league_id": None}
    cloud_league.keep(db, "u2", NOT_LEAGUE, how="asked", asked=[L2, L1, L1])
    assert cloud_league.decision(db, "u2")["asked"] == sorted([L1, L2])
    assert cloud_league.decision(db, "u1")["how"] == "auto"


def test_the_choice_box_has_a_button_per_answer_the_last_the_way_out_stacked_past_two():
    from commentator.popup import NO_GREY, YES_GREEN, Choice

    q = Choice("League round?", "", ["A League, week 1", "B League, week 1", "Practice"], on_answer=lambda i: None)
    assert q._buttons() == [("A League, week 1", YES_GREEN, 0), ("B League, week 1", YES_GREEN, 1),
                            ("Practice", NO_GREY, 2)]
    assert q._placed(20)["side"] == "top"
    assert Choice("League round?", "", ["Yes", "No"], on_answer=lambda i: None)._placed(20)["side"] == "left"
