"""A paired booth's league talk from the league's pack (commentator/cloud_talk.py, engine/week.py):
the week board and standings per flight, the league's day and a week's final, closest to the pin, the
longest drive and the holes, each with this bay's rounds the pack doesn't have yet; silent without the
pack's talk section or where it was trimmed. An unpaired booth is untouched
(tests/test_golden_unpaired.py holds it to main's)."""
import time

import pytest

from commentator import cloud_league, cloud_rounds
from commentator.cloud_league import LEAGUE
from commentator.cloud_talk import Talk
from tests.test_cloud_league import L1, booth, day, keep

NOW = time.time()


@pytest.fixture(autouse=True)
def _no_question_window(monkeypatch):
    from commentator import popup

    class Choice:
        def __init__(self, *a, **kw):
            pass

        def show(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr(popup, "Choice", Choice)


def setup(flights=True, points=(10, 6, 3, 1)):
    def team(tid, name, flight, *players):
        return {"id": tid, "name": name, **({"flight": flight} if flights else {}),
                "players": [{"id": f"p_{p.lower()}", "name": p, "handicap": 10.0} for p in players]}

    teams = [team("tm_a", "Aces", "fl_a", "Mike", "Sarah"), team("tm_d", "Duffers", "fl_a", "Tony", "Priya"),
             team("tm_h", "Hackers", "fl_a", "Hal", "Ida"), team("tm_b", "Birdies", "fl_b", "Bea", "Bo")]
    teams[0]["players"][0]["gspro_name"] = "MikeD"
    return {
        "league_name": "Tuesday League", "timezone": None, "format": "two-person teams",
        "flights": [{"id": "fl_a", "name": "A"}, {"id": "fl_b", "name": "B"}] if flights else [],
        "points_table": list(points), "handicap_updates": {"method": "off"},
        "handicap_allowances": {"best ball": [1.0]}, "teams": teams,
        "schedule": [
            {"id": "wk_0", "week": 1, "course": "Wynn", "format": "Best Ball", "hole_count": 9, "start_hole": 1,
             "start_date": day(-20), "end_date": day(-14)},
            {"id": "wk_1", "week": 2, "course": "Pebble Beach", "format": "Best Ball", "hole_count": 9,
             "start_hole": 1, "start_date": day(-3), "end_date": day(3), "ctp_holes": [5, 7]},
        ],
    }


TEAMS = ["tm_a", "tm_d", "tm_h", "tm_b"]


def pack(s, net=None, flight=None, closed=(0, 0), played=None, talk=True, ctp=None, drive=None, holes=None,
         rounds=None, trimmed=False, flight_names=None, gross=None):
    out = {
        "v": 1, "league": L1, "generation": 1, "revision": 1, "built_at": "2026-11-28T00:00:00Z",
        "timezone": None, "season_start": day(-20), "teams": TEAMS,
        "weeks": {"id": ["wk_0", "wk_1"], "week": [1, 2], "start": [day(-20), day(-3)], "end": [day(-14), day(3)],
                  "closed": list(closed), "played": played or [[1, 1, 1, 1], [0, 0, 0, 0]],
                  "stroke_index": [[], []]},
        "handicaps": {"wk_1": {f"p_{p}": 10.0 for p in ("mike", "sarah", "tony", "priya", "hal", "ida", "bea", "bo")}},
        "rounds": rounds or {"id": [], "week": [], "counted": [], "drive": []}, "trimmed": trimmed,
    }
    if gross is not None:
        out["weeks"]["gross"] = gross
    if talk:
        out["weeks"]["net"] = net if net is not None else [[-3, -1, -1, 2], [None, -4, -2, -6]]
        out["weeks"]["flight"] = flight if flight is not None else [["fl_a", "fl_a", "fl_a", "fl_b"],
                                                                      ["fl_a", "fl_a", "fl_a", "fl_b"]]
        out |= {"flights": {"fl_a": "A", "fl_b": "B"} if flight_names is None else flight_names,
                "ctp": ctp if ctp is not None else {"wk_1": [[5, "Tony", 4.0], [7, "Birdies", 9.0]]},
                "longest_drive": drive, "holes": holes if holes is not None else {}}
    return out


def paired(tmp_path, **kw):
    s = setup(**{k: kw.pop(k) for k in ("flights", "points") if k in kw})
    e = booth(tmp_path, {L1: s}, {L1: pack(s, **kw)})
    e.store.db.executescript(cloud_rounds.TABLES)
    return e


def league_round(e, names=("MikeD", "Sarah")):
    entry, why = e._pick_round(list(names), "Pebble Beach")
    assert why is None and entry["week"] == 2
    r = e._build_round(list(names), "Pebble Beach", entry, True)
    e._start_round(r)
    e.round = r
    return r


def local_round(e, uuid, *, week="wk_1", days_ago=0, sent=None, error=None, shots=(), scores=None, net=None,
                team="Aces", course="Pebble Beach", listed=False, played_in=""):
    """One of this bay's league rounds, decided for the league's week, with its shots, card and week net
    (kept with its team ID and the flight it played in: `played_in`, else its flight; None: a row kept
    before they were)."""
    db = e.store.db
    db.execute("INSERT INTO round_records (uuid, kind, started_at, state, assigned) VALUES (?, 'round', ?,"
               " 'finished', 'live')", (uuid, NOW - days_ago * 86400))
    if sent is not None:
        db.execute("INSERT INTO cloud_uploads (uuid, revision, error) VALUES (?, ?, ?)", (uuid, sent, error))
    tid = {"Aces": "tm_a", "Duffers": "tm_d", "Hackers": "tm_h", "Birdies": "tm_b"}[team]
    cloud_league.keep(db, uuid, LEAGUE, L1, week, {"x": tid}, {})
    for player, hole, finish, club, total in shots:
        db.execute("INSERT INTO shots (session_id, ts, player, course, hole, shot_number, is_putt, club,"
                   " total_yards, finish_yards, lie_after, record_uuid) VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?)",
                   (e.store.session_id, NOW, player, course, f"Hole {hole}, par 3", club, total, finish,
                    "green" if finish is not None else "fairway", uuid))
    if scores is not None or net is not None:
        import json

        rid = db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, team, holes, scores,"
                         " round_uuid) VALUES (?, ?, ?, ?, ?, ?, 9, ?, ?)",
                         (e.store.session_id, NOW, day(-days_ago), course, team, team,
                          json.dumps(scores or {}), uuid)).lastrowid
        if net is not None:
            flight = "fl_b" if team == "Birdies" else "fl_a" if played_in == "" else played_in
            db.execute("INSERT INTO week_results (ended_at, week, end_date, team, net, round_id, team_id, flight)"
                       " VALUES (?, 2, ?, ?, ?, ?, ?, ?)",
                       (NOW, day(3), team, net, rid, None if played_in is None else tid, flight))
    db.commit()


def talk(e):
    return Talk(e._leagues()[0], e.store)


# ---- the board ----------------------------------------------------------------------------------

def test_the_board_places_and_stands_each_team_within_its_flight_from_the_pack(tmp_path):
    e = paired(tmp_path)
    b = talk(e).board()
    assert b.flights == {"fl_a": "A", "fl_b": "B"} and b.points_table == [10, 6, 3, 1]
    # Week 1 (due two weeks ago: final): the A flight's three, ties sharing; the B flight's one alone.
    assert b.week_places(1) == {"Aces": (1, False, 10.0), "Duffers": (2, True, 4.5), "Hackers": (2, True, 4.5),
                                "Birdies": (1, False, 10.0)}
    tables, weeks = b.season(b.today)
    assert weeks == 1 and [(f, [t for t, _, _ in table]) for f, table in tables] == \
        [("fl_a", ["Aces", "Duffers", "Hackers"]), ("fl_b", ["Birdies"])]
    # Week 2 is open (due in three days, not everyone in): not final, not in the standings.
    assert not b.final(2, b.today) and b.final(1, b.today)


def test_a_week_is_final_when_the_server_closed_it_or_its_due_date_passed_by_the_leagues_day(tmp_path):
    e = paired(tmp_path, closed=(0, 1))
    b = talk(e).board()
    assert b.final(2, b.today)   # closed by the server, due date or not
    assert b.season(b.today)[1] == 2
    e = paired(tmp_path / "open")
    lg = e._leagues()[0]
    t = Talk(lg, e.store, now=NOW + 5 * 86400)   # (the league's day past week 2's due date)
    assert t.board().final(2, t.today)


def test_this_bays_finished_rounds_place_tonights_net_but_are_never_posted_final_or_standings(tmp_path):
    # The Hackers' week 2 round here, unsent: not on the board, not final, not in the standings.
    e = paired(tmp_path, net=[[-3, -1, -1, 2], [None, -4, None, -6]])
    r = league_round(e)
    local_round(e, "r-hackers", net=-5, team="Hackers")
    b = talk(e).board()
    hackers = next(x for x in b.entries(2) if x.team == "Hackers")
    assert hackers.net is None and not hackers.sim and hackers.flight == "fl_a"   # (yet to post: its flight now)
    assert not any(x.sim for w in b.weeks for x in b.entries(w))
    assert "Week 2 so far in the A flight: 1 of the other 2 teams have posted. Duffers have the best at net 4 " \
           "under par." in e._league_facts(r)
    # Where tonight's net would place for the week: against the Duffers' posted -4 and the Hackers' -5 here.
    r.team_net = lambda team: (-3, r.holes) if team == "Aces" else None
    assert "By the booth's count Aces finish week 2 at net 3 under par. Against the 2 other teams in the A " \
           "flight with a week 2 score so far, that would be 3rd for the week (the league's results page posts " \
           "the official result)." in e._week_board_facts(r, True)
    assert talk(e).sim_nets("wk_1", but=r.uuid) == {"tm_h": (-5, False, "fl_a")}
    # A refused round never stands in; listed by the pack, its word stands (no figure of this bay's).
    e.store.db.execute("INSERT INTO cloud_uploads (uuid, revision, error) VALUES ('r-hackers', 0, 'refused')")
    assert talk(e).sim_nets("wk_1") == {}
    e.store.db.execute("DELETE FROM cloud_uploads")
    s = setup()
    keep(tmp_path, {L1: s}, {L1: pack(s, net=[[-3, -1, -1, 2], [None, -4, None, -6]],
                                      rounds={"id": ["r-hackers"], "week": ["wk_1"], "counted": [1], "drive": [0]})})
    assert talk(e).sim_nets("wk_1") == {}
    # Sent before today, never.
    e = paired(tmp_path / "old")
    local_round(e, "r-old", days_ago=2, sent=1, net=-5)
    assert talk(e).sim_nets("wk_1") == {}


def test_a_null_flight_is_no_flight_that_week_and_a_week_with_none_is_one_table(tmp_path):
    # Week 1 played before the flights were set up (every posted team in none); flights now.
    e = paired(tmp_path, flight=[[None, None, None, None], ["fl_a", "fl_a", "fl_a", "fl_b"]])
    b = talk(e).board()
    assert {x.flight for x in b.entries(1)} == {None} and next(x for x in b.entries(2) if x.team == "Aces").flight == "fl_a"
    tables, weeks = b.season(b.today)
    assert weeks == 1 and len(tables) == 1 and tables[0][0] is None
    r = league_round(e)
    assert "Season standings after 1 final week: 1st Aces with 10 points, tied 2nd Duffers with 4.5 points, tied " \
           "2nd Hackers with 4.5 points, of 4 teams." in e._league_facts(r)
    # A posted team in no flight among flighted teams: said naturally.
    e = paired(tmp_path / "b", flight=[["fl_a", "fl_a", "fl_a", "fl_b"], ["fl_a", None, "fl_a", "fl_b"]])
    r = league_round(e)
    r.team_net = lambda team: (-1, r.holes - 3) if team == "Aces" else None
    assert e._posted_on(r, "Duffers") == " among the teams in no flight"
    assert e._posted_on(r, "Aces") == " in the A flight"
    # A team yet to post is in the flight the server says too, none included; without the cell, its flight now.
    e = paired(tmp_path / "c", flight=[["fl_a"] * 3 + ["fl_b"], [None, "fl_a", "fl_a"]])
    b = talk(e).board()
    assert [(x.team, x.net, x.flight) for x in b.entries(2) if x.team in ("Aces", "Birdies")] == \
        [("Aces", None, None), ("Birdies", -6, "fl_b")]


def test_the_leagues_day_without_a_time_zone_is_utcs_as_the_results_page(tmp_path):
    import datetime

    e = paired(tmp_path)
    lg = e._leagues()[0]
    for now in (NOW, NOW + 6 * 3600, NOW + 13 * 3600, NOW + 20 * 3600):
        assert Talk(lg, e.store, now=now).today == \
            datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date().isoformat()


def test_the_opener_speaks_the_week_and_standings_within_the_teams_flight(tmp_path):
    e = paired(tmp_path)
    r = league_round(e)
    facts = e._league_facts(r)
    assert "Season standings in the A flight after 1 final week: 1st Aces with 10 points, tied 2nd Duffers " \
           "with 4.5 points, tied 2nd Hackers with 4.5 points, of 3 teams." in facts
    assert not any("Birdies" in f and "standings" in f for f in facts)   # (the B flight's table isn't theirs)
    assert "Week 2 so far in the A flight: 2 of the other 2 teams have posted. Duffers have the best at net 4 under " \
           "par, then Hackers at net 2 under par." in facts
    assert not any("Squabbit" in f for f in facts)
    assert "Closest to the pin on hole 5 this week so far: Tony, 12 feet from the hole." in facts
    assert "Closest to the pin on hole 7 this week so far: Birdies, 27 feet from the hole." in facts
    # Stakes late on: the best posted in the team's flight, not the field's (the Birdies' -6 is the B flight's).
    assert e._week_others(r, "Aces")[0].team == "Duffers"
    assert e._posted_on(r, "Aces") == " in the A flight"


def test_a_league_without_flights_speaks_the_whole_field(tmp_path):
    e = paired(tmp_path, flights=False, flight=[[None] * 4, [None] * 4], flight_names={})
    r = league_round(e)
    facts = e._league_facts(r)
    assert "Season standings after 1 final week: 1st Aces with 10 points, tied 2nd Duffers with 4.5 points, " \
           "tied 2nd Hackers with 4.5 points, of 4 teams." in facts
    assert "Week 2 so far: 3 of the other 3 teams have posted. Birdies have the best at net 6 under par, " \
           "then Duffers at net 4 under par." in facts
    assert e._posted_on(r, "Aces") == ""


def test_the_closer_places_the_teams_net_in_its_flight_and_measures_tonights_ctp(tmp_path):
    e = paired(tmp_path)
    r = league_round(e)
    r.team_net = lambda team: (-3, r.holes) if team == "Aces" else None
    facts = e._league_facts(r, closing=True)
    assert "By the booth's count Aces finish week 2 at net 3 under par. Against the 2 other teams in the A flight with " \
           "a week 2 score so far, that would be 2nd for the week (the league's results page posts the official result)." in facts
    assert e._closer_week_ctp(r) == {5: ("Tony", "12 feet", 4.0), 7: ("Birdies", "27 feet", 9.0)}


def test_a_flight_scored_gross_is_played_and_talked_of_in_gross(tmp_path):
    # The pack's word: the A flight is gross this week (its teams' boards are their gross to par).
    e = paired(tmp_path, gross=[[0, 0, 0, 0], [1, 1, 1, 0]])
    r = league_round(e)
    assert [s.strokes for s in r.sides] == [0, 0] and r.all_gross
    opener = r.opening_facts({}, None, None)
    assert not any("handicap league" in f or "receiving" in f for f in opener)
    assert any("flight scored gross" in f for f in opener)
    assert any(f.startswith("This round's format: best ball.") and "better of the two gross scores" in f
               for f in opener)
    assert "Week 2 so far in the A flight: 2 of the other 2 teams have posted. Duffers have the best at gross 4 " \
           "under par, then Hackers at gross 2 under par." in e._league_facts(r)
    r.team_net = lambda team: (-1, r.holes - 3) if team == "Aces" else None
    assert "The best week 2 score posted in the A flight: Duffers at gross 4 under par." in e._net_stakes(r, "Mike", 3)
    # Without the pack's word (an older server), the setup's flight says it.
    s = setup()
    s["flights"][0]["scoring"] = "gross"
    lg = cloud_league.CloudLeague(L1, s, pack(s))
    assert lg.gross("Aces", "wk_1") and not lg.gross("Birdies", "wk_1")
    # With it, the pack's (the week as the server scores it: a closed week keeps its flights' scoring).
    assert not cloud_league.CloudLeague(L1, s, pack(s, gross=[[0] * 4, [0] * 4])).gross("Aces", "wk_1")
    # Only a 0 or 1 is its word: a blank cell is the setup's, and a column with anything else isn't read.
    assert cloud_league.CloudLeague(L1, s, pack(s, gross=[[None] * 4, [None] * 4])).gross("Aces", "wk_1")
    for bad in ([[0] * 4, [0, 0, 0, "1"]], [[0] * 4, [False] * 4], [[0] * 4, [2] * 4], [None, None], "0"):
        assert cloud_league.CloudLeague(L1, s, pack(s, gross=bad)).gross("Aces", "wk_1"), bad
        assert not cloud_league.CloudLeague(L1, setup(), pack(setup(), gross=bad)).gross("Aces", "wk_1"), bad


def test_a_round_of_a_gross_and_a_net_flight_says_each_is_judged_its_own_way(tmp_path):
    from commentator.hud import Scorecard
    from commentator.prompts import closer_prompt

    e = paired(tmp_path, gross=[[0, 0, 0, 0], [0, 0, 0, 1]])
    # (two teams' players on the tee: the pick refuses it, but a round can still hold them)
    entry, _ = e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    r = e._build_round(["MikeD", "Bea"], "Pebble Beach", entry, True)
    e._start_round(r)
    assert [s.strokes for s in r.sides] != [0, 0] and not r.all_gross
    opener = " ".join(r.opening_facts({}, None, None))
    assert "a round is judged on the net score" not in opener
    assert "Birdies plays in a flight scored gross" in opener and "Aces is judged on the net score" in opener
    about = r.format_facts()[0]
    assert "net scores" not in about.replace("Aces counts net scores", "")
    assert "Birdies counts gross scores (no handicap strokes); Aces counts net scores." in about
    r.apply_scorecard(Scorecard(holes=[1, 2], par={1: 4, 2: 4}, scores={"MikeD": {1: 4, 2: 4}, "Bea": {1: 4, 2: 4}}))
    assert r.standing_fact(2).startswith("On the card (net or gross, as each team's flight is scored) after 2")
    # The booth judges each team its own way, the closer too.
    assert "flight scored gross: judge its score on the gross" in e._system_of(r).replace("\n", " ")
    assert "is scored gross (its flight is) is judged on its gross" in closer_prompt(facts=[], recent_lines=[])[0]


def test_a_round_scored_gross_is_kept_with_no_net(tmp_path):
    from commentator.hud import Scorecard

    e = paired(tmp_path, gross=[[0, 0, 0, 0], [1, 1, 1, 0]])
    r = league_round(e)
    holes = list(range(1, r.holes + 1))
    r.apply_scorecard(Scorecard(holes=holes, par={h: 4 for h in holes},
                                scores={"MikeD": {h: 5 for h in holes}, "Sarah": {h: 4 for h in holes}}))
    r.seq = r.holes
    e._record_round_stats(r, "test")
    rows = e.store.db.execute("SELECT gross, net_to_par, nine_net_to_par FROM rounds ORDER BY id").fetchall()
    assert [tuple(x) for x in rows] == [(45, None, None), (36, None, None)]
    assert [tuple(x) for x in e.store.db.execute("SELECT team, gross FROM week_results")] == [("Aces", 1)]
    # Not one of the season's net rounds, so no net average or best comes of it.
    e.store.session_id += 1
    season = e.store.season_rounds(r.sides[0].key)
    assert (season["rounds"], season["net_rounds"], season["avg_net_to_par"]) == (1, 0, None)


def test_posted_scores_are_said_as_the_pack_they_came_from_scores_them(tmp_path):
    e = paired(tmp_path)
    r = league_round(e)
    r.team_net = lambda team: (-1, r.holes - 3) if team == "Aces" else None
    # A pack mid-round: the A flight is scored gross now. Its posted scores are gross; Aces' round, begun
    # net, isn't measured against them.
    s = setup()
    keep(tmp_path, {L1: s}, {L1: pack(s, gross=[[0] * 4, [1, 1, 1, 0]]) | {"generation": 2}})
    facts = e._net_stakes(r, "Mike", 3)
    assert "Aces are net 1 under par through 6 holes." in facts
    assert "The best week 2 score posted in the A flight: Duffers at gross 4 under par." in facts
    assert not any("behind Duffers" in f or "ahead of Duffers" in f for f in facts)
    assert "Duffers have the best at gross 4 under par" in " ".join(e._league_facts(r))
    e.round, r.seq, r.par[4] = r, 4, 4
    assert "is Duffers at gross 4 under par." in " ".join(e._hole_field_facts("Mike"))
    r.team_net = lambda team: (-1, r.holes) if team == "Aces" else None
    closer = " ".join(e._cloud_week_facts(r, closing=True))
    assert "finish week 2 at net 1 under par (the league's results page" in closer and "for the week" not in closer
    # The first to finish too: no score to beat of another scoring.
    keep(tmp_path, {L1: s}, {L1: pack(s, net=[[-3, -1, -1, 2], [None] * 4], gross=[[0] * 4, [1, 1, 1, 0]])
                             | {"generation": 3}})
    closer = " ".join(e._cloud_week_facts(r, closing=True))
    assert "finish week 2 at net 1 under par (the league's results page" in closer and "score to beat" not in closer


def test_this_bays_week_results_kept_the_other_way_are_not_compared(tmp_path):
    e = paired(tmp_path, net=[[-3, -1, -1, 2], [None, None, None, -6]])
    r = league_round(e)
    local_round(e, "r-hackers", net=-5, team="Hackers")                 # (kept net)
    assert talk(e).sim_nets("wk_1", but=r.uuid) == {"tm_h": (-5, False, "fl_a")}
    # The A flight scored gross since: Aces' gross round isn't placed against the Hackers' net one, nor
    # said to be the score to beat (there is one, just not of its kind).
    s = setup()
    keep(tmp_path, {L1: s}, {L1: pack(s, net=[[-3, -1, -1, 2], [None, None, None, -6]],
                                      gross=[[0] * 4, [1, 1, 1, 0]]) | {"generation": 2}})
    r = league_round(e)
    r.team_net = lambda team: (-3, r.holes) if team == "Aces" else None
    closer = " ".join(e._cloud_week_facts(r, closing=True))
    assert "finish week 2 at gross 3 under par (the league's results page" in closer
    assert "score to beat" not in closer and "for the week" not in closer
    # Kept gross: it counts.
    e.store.db.execute("UPDATE week_results SET gross = 1")
    assert "Against the 1 other team in the A flight with a week 2 score so far, that would be 2nd" \
        in " ".join(e._cloud_week_facts(r, closing=True))


def test_this_bays_week_results_are_placed_by_team_id_and_the_flight_they_played_in(tmp_path):
    e = paired(tmp_path, net=[[-3, -1, -1, 2], [None, None, None, -6]])
    local_round(e, "r-hackers", net=-5, team="Hackers")                 # (played in A)
    r = league_round(e)
    r.team_net = lambda team: (-3, r.holes) if team == "Aces" else None
    # Since: the Hackers renamed and moved to B. Their week was played in A: Aces are placed against it.
    s = setup()
    s["teams"][2] |= {"name": "Hack Attack", "flight": "fl_b"}
    keep(tmp_path, {L1: s}, {L1: pack(s, net=[[-3, -1, -1, 2], [None, None, None, -6]],
                                      flight=[["fl_a"] * 3 + ["fl_b"], ["fl_a", "fl_a", "fl_b", "fl_b"]])
                             | {"generation": 2}})
    closer = " ".join(e._cloud_week_facts(r, closing=True))
    assert "Against the 1 other team in the A flight with a week 2 score so far, that would be 2nd" in closer
    # A row kept before its team was: no place, and no score to beat either.
    e.store.db.execute("UPDATE week_results SET team_id = NULL, flight = NULL")
    closer = " ".join(e._cloud_week_facts(r, closing=True))
    assert "finish week 2 at net 3 under par (the league's results page" in closer
    assert "score to beat" not in closer and "for the week" not in closer
    # Kept by this booth: its team's ID and the flight it played in.
    e.store.db.execute("DELETE FROM week_results")
    e._record_week_results(r, {"Aces": 1})
    assert [tuple(x) for x in e.store.db.execute("SELECT team, team_id, flight FROM week_results")] == \
        [("Aces", "tm_a", "fl_a")]


def test_a_fact_reads_one_pack_though_another_lands_while_its_made(tmp_path):
    from commentator.cloud_league import CloudLeague

    e = paired(tmp_path)
    r = league_round(e)
    r.team_net = lambda team: (-1, r.holes - 3) if team == "Aces" else None
    e.round, r.seq, r.par[4] = r, 4, 4
    s = setup()
    lg = e._leagues()[0]
    newer = Talk(CloudLeague(L1, s, pack(s, net=[[-3, -1, -1, 2], [None, 2, 2, -6]], gross=[[0] * 4, [1, 1, 1, 0]])),
                 e.store)
    for fact in (lambda: e._cloud_week_facts(r, closing=False), lambda: e._net_stakes(r, "Mike", 3),
                 lambda: e._hole_field_facts("Mike")):
        reads = iter([Talk(lg, e.store)])
        e._league_talk = lambda r=None: next(reads, newer)   # (the newer pack lands after a first read)
        said = " ".join(fact())
        assert "net 4 under par" in said or "gross 2 over par" in said, said   # (either pack's, all of it)
        assert "gross 4 under par" not in said and "net 2 over par" not in said, said


def test_a_week_renumbered_mid_round_is_read_by_its_id(tmp_path):
    e = paired(tmp_path)
    r = league_round(e)
    r.team_net = lambda team: (-3, r.holes) if team == "Aces" else None
    # Week 2 (wk_1) is week 3 now, and wk_0 week 2; the A flight is scored gross in wk_1.
    s = setup()
    s["schedule"][0]["week"], s["schedule"][1]["week"] = 2, 3
    keep(tmp_path, {L1: s}, {L1: pack(s, gross=[[0] * 4, [1, 1, 1, 0]]) | {"generation": 2}})
    e._leagues()[0].pack["weeks"]["week"] = [2, 3]
    assert "Week 3 so far in the A flight: 2 of the other 2 teams have posted. Duffers have the best at gross 4 " \
           "under par, then Hackers at gross 2 under par." in e._cloud_week_facts(r, closing=False)
    # The week gone from the pack: no comparison.
    e._leagues()[0].pack["weeks"]["id"] = ["wk_0", "wk_9"]
    assert e._cloud_week_facts(r, closing=False) == []
    assert not any("that would be" in f or "score to beat" in f for f in e._cloud_week_facts(r, closing=True))


def test_a_team_renamed_mid_round_is_placed_in_its_flight_by_its_id(tmp_path):
    e = paired(tmp_path)
    r = league_round(e)
    r.team_net = lambda team: (-3, r.holes) if team == "Aces" else None
    s = setup()
    s["teams"][0]["name"] = "Ace High"
    keep(tmp_path, {L1: s}, {L1: pack(s) | {"generation": 2}})
    closer = " ".join(e._cloud_week_facts(r, closing=True))
    assert "Against the 2 other teams in the A flight with a week 2 score so far, that would be 2nd" in closer
    # One the pack hasn't any more: no place.
    s["teams"][0]["id"] = "tm_x"
    keep(tmp_path, {L1: s}, {L1: pack(s) | {"generation": 3}})
    closer = " ".join(e._cloud_week_facts(r, closing=True))
    assert "finish week 2 at net 3 under par (the league's results page" in closer and "for the week" not in closer


def test_the_stakes_late_on_name_the_best_posted_in_the_teams_flight(tmp_path):
    e = paired(tmp_path)
    r = league_round(e)
    r.team_net = lambda team: (-1, r.holes - 3) if team == "Aces" else None
    facts = e._net_stakes(r, "Mike", 3)
    assert "The best week 2 score posted in the A flight: Duffers at net 4 under par." in facts
    assert not any("Squabbit" in f for f in facts)


# ---- closest to the pin, the drive, the holes ------------------------------------------------------

def test_closest_to_the_pin_is_the_packs_with_this_bays_rounds_of_the_week_it_doesnt_have(tmp_path):
    e = paired(tmp_path)
    r = league_round(e)
    local_round(e, "r-unsent", shots=[("Sarah", 5, 3.0, "7I", None)])                 # closer than Tony's
    local_round(e, "r-today", sent=1, shots=[("Bea", 7, 5.0, "8I", None)], team="Birdies")
    local_round(e, "r-old", sent=1, days_ago=2, shots=[("Hal", 5, 1.0, "9I", None)], team="Hackers")
    local_round(e, "r-other-week", week="wk_0", shots=[("Ida", 5, 0.5, "9I", None)], team="Hackers")
    assert e._week_ctp(r) == {5: ("Sarah", 3.0), 7: ("Bea", 5.0)}
    # Listed by the pack: its figure only (here it doesn't count the round's shot).
    s = setup()
    keep(tmp_path, {L1: s}, {L1: pack(s, rounds={"id": ["r-unsent"], "week": [None], "counted": [0], "drive": [0]})})
    assert e._week_ctp(r)[5] == ("Tony", 4.0)
    # Tonight's own shots count for the week, but the closer measures them against the week's before it.
    e.store.db.execute("INSERT INTO shots (session_id, ts, player, course, hole, shot_number, is_putt, finish_yards,"
                       " lie_after, record_uuid) VALUES (?, ?, 'Mike', 'Pebble Beach', 'Hole 7, par 3', 1, 0, 1.0,"
                       " 'green', ?)", (e.store.session_id, NOW, r.uuid))
    assert e._week_ctp(r)[7] == ("Mike", 1.0)
    assert e._closer_week_ctp(r)[7][0] == "Bea"


def test_the_leagues_longest_drive_is_the_packs_or_this_bays_longer_one(tmp_path):
    e = paired(tmp_path, drive=["Tony", 300.0, day(-15)])
    league_round(e)
    assert e._league_longest_drive() == ("Tony", 300.0)
    local_round(e, "r-1", shots=[("Mike", 1, None, "DR", 310.0)])
    assert e._league_longest_drive() == ("Mike", 310.0)
    # Counted by the pack with its stats in its drive: the pack's figure (no 310 there: Tony's stands).
    s = setup()
    keep(tmp_path, {L1: s}, {L1: pack(s, drive=["Tony", 300.0, day(-15)],
                                      rounds={"id": ["r-1"], "week": ["wk_1"], "counted": [1], "drive": [1]})})
    assert e._league_longest_drive() == ("Tony", 300.0)
    # Counted but its stats not in yet (sent today): added from the season file.
    keep(tmp_path, {L1: s}, {L1: pack(s, drive=["Tony", 300.0, day(-15)],
                                      rounds={"id": ["r-1"], "week": ["wk_1"], "counted": [1], "drive": [0]})})
    assert e._league_longest_drive() == ("Mike", 310.0)


def test_hole_scoring_is_the_packs_with_this_bays_rounds_it_doesnt_have(tmp_path):
    e = paired(tmp_path, holes={"PEBBLE BEACH": {"5": {"3": 2, "4": 1}}})
    league_round(e)
    local_round(e, "r-1", scores={"5": 2, "6": 4})
    assert sorted(e._league_hole_scoring("Pebble Beach", 5)) == [2, 3, 3, 4]
    assert e._league_hole_scoring("Pebble Beach", 6) == [4]
    assert e._league_hole_scoring("Wynn", 5) == []


# ---- silent without the talk ----------------------------------------------------------------------

def test_without_the_talk_section_every_league_fact_is_silent(tmp_path):
    e = paired(tmp_path, talk=False)
    r = league_round(e)
    local_round(e, "r-1", shots=[("Mike", 1, None, "DR", 310.0), ("Mike", 5, 1.0, "7I", None)],
                scores={"5": 2}, net=-9)
    assert not e._leagues()[0].talk and e._league_talk(r) is None
    assert e._board_standings(r) == [] and e._week_board_facts(r, False) == [] and e._week_ctp_facts(r) == []
    assert e._week_ctp(r) == {} and e._closer_week_ctp(r) is None
    assert e._league_longest_drive() is None and e._league_hole_scoring("Pebble Beach", 5) == []
    assert e._week_others(r, "Aces") == []
    # The closer says only that the week's place isn't known yet.
    assert e._week_board_facts(r, True) == ["Where this round places for the week isn't known yet: every team "
                                            "plays the same week on its own schedule."]


def test_a_trimmed_part_is_unknown_not_empty(tmp_path):
    e = paired(tmp_path, ctp={}, holes={}, trimmed=True)
    r = league_round(e)
    local_round(e, "r-1", shots=[("Mike", 5, 1.0, "7I", None)], scores={"5": 2, "6": 3})
    assert e._week_ctp_facts(r) == [] and e._closer_week_ctp(r) is None   # never "nobody has one yet"
    assert e._league_hole_scoring("Pebble Beach", 5) == []
    assert e._board_standings(r)   # (the board isn't trimmed)
    # The longest drive is never trimmed: null is none yet, so this bay's own stands.
    local_round(e, "r-2", shots=[("Mike", 1, None, "DR", 280.0)])
    assert e._league_longest_drive() == ("Mike", 280.0)
    # Not trimmed, an empty week's closest to the pin is known: nobody yet.
    e = paired(tmp_path / "b", ctp={})
    r = league_round(e)
    assert "Nobody has a tee shot on the green on hole 5 this week yet." in e._week_ctp_facts(r)


def test_no_pack_is_silent(tmp_path):
    s = setup()
    e = booth(tmp_path, {L1: s}, {})
    assert e._leagues()[0].live is False
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", e._leagues()[0].schedule[1], True)
    assert e._league_talk(r) is None and e._board_standings(r) == [] and e._league_longest_drive() is None


# ---- names --------------------------------------------------------------------------------------

def test_the_packs_names_stand_and_this_bays_rows_name_its_players_at_a_venue_too(tmp_path):
    # At a venue the pack names a linked roster person, else the team (an unnamed slot's mark).
    e = paired(tmp_path, ctp={"wk_1": [[5, "Duffers", 4.0]]}, drive=["Bea", 305.0, day(-15)])
    local_round(e, "r-1", shots=[("Priya", 7, 2.0, "8I", None)], team="Duffers")
    r = league_round(e)
    assert e._week_ctp(r) == {5: ("Duffers", 4.0), 7: ("Priya", 2.0)}
    assert e._league_longest_drive() == ("Bea", 305.0)
    # A local shot with no known hitter (one GSPro profile for a team) goes to the team.
    local_round(e, "r-2", shots=[("MikeD", 7, 1.0, "8I", None)])
    e.store.db.execute("UPDATE shots SET attributed = 0 WHERE record_uuid = 'r-2'")
    assert e._week_ctp(r)[7] == ("Aces", 1.0)


def test_the_league_best_drive_callout_reads_the_pack(tmp_path):
    e = paired(tmp_path, drive=["Tony", 300.0, day(-15)])
    league_round(e)
    assert e._league_longest_drive()[1] == 300.0
    # (an unpaired booth reads the season file's, as before: tests/test_golden_unpaired.py)
    e._cloud_from = None
    assert e._league_longest_drive() is None


def test_this_bays_rows_for_the_drive_and_the_holes_are_the_seasons(tmp_path):
    e = paired(tmp_path, holes={"Pebble Beach": {}})
    league_round(e)
    local_round(e, "r-last-season", days_ago=30, shots=[("Mike", 1, None, "DR", 330.0)], scores={"5": 1})
    assert e._league_longest_drive() is None and e._league_hole_scoring("Pebble Beach", 5) == []
    local_round(e, "r-now", shots=[("Mike", 1, None, "DR", 290.0)], scores={"5": 2})
    assert e._league_longest_drive() == ("Mike", 290.0) and e._league_hole_scoring("Pebble Beach", 5) == [2]


def _ctp_tee(e, r, hole_seq: int):
    """The round on a CTP hole (seq), its card's par 3."""
    r.seq = hole_seq
    r.par[hole_seq] = 3


def test_the_tee_shot_claims_nothing_of_the_week_when_the_pack_cant_say(tmp_path):
    from commentator.hud import Hud

    for kw, known in (({}, True), ({"ctp": {}, "trimmed": True}, False), ({"talk": False}, False)):
        e = paired(tmp_path / str(len(kw)) / str(known), **kw)
        r = league_round(e)
        _ctp_tee(e, r, 5)
        on_tee = e._ctp_facts(1, player="Mike")
        assert any(f.startswith("This is one of the week's closest-to-the-pin holes") for f in on_tee)
        assert any("The one to beat this week: Tony" in f for f in on_tee) is known
        e._ctp_tee_shot = lambda rr, player: ("Mike", None)
        landed = e._ctp_facts(2, hud=Hud(lie="green", to_pin="20 feet"), player="Mike")
        assert landed[0] == "Mike's tee shot on this closest-to-the-pin hole finished on the green, 20 feet from the hole."
        assert any("this week" in f for f in landed) is known, landed
        if known:   # (20 feet is outside Tony's 12: his is still the closest)
            assert "Tony's 12 feet is still the closest this week." in landed
