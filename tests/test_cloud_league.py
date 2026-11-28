"""A paired booth's leagues in the booth (commentator/cloud_league.py, engine/leagues.py): each round
picks its league across the account's by the server's rules, names matched exactly, the decided
week's handicaps and stroke index, the decision kept with the round and sent as its hint, and an
unpaired booth or a replay untouched (tests/test_golden_unpaired.py holds it to main's)."""
import datetime
import sys
import time

from commentator import cloud_league, cloud_leagues
from commentator.cloud_league import LEAGUE, NOT_LEAGUE, UNDECIDED, CloudLeague
from commentator.hud import Hud
from commentator.league import League
from commentator.models import RoundEndEvent, RoundStartEvent

L1, L2 = "abcdefghijklmnop", "qrstuvwxyzabcdef"
BOUND = ["https://api.test", "tn_1", "dv_1"]
NOW = time.time()


def day(offset: int = 0) -> str:
    return (datetime.date.fromtimestamp(NOW) + datetime.timedelta(days=offset)).isoformat()


def setup(name="Tuesday League", schedule=None, tz=None, players=None):
    return {
        "league_name": name, "timezone": tz, "format": "two-person teams",
        "flights": [{"id": "fl_a", "name": "A"}], "points_table": [10, 5], "handicap_updates": {"method": "off"},
        "handicap_allowances": {"best ball": [0.9]},
        "teams": [
            {"id": "tm_a", "name": "Aces", "flight": "fl_a", "aliases": ["The Aces"], "players": players or [
                {"id": "p_mike", "name": "Mike", "gspro_name": "MikeD", "handicap": 12.0, "notes": "Built this booth"},
                {"id": "p_sarah", "name": "Sarah", "handicap": 24.0}]},
            {"id": "tm_d", "name": "Duffers", "players": [
                {"id": "p_tony", "name": "Tony", "handicap": 6.0}, {"id": "p_priya", "name": "Priya", "handicap": 9.0}]},
        ],
        "schedule": schedule if schedule is not None else [
            {"id": "wk_1", "week": 1, "course": "Pebble Beach", "format": "Best Ball", "hole_count": 9, "start_hole": 1,
             "start_date": day(-3), "end_date": day(3)},
            {"id": "wk_2", "week": 2, "course": "Pebble Beach", "format": "Best Ball", "hole_count": 9, "start_hole": 1,
             "start_date": day(-3), "end_date": day(10)},
            {"id": "wk_3", "week": 3, "course": "Wynn", "format": "Alternate", "hole_count": 9, "start_hole": 1,
             "start_date": day(-3), "end_date": day(3)},
        ],
    }


def pack(league, s, played=None, handicaps=None, index=None, rounds=None, revision=1):
    weeks = [w["id"] for w in s["schedule"]]
    return {
        "v": 1, "league": league, "generation": 1, "revision": revision, "built_at": "2026-11-28T00:00:00Z",
        "timezone": s.get("timezone"), "season_start": None, "teams": ["tm_a", "tm_d"],
        "weeks": {"id": weeks, "week": [w["week"] for w in s["schedule"]],
                  "start": [w.get("start_date") for w in s["schedule"]], "end": [w.get("end_date") for w in s["schedule"]],
                  "closed": [0] * len(weeks), "played": played or [[0, 0] for _ in weeks],
                  "stroke_index": index or [[] for _ in weeks]},
        "handicaps": handicaps if handicaps is not None else {
            "wk_1": {"p_mike": 10.0, "p_sarah": 20.0, "p_tony": 4.0, "p_priya": 8.0},
            "wk_2": {"p_mike": 11.0, "p_sarah": 22.0}},
        "rounds": rounds or {"id": [], "week": [], "counted": [], "drive": []}, "trimmed": False,
    }


def keep(logs, leagues: dict, packs: dict):
    """What cloud_leagues keeps: league id -> setup (revision 1), and the packs of those that have one."""
    folder = cloud_leagues.folder_for(logs)
    folder.mkdir(parents=True, exist_ok=True)
    for league, p in packs.items():
        cloud_leagues._write(cloud_leagues.pack_path(folder, league), p)
    cloud_leagues._save(folder, BOUND, {league: {"name": s["league_name"], "status": "active", "revision": 1,
                                                 "setup": s, "checked": time.time()} for league, s in leagues.items()})


def booth(tmp_path, leagues=None, packs=None, default=L1):
    """A paired booth's engine (its league the empty one, as cloud.booth_config makes it), reading
    the leagues kept in its logs."""
    from tests.test_round import _engine_with

    e = _engine_with(tmp_path, League({}))
    if leagues is not None:
        keep(tmp_path, leagues, packs or {})
    e._cloud_from = (tmp_path, BOUND, default)
    e._empty_league = e.league
    return e


def one(tmp_path, **kw):
    s = setup()
    return booth(tmp_path, {L1: s}, {L1: pack(L1, s, **kw)})


# ---- the leagues ------------------------------------------------------------------------------

def test_the_leagues_kept_are_read_live_or_stale_default_first(tmp_path):
    a, b = setup("Zed League"), setup("Alpha League")
    keep(tmp_path, {L1: a, L2: b}, {L1: pack(L1, a)})
    got = cloud_league.load(tmp_path, BOUND, default=L1)
    assert [(lg.cloud_id, lg.live) for lg in got] == [(L1, True), (L2, False)]   # default first, then by name
    assert [lg.cloud_id for lg in cloud_league.load(tmp_path, BOUND, default=None)] == [L2, L1]
    assert cloud_league.load(tmp_path, ["https://api.test", "tn_2", "dv_1"]) == []   # another pairing's
    # A pack of another revision than the setup kept: no pair, so stale.
    keep(tmp_path, {L1: a}, {L1: pack(L1, a, revision=2)})
    assert [lg.live for lg in cloud_league.load(tmp_path, BOUND)] == [False]


def test_a_cloud_league_reads_as_a_league_file_with_its_ids_and_flights():
    lg = CloudLeague(L1, setup(), None, name="ignored")
    assert lg.name == "Tuesday League" and lg.players == ["Mike", "Sarah", "Tony", "Priya"]
    assert lg.team_ids == {"Aces": "tm_a", "Duffers": "tm_d"} and lg.person_ids["Mike"] == "p_mike"
    assert lg.flight("Aces") == ("fl_a", "A") and lg.flight("Duffers") is None
    assert lg.week_of(lg.schedule[1]) == "wk_2" and lg.entry_of("wk_3")["course"] == "Wynn"
    assert all("id" not in e for e in lg.schedule)
    text = lg.prompt_text()
    for key in ("flights", "points_table", "handicap_updates", "handicap_allowances", "timezone", "tm_a", "p_mike"):
        assert key not in text
    assert "Built this booth" in text and "flight: A" in text
    assert lg.data["handicap_allowances"] == {"best ball": [0.9]}   # (still what the strokes read)
    # A setup that doesn't name its league goes by the cloud's name for it.
    assert CloudLeague(L1, {**setup(), "league_name": ""}, None, name="Cloud Name").name == "Cloud Name"


def test_names_are_matched_exactly_and_an_ocr_read_only_when_asked():
    lg = CloudLeague(L1, setup(), None)
    assert lg.match_player("mikeD") == "Mike" and lg.match_player(" SARAH ") == "Sarah"
    assert lg.match_player("Mikee D") is None and lg.match_player("MikeD E Shot 1") is None
    assert lg.match_team("the aces") == "Aces" and lg.match_team("Acess") is None
    with lg.fuzzy():
        assert lg.match_player("Mikee D") == "Mike" and lg.match_team("Acess") == "Aces"
    assert lg.match_player("Mikee D") is None


def test_the_dates_are_the_servers_started_by_tomorrow_morning_and_due_by_the_leagues_day():
    at = datetime.datetime(2026, 11, 19, 1, 0, tzinfo=datetime.timezone.utc).timestamp()
    local = datetime.date.fromtimestamp(at)   # (the PC's date then)
    today, tomorrow, yesterday = (str(local + datetime.timedelta(days=n)) for n in (0, 1, -1))
    later = str(local + datetime.timedelta(days=3))

    def weeks(start, end, tz=None):
        lg = CloudLeague(L1, setup(schedule=[{"id": "wk_1", "week": 1, "course": "Wynn", "start_date": start,
                                              "end_date": end}], tz=tz), None)
        return lg.open_weeks(lambda e: True, at)

    assert weeks(tomorrow, None)[0]                 # tomorrow's week: started by the PC's date 14 h on
    assert not weeks(later, None)[0] and "hasn't started" in weeks(later, None)[1]
    assert weeks(None, today)[0]                    # due today: open all the PC's day
    assert "was due by" in weeks(None, yesterday)[1]
    # With a time zone, the league's own day (01:00 UTC is the 19th's afternoon in Kiritimati, the
    # 18th's in Pago Pago): a week due the 18th is closed in the one and open in the other.
    assert CloudLeague(L1, setup(tz="Pacific/Kiritimati"), None).day(at) == "2026-11-19"
    assert CloudLeague(L1, setup(tz="Pacific/Pago_Pago"), None).day(at) == "2026-11-18"
    assert "was due by" in weeks(None, "2026-11-18", tz="Pacific/Kiritimati")[1]
    assert weeks(None, "2026-11-18", tz="Pacific/Pago_Pago")[0]
    # A zone this PC doesn't know: its own date, never stricter.
    assert CloudLeague(L1, setup(tz="Nowhere/Atlantis"), None).day(at) == today


# ---- the pick ---------------------------------------------------------------------------------

def test_one_live_league_passing_decides_the_round_with_its_weeks_handicaps(tmp_path):
    e = one(tmp_path)
    entry, why = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert why is None and entry["week"] == 1
    p = e._pick
    assert p.outcome == LEAGUE and p.league.cloud_id == L1 and p.week_id == "wk_1"
    assert e.league is p.league and e.league.week_id == "wk_1"
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", entry, True)
    # The pack's week 1 handicaps (10 and 20), not the setup's (12 and 24), over nine holes at 90%.
    assert r.league.handicap("Mike") == 10.0 and r.league.handicap("Sarah") == 20.0
    from shotcast_scoring import round as scoring
    want = [scoring.strokes("best_ball", [h], list(range(1, 10)), [0.9]) for h in (10.0, 20.0)]
    assert [s.strokes for s in r.sides] == want


def test_handicaps_are_the_decided_weeks_and_none_means_no_net(tmp_path):
    e = one(tmp_path, played=[[1, 0], [0, 0], [0, 0]])   # the Aces played week 1: week 2's numbers
    entry, why = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert why is None and entry["week"] == 2 and e.league.week_id == "wk_2"
    assert e.league.handicap("Mike") == 11.0
    e2 = one(tmp_path / "b", handicaps={"wk_1": {"p_mike": 10.0}})   # Sarah has none for the week
    entry, _ = e2._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    r = e2._build_round(["MikeD", "Sarah"], "Pebble Beach", entry, True)
    assert e2.league.handicap("Sarah") is None
    assert [s.strokes for s in r.sides] == [r.sides[0].strokes, None]   # no own index stands in
    e2.league.own_indexes["Sarah"] = 15.0
    assert e2.league.handicap("Sarah") is None
    # A practice round's read on form has the booth's own index, as a league file's would.
    e2.league.week_id = None
    assert e2.league.handicap("Sarah") == 24.0   # (the setup's, before the index: a league file's order)


def test_the_first_open_week_the_team_hasnt_played_and_none_left_is_not_a_league_round(tmp_path):
    e = one(tmp_path, played=[[1, 0], [1, 0], [0, 0]])
    entry, why = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert entry == {} and "already played every open week" in why and e._pick.outcome == NOT_LEAGUE
    # The Duffers haven't: theirs is week 1.
    entry, why = e._pick_round(["Tony", "Priya"], "Pebble Beach")
    assert why is None and entry["week"] == 1


def test_this_bays_round_decided_for_a_week_counts_till_the_pack_lists_it(tmp_path):
    e = one(tmp_path)
    cloud_league.keep(e.store.db, "r-earlier", LEAGUE, L1, "wk_1", {"miked": "tm_a"}, {"Mike": "tm_a"})
    entry, why = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert why is None and entry["week"] == 2                   # week 1 is the Aces' already, by this bay
    # Once the pack lists it, its word stands (here: not counted, a held round): week 1 again.
    s = setup()
    keep(tmp_path, {L1: s}, {L1: pack(L1, s, rounds={"id": ["r-earlier"], "week": ["wk_1"], "counted": [0], "drive": [0]})})
    entry, why = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert why is None and entry["week"] == 1
    # A round decided not a league round, or for another league, isn't one.
    cloud_league.keep(e.store.db, "r-earlier", NOT_LEAGUE)
    assert not cloud_league.local_played(e.store.db, e.league, "wk_1", "Aces")


def test_more_than_one_league_passing_or_a_stale_one_or_a_misread_could_is_undecided(tmp_path):
    a, b = setup("A League"), setup("B League")
    e = booth(tmp_path, {L1: a, L2: b}, {L1: pack(L1, a), L2: pack(L2, b)})
    entry, why = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert entry == {} and e._pick.outcome == UNDECIDED and "undecided" in why
    assert e.league.cloud_id == L1   # (talked under the default, which knows them as well)
    e = booth(tmp_path / "stale", {L1: a, L2: b}, {L1: pack(L1, a)})   # L2's pack isn't here yet
    e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert e._pick.outcome == UNDECIDED and any("waiting for its pack" in f for f in e._pick.fits)
    # Only a stale league fits: still undecided, never "not a league round".
    e = booth(tmp_path / "only-stale", {L1: a}, {})
    e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert e._pick.outcome == UNDECIDED and e.league is e._empty_league   # (no live league to talk under)
    # A name read a letter off fits only by OCR's rules: undecided too.
    e = one(tmp_path / "fuzzy")
    entry, why = e._pick_round(["Mikee D", "Sarah"], "Pebble Beach")
    assert e._pick.outcome == UNDECIDED and "misread" in why


def test_no_league_knowing_the_names_is_not_a_league_round_talked_under_the_empty_league(tmp_path):
    e = one(tmp_path)
    entry, why = e._pick_round(["Walker", "Ranger"], "Pebble Beach")
    assert e._pick.outcome == NOT_LEAGUE and e.league is e._empty_league and "isn't a league player" in why
    # A member practising off the schedule: not a league round, talked under their league.
    entry, why = e._pick_round(["MikeD"], "Augusta National")
    assert e._pick.outcome == NOT_LEAGUE and e.league.cloud_id == L1 and "isn't on this year's schedule" in why
    assert e.league.week_id is None


def test_no_league_kept_is_todays_booth(tmp_path):
    e = booth(tmp_path)   # (paired, nothing kept yet)
    entry, why = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert why == "no league roster configured" and e._pick.outcome is None and e.league is e._empty_league


# ---- taking a league up ------------------------------------------------------------------------

def test_a_league_taken_up_rebuilds_the_prompts_and_what_the_engine_read_of_its_league(tmp_path):
    e = one(tmp_path)
    before = (e._system_league, e.league_text, dict(e._note_keys))
    e.league.own_indexes["Walker"] = 7.0
    e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    lg = e.league
    assert lg.cloud_id == L1 and (e._system_league, e.league_text) != before[:2]
    assert "Tuesday League" in e._system_league and e.league_text == lg.prompt_text()
    assert e._note_keys == {"Mike": {"booth", "built"}} and before[2] == {}
    assert lg.own_indexes == {"Walker": 7.0}   # (the booth's own indexes go with it)
    assert e.speech.spoken is not None and e.speech.spoken.__self__ is lg
    # Back to nobody's: the empty league's again.
    e._pick_round(["Walker"], "Pebble Beach")
    assert e.league is e._empty_league and e.league_text == before[1] and e._note_keys == {}


async def test_an_opener_prepared_under_another_league_is_set_aside(tmp_path):
    from commentator.engine import PendingOpening

    a, b = setup("A League"), setup("B League", players=[{"id": "p_zed", "name": "Zed"}, {"id": "p_yan", "name": "Yan"}])
    e = booth(tmp_path, {L1: a, L2: b}, {L1: pack(L1, a), L2: pack(L2, b)})
    e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", {}, False)
    p = PendingOpening("Pebble Beach", frozenset(r.teams), frozenset(), False, r, [], roster_key=frozenset())
    e._pick_round(["Zed", "Yan"], "Pebble Beach")
    assert e.league.cloud_id == L2
    assert "prepared under league" in e._pending_mismatch(p, False, "Pebble Beach", ["Zed", "Yan"])


# ---- the round: its stroke index, its decision kept and sent -------------------------------------

def test_the_stroke_index_is_the_first_candidate_that_ranks_the_rounds_holes(tmp_path):
    front = {str(h): r for h, r in zip(range(1, 10), (9, 1, 5, 3, 7, 2, 8, 4, 6))}
    bad = {str(h): 1 for h in range(1, 19)}   # (a stand-in: every hole 1)
    back = {str(h): r for h, r in zip(range(10, 19), range(1, 10))}   # (ranks no front-nine hole)
    e = one(tmp_path, index=[[bad, back, front], [], []])
    entry, _ = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", entry, True)
    assert [r.index[q] for q in range(1, 10)] == [9, 1, 5, 3, 7, 2, 8, 4, 6]
    # None ranks the holes: the course card's stands.
    e = one(tmp_path / "b", index=[[bad, back], [], []])
    entry, _ = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", entry, True)
    r.index.update({q: 10 - q for q in range(1, 10)})
    r._allocate_hole_strokes()
    assert [r.index[q] for q in range(1, 10)] == [10 - q for q in range(1, 10)]


async def _start(e, player_text="MikeD E Shot 1 400.3 YDS", course="Pebble Beach", others=("Sarah",)):
    from commentator.hud import OtherPlayer

    e.current_par = 4
    e.current_course = course
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text=player_text, shot_number=1, score_to_par="E",
                                                       to_pin="400.3 yards",
                                                       others=[OtherPlayer(o, "400 yards", "E") for o in others])))
    return e.round


def _hint(e, r):
    """The round's upload body's `round.league`, as the uploader reads the season file."""
    from commentator import cloud_rounds

    e.store.db.executescript(cloud_rounds.TABLES)
    e.store.db.commit()
    return cloud_rounds.body(e.store.db, r.uuid)[0]["round"]["league"]


async def test_a_decided_round_is_kept_with_its_record_and_sent_as_the_hint(tmp_path):
    e = one(tmp_path)
    r = await _start(e)
    assert r.is_league and r.schedule["week"] == 1
    kept = cloud_league.decision(e.store.db, r.uuid)
    assert kept["outcome"] == LEAGUE and kept["league_id"] == L1 and kept["week_id"] == "wk_1"
    slots = dict(e.store.db.execute("SELECT name, slot_id FROM round_slots WHERE round_uuid = ?", (r.uuid,)).fetchall())
    assert _hint(e, r) == {"how": "auto", "league_id": L1, "week_id": "wk_1",
                           "teams": {slots["MikeD"]: "tm_a", slots["Sarah"]: "tm_a"}}


async def test_not_a_league_round_is_sent_as_auto_null_and_undecided_with_no_hint(tmp_path):
    e = one(tmp_path)
    r = await _start(e, course="Augusta National")
    assert not r.is_league and _hint(e, r) == {"how": "auto", "league_id": None}
    a, b = setup("A League"), setup("B League")
    e = booth(tmp_path / "two", {L1: a, L2: b}, {L1: pack(L1, a), L2: pack(L2, b)})
    r = await _start(e)
    assert not r.is_league and cloud_league.decision(e.store.db, r.uuid)["outcome"] == UNDECIDED
    assert _hint(e, r) is None
    e = booth(tmp_path / "none")   # no league loaded: no decision, no hint
    r = await _start(e)
    assert cloud_league.decision(e.store.db, r.uuid) is None and _hint(e, r) is None


async def test_a_holes_only_round_quit_after_the_weeks_holes_becomes_the_decided_league_week(tmp_path):
    e = one(tmp_path)
    e._setup_holes, e._setup_holes_read = (1, 18), True
    names = ["MikeD", "Sarah"]
    entry, why = e._pick_round(names, "Pebble Beach")
    assert why and "set up for all 18" in why and e._pick.outcome == NOT_LEAGUE
    r = e._build_round(names, "Pebble Beach", {}, is_league=False)
    e._note_holes_only(r, names, "Pebble Beach", why)
    assert r.league_if_holes is e.league.entry_of("wk_1")
    e._start_round(r)
    assert cloud_league.decision(e.store.db, r.uuid)["outcome"] == NOT_LEAGUE
    r.start_hole, r.start_hole_assumed = 1, False
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("MikeD", {q: 4 for q in range(1, 10)})
    r.set_log_scores("Sarah", {q: 5 for q in range(1, 10)})
    r.seq = 9

    async def no_sign_off(rr, stats):
        pass

    e._sign_off = no_sign_off
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert r.is_league and r.schedule["week"] == 1
    assert e.league.week_id == "wk_1" and r.sides[0].strokes is not None
    assert cloud_league.decision(e.store.db, r.uuid)["outcome"] == LEAGUE
    assert _hint(e, r)["week_id"] == "wk_1"


async def test_a_restarted_booth_resumes_the_rounds_decision(tmp_path):
    e = one(tmp_path)
    r = await _start(e)
    uuid = r.uuid
    # The pack has since moved on (the Aces' week 1 played, say): a fresh pick would say week 2.
    s = setup()
    keep(tmp_path, {L1: s}, {L1: pack(L1, s, played=[[1, 0], [0, 0], [0, 0]])})
    e2 = booth(tmp_path)
    e2.store = e.store
    e2.store.records.mine.discard(uuid)   # (a stopped booth's round: the next one may continue it)
    e2.gspro.first_hole = e2.gspro.current_hole = 0
    e2.current_course = "Pebble Beach"
    from commentator.hud import OtherPlayer

    await e2._join_round(Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1, hole_number=1,
                             others=[OtherPlayer("Sarah", "400 yards", "E")]))
    r2 = e2.round
    assert r2.uuid == uuid and r2.is_league and r2.schedule["week"] == 1
    assert cloud_league.decision(e2.store.db, uuid)["week_id"] == "wk_1"


# ---- an unpaired booth, a replay -----------------------------------------------------------------

def test_an_unpaired_booth_picks_as_it_classifies_and_never_reads_a_cloud_league(tmp_path, monkeypatch):
    from tests.test_round import LEAGUE as FILE_LEAGUE, _engine

    monkeypatch.delitem(sys.modules, "commentator.cloud_league", raising=False)
    e = _engine(tmp_path)
    e._start_league_picks()   # (cloud.startup None)
    assert e._cloud_from is None and e._leagues() is None
    for names, course in ((["MikeD", "Sarah"], "Pebble Beach"), (["MikeD"], "Wynn"), (["MikeD"], "Augusta")):
        assert e._pick_round(names, course) == e._classify_round(names, course)
    assert e.league is FILE_LEAGUE and e._pick is None
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", e._classify_round(["MikeD", "Sarah"], "Pebble Beach")[0], True)
    e._start_round(r)
    assert "commentator.cloud_league" not in sys.modules


def test_a_paired_replay_reads_no_cloud_league(tmp_path, monkeypatch):
    from commentator import cloud
    from tests.test_round import _engine

    e = _engine(tmp_path)
    e.cfg.source.type = "replay"
    monkeypatch.setattr(cloud, "startup", cloud.Profile(home=tmp_path, bound=tuple(BOUND)))
    keep(tmp_path / "logs", {L1: setup()}, {L1: pack(L1, setup())})
    e._start_league_picks()
    assert e._cloud_from is None and e._leagues() is None


def test_a_paired_booth_starts_picking_from_what_is_kept(tmp_path, monkeypatch):
    from commentator import cloud
    from tests.test_round import _engine

    e = _engine(tmp_path)
    e.league = League({})
    e.cfg.source.type = "gspro"
    monkeypatch.setattr(cloud, "startup", cloud.Profile(home=tmp_path, bound=tuple(BOUND), rec={"league_id": L1}))
    keep(tmp_path / "logs", {L1: setup()}, {L1: pack(L1, setup())})
    e._start_league_picks()
    assert [lg.cloud_id for lg in e._leagues()] == [L1] and e._leagues()[0].default
    assert e._pick_round(["MikeD", "Sarah"], "Pebble Beach")[1] is None
