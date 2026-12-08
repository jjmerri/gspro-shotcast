import json
import sqlite3

import pytest

from commentator import season_analytics as A
from commentator import stats_web
from commentator.store import Store

PARS = {str(h): p for h, p in zip(range(1, 10), [4, 4, 3, 5, 4, 3, 4, 5, 4])}


class _Conn(sqlite3.Connection):
    path = None


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "season.db"
    Store(str(path)).close()
    conn = sqlite3.connect(path, factory=_Conn)
    conn.row_factory = sqlite3.Row
    conn.path = path
    yield conn
    conn.close()


_ts = iter(range(1, 10_000))


def shot(db, player="Ann", **kw):
    row = {"session_id": 1, "ts": next(_ts), "player": player, "course": "Pebble", "is_putt": 0, "attributed": 1,
           "mulligan": 0, "is_league": 0, **kw}
    return db.execute(f"INSERT INTO shots ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                      tuple(row.values())).lastrowid


def player_round(db, player, scores, fmt=None, league=0):
    db.execute("INSERT INTO player_rounds (session_id, ended_at, player, course, fmt, scores, hole_pars, is_league,"
               " complete, holes_played) VALUES (1, 0, ?, 'Pebble', ?, ?, ?, ?, 1, ?)",
               (player, fmt, json.dumps({str(h): s for h, s in scores.items()}), json.dumps(PARS), league, len(scores)))


def par4(db, player="Ann", hole="Hole 1, par 4, 400 yards", **last):
    """Drive to the fairway, approach to 20 ft, two-putt: a par with the second putt conceded."""
    shot(db, player, hole=hole, shot_number=1, club="DR", lie_before="tee", to_pin_yards=400, lie_after="fairway")
    shot(db, player, hole=hole, shot_number=2, club="8I", lie_before="fairway", to_pin_yards=150, finish_yards=20 / 3)
    shot(db, player, hole=hole, shot_number=3, club="PT", is_putt=1, lie_before="green", to_pin_yards=20 / 3,
         outcome="conceded")
    shot(db, player, hole=hole, shot_number=4, is_putt=1, lie_before="green", outcome="gimme")


def test_baseline_interpolates_and_reads_feet_on_the_green():
    assert A.expected("fairway", 100) == pytest.approx(2.80)
    assert A.expected("fairway", 110) == pytest.approx(2.825)
    assert A.expected("green", 10 / 3) == pytest.approx(1.61)              # 10 ft
    assert A.expected("deep rough", 100) == pytest.approx(3.02 + A.DEEP_ROUGH_EXTRA)
    assert A.expected("tee", 700) > A.expected("tee", 600)                  # extrapolates past the table
    assert A.expected("fairway", None) is None


def test_holes_split_on_stroke_one_and_strokes_gained_add_up(db):
    par4(db)
    par4(db, hole="par 4, 380 yards")                                        # hole number not read yet
    shot(db, hole="Hole 3, par 3, 150 yards", shot_number=1, club="7I", lie_before="tee", to_pin_yards=150)
    db.commit()
    holes = A.holes_played(db)
    assert [(h["complete"], h["score"]) for h in holes] == [(True, 4), (True, 4), (False, None)]
    sg = [s for s in A.strokes_gained(holes) if s["shot_id"] <= 4]
    # Each stroke: expected before - expected after - 1; the conceded tap-in ends the hole at 1.0.
    assert [s["category"] for s in sg] == ["off_tee", "approach", "putting"]
    assert sum(s["sg"] for s in sg) == pytest.approx(A.expected("tee", 400) - 1.0 - 3)
    shot(db, hole="Hole 4, par 5, 500 yards", shot_number=1, club="DR", lie_before="tee", to_pin_yards=500)
    shot(db, hole="Hole 4, par 5, 500 yards", shot_number=3, club="3W", lie_before="rough", to_pin_yards=250)
    db.commit()
    assert len(A.strokes_gained(A.holes_played(db))) == 6     # unfinished holes don't count at all
    assert A.sg_summary(A.holes_played(db))["Ann"]["holes"] == 2


def test_a_bigger_gimme_circle_than_usual_is_worth_more(db):
    for sid in (4, 6):
        db.execute("INSERT OR IGNORE INTO sessions (id, started_at, date) VALUES (?, 0, '2026-10-01')", (sid,))
    for g in (4 / 3, 6 / 3):
        hole, sess = f"Hole {int(g * 3)}, par 4, 400 yards", int(g * 3)
        shot(db, hole=hole, shot_number=1, club="DR", lie_before="tee", to_pin_yards=400, gimme_yards=g, session_id=sess)
        shot(db, hole=hole, shot_number=2, club="8I", lie_before="fairway", to_pin_yards=150, gimme_yards=g,
             session_id=sess)
        shot(db, hole=hole, shot_number=3, is_putt=1, lie_before="green", outcome="gimme", gimme_yards=g, session_id=sess)
    # The 6 ft session's par 3, its tee shot without a radius (and so its gimme): the session's radius.
    shot(db, hole="Hole 7, par 3, 150 yards", shot_number=1, club="8I", lie_before="tee", to_pin_yards=150, session_id=6)
    shot(db, hole="Hole 7, par 3, 150 yards", shot_number=2, is_putt=1, lie_before="green", outcome="gimme", session_id=6)
    db.commit()
    holes = A.holes_played(db)
    usual, big, par3 = [s["sg"] for s in A.strokes_gained(holes, 4.0) if s["category"] == "approach"]
    assert usual == pytest.approx(A.expected("fairway", 150) - 1.0 - 1)      # the usual circle: tap-in at 1.0
    spared = A.expected("green", 4 / 3) - A.expected("green", 8 / 9)
    assert big == pytest.approx(usual - spared)
    assert par3 == pytest.approx(A.expected("tee", 150) - 1.0 - spared - 1)
    assert [s["sg"] for s in A.strokes_gained(holes) if s["category"] == "approach"][:2] == pytest.approx([usual, usual])


def test_a_penalty_stroke_costs_a_shot_and_mulligans_and_scrambles_are_left_out(db):
    shot(db, hole="Hole 1, par 4, 400 yards", shot_number=1, club="DR", lie_before="tee", to_pin_yards=400)
    shot(db, hole="Hole 1, par 4, 400 yards", shot_number=1, club="DR", lie_before="tee", to_pin_yards=400, mulligan=1)
    shot(db, hole="Hole 1, par 4, 400 yards", shot_number=3, club="8I", lie_before="fairway", to_pin_yards=150)
    shot(db, hole="Hole 1, par 4, 400 yards", shot_number=4, club="PT", is_putt=1, lie_before="green",
         to_pin_yards=2, outcome="holed")
    shot(db, "Bob", hole="Hole 1, par 4, 400 yards", shot_number=1, club="DR", lie_before="tee", to_pin_yards=400,
         fmt="scramble")
    db.commit()
    holes = A.holes_played(db)
    assert [(h["player"], len(h["strokes"]), h["score"]) for h in holes] == [("Ann", 3, 4)]
    tee = A.strokes_gained(holes)[0]
    assert tee["sg"] == pytest.approx(A.expected("tee", 400) - A.expected("fairway", 150) - 2)


def test_gapping_uses_full_swings_and_reads_the_flight(db):
    for carry, speed in ((100, 90), (104, 92), (98, 91), (25, 40), (15, 30)):
        shot(db, club="PW", carry_raw=carry, ball_speed=speed, club_speed=75, start_direction=0.5, spin_axis=-5)
    for carry in (230, 240, 250):
        shot(db, club="DR", carry_raw=carry, ball_speed=150, club_speed=100, start_direction=3, spin_axis=10)
    db.commit()
    dr, pw = A.gapping(db, "Ann")
    assert (pw["club"], pw["n"], pw["swings"], pw["carry"]) == ("PW", 3, 5, 100)
    assert dr["gap_to_next"] == 140 and pw["gap_to_next"] is None
    assert pw["miss"] == "starts straight, draw" and dr["miss"] == "starts 3° right, slice"


def test_gapping_leaves_out_the_rough_where_gspros_club_is_often_one_short(db):
    # GSPro picks the club by distance, not lie: Josh's "9-irons" from the rough carried 131 to 113.
    for carry in (112, 113, 114, 115, 111):
        shot(db, club="9I", carry_raw=carry, ball_speed=89, lie_before="fairway")
    for carry in (130, 131, 132):
        shot(db, club="9I", carry_raw=carry, ball_speed=98, lie_before="rough")
    for carry in (100, 110, 120):                      # too few clean PWs: every lie counts
        shot(db, club="PW", carry_raw=carry, ball_speed=85, lie_before="rough" if carry > 100 else "tee")
    db.commit()
    nine, pw = A.gapping(db, "Ann")
    assert (nine["carry"], nine["n"], nine["swings"], nine["any_lie"]) == (113, 5, 8, False)
    assert (pw["carry"], pw["n"], pw["any_lie"]) == (110, 3, True)


def test_gapping_goes_by_the_nights_since_a_date(db):
    old = db.execute("INSERT INTO sessions (started_at, date) VALUES (0, '2024-01-10')").lastrowid
    db.execute("UPDATE sessions SET date = '2025-06-01' WHERE id = 1")
    for carry in (150, 152, 154):
        shot(db, club="7I", carry_raw=carry, ball_speed=110)
        shot(db, club="7I", carry_raw=carry + 20, ball_speed=110, session_id=old)   # last year's 7-iron
    shot(db, club="5I", carry_raw=190, ball_speed=120, session_id=old)
    db.commit()
    assert [(c["club"], c["n"], c["carry"]) for c in A.gapping(db, "Ann")] == [("5I", 1, 190), ("7I", 6, 162)]
    assert [(c["club"], c["n"], c["carry"]) for c in A.gapping(db, "Ann", since="2025-06-01")] == [("7I", 3, 152)]


def test_gapping_takes_the_game_carry_when_no_raw_carry_was_sent_or_read(db):
    # A launch monitor that sends a carry of 0 and no CARRY (raw) tile on screen.
    for carry in (100, 104, 98):
        shot(db, club="PW", carry_raw=0, carry_game_yards=carry, ball_speed=90)
    shot(db, club="PW", carry_raw=110, carry_game_yards=120, ball_speed=91)
    db.commit()
    [pw] = A.gapping(db, "Ann")
    assert (pw["n"], pw["game"], pw["carry"]) == (4, 3, 102)


def test_a_lefty_s_shots_are_named_for_their_hand(db, tmp_path):
    from commentator import shot_shape
    from commentator.hud import Hud
    from commentator.models import Shot

    # Starting right and curving right: a right-hander's push slice is a left-hander's pull hook.
    assert shot_shape.shape(3, 10, 200, handed="RH") == shot_shape.shape(3, 10, 200) == "Push slice"
    assert shot_shape.shape(3, 10, 200, handed="LH") == "Pull hook"
    for carry in (230, 240, 250):
        shot(db, player="Dan", club="DR", carry_raw=carry, ball_speed=150, start_direction=3, spin_axis=10,
             handed="LH")
    db.commit()
    assert A.gapping(db, "Dan")[0]["miss"] == "starts 3° right, hook"
    # The booth stores the hand it read with each shot.
    st = Store(str(tmp_path / "hands.db"))
    sid = st.record_shot(player="Dan", hole="Hole 1", shot=Shot(club="DR", handed="RH"), before=Hud(handed="lh"),
                         after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
    assert st.db.execute("SELECT handed FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "LH"
    st.close()


def test_highlights_and_records_by_date_range(db):
    from datetime import date

    starts = stats_web.period_starts(date(2026, 5, 31))
    assert starts == {"3m": "2026-02-28", "6m": "2025-11-30", "9m": "2025-08-31", "1y": "2025-05-31", "all": None}
    db.execute("INSERT INTO sessions (id, date, started_at) VALUES (2, '2025-01-10', 0)")
    db.execute("UPDATE sessions SET date = '2026-05-20' WHERE id = 1")
    tee = {"club": "DR", "shot_number": 1, "lie_before": "tee", "hole": "Hole 1, par 4, 400 yards"}
    shot(db, "Bo", total_yards=320, ts=10**10, **tee)  # this year, matching it (stored first)
    shot(db, session_id=2, total_yards=320, **tee)      # last year's bomb
    shot(db, total_yards=250, **tee)
    db.commit()
    got = stats_web.highlights_by_period(db, today=date(2026, 5, 31))
    assert [(d["player"], d["v"]) for d in got["highlights"]["1y"]["drives"]] == [("Bo", 320), ("Ann", 250)]
    # A tie goes to whoever hit it first.
    assert [(d["player"], d["v"]) for d in got["highlights"]["all"]["drives"]] == [("Ann", 320), ("Bo", 320), ("Ann", 250)]
    assert got["records"]["3m"]["longest_drive"]["player"] == "Bo" and got["records"]["all"]["longest_drive"]["player"] == "Ann"
    ann = stats_web.highlights_by_period(db, player="Ann", today=date(2026, 5, 31))
    assert [d["v"] for d in ann["highlights"]["1y"]["drives"]] == [250]
    assert ann["records"]["3m"]["longest_drive"]["v"] == 250 and ann["records"]["all"]["longest_drive"]["v"] == 320
    assert ann["records"]["1y"] == stats_web.records(db, None, "Ann", "2025-05-31")
    assert got["records"]["all"] == stats_web.records(db) and got["highlights"]["all"] == A.highlights(db, A.holes_played(db))
    # Jarod's league plays October to April: a putt from this autumn holds the season's record into
    # the new year, and the next October it starts over.
    assert "season" not in starts
    assert stats_web.period_starts(date(2027, 1, 5), "10-01")["season"] == "2026-10-01"
    assert stats_web.season_start("10-01", date(2026, 10, 1)) == "2026-10-01"
    assert stats_web.season_start("10-01", date(2026, 9, 30)) == "2025-10-01"
    assert stats_web.season_start("02-29", date(2027, 3, 1)) == "2027-02-28"
    assert stats_web.season_start(None) is None
    got = stats_web.highlights_by_period(db, today=date(2026, 5, 31), season="05-01")
    assert got["records"]["season"]["longest_drive"]["player"] == "Bo"


def test_holes_for_each_context_in_a_build_match_reading_that_context_alone(db):
    from commentator.round_record import frozen

    for i, (league, tournament) in enumerate([(1, 0), (0, 1), (0, 0), (1, 0)]):
        for n, lie in ((1, "tee"), (2, "green")):
            shot(db, hole=f"Hole {i + 1}, par 4, 400 yards", shot_number=n, lie_before=lie, to_pin_yards=400 / n,
                 is_league=league, is_tournament=tournament, outcome="holed" if n == 2 else None)
    db.commit()
    alone = {c: A.holes_played(db, c) for c in (None, "league", "tournament", "practice")}
    assert [len(h) for h in alone.values()] == [4, 2, 1, 1]
    with frozen(db):
        assert {c: A.holes_played(db, c) for c in alone} == alone


def test_recovery_counts_greens_found_from_trouble(db):
    hole = "Hole 1, par 4, 400 yards"
    shot(db, hole=hole, shot_number=1, club="DR", lie_before="tee", to_pin_yards=400)
    shot(db, hole=hole, shot_number=2, club="7I", lie_before="rough", to_pin_yards=160, finish_yards=30)
    shot(db, hole=hole, shot_number=3, club="SW", lie_before="sand", to_pin_yards=30, finish_yards=3)
    shot(db, hole=hole, shot_number=4, club="PT", is_putt=1, lie_before="green", to_pin_yards=3, outcome="holed")
    db.commit()
    rec = {(r["lie"], r["band"]): r for r in A.recovery(A.holes_played(db))["Ann"]}
    assert rec[("rough", "long")]["green_pct"] == 0.0
    assert rec[("sand", "greenside")]["green_pct"] == 100.0 and rec[("sand", "greenside")]["avg_left"] == 3


def test_courses_rank_holes_and_highlights_find_streaks_bounce_backs_and_real_hole_outs(db):
    nine = {h: PARS[str(h)] for h in range(1, 10)}
    player_round(db, "Ann", {**nine, 1: 3, 2: 3, 4: 3, 6: 6})               # birdie-birdie, eagle, a +3
    player_round(db, "Bob", {**nine, 3: 1, 5: 5, 6: 2, 7: 5, 9: 5})          # an ace; bogey then birdie
    player_round(db, "Cat", {h: 1 for h in range(1, 10)}, fmt="scramble")    # shared ball: not counted
    hole = "Hole 7, par 4, 400 yards"
    shot(db, hole=hole, shot_number=1, club="DR", lie_before="tee", to_pin_yards=400)
    shot(db, hole=hole, shot_number=2, club="SW", lie_before="rough", to_pin_yards=40, outcome="holed")
    # The older rows' bug: a full shot marked holed with more strokes after it isn't a hole-out.
    shot(db, hole="Hole 8, par 3, 150 yards", shot_number=1, club="9I", lie_before="fairway", to_pin_yards=150,
         outcome="holed")
    shot(db, hole="Hole 8, par 3, 150 yards", shot_number=2, club="PT", is_putt=1, lie_before="green",
         to_pin_yards=2, outcome="holed")
    db.commit()
    (c,) = A.courses(db)
    assert c["rounds"] == 2 and c["hardest"] == 6 and c["players"] == ["Ann", "Bob"]
    assert c["best"]["player"] == "Ann" and c["best"]["to_par"] == -1
    h = A.highlights(db, A.holes_played(db))
    kinds = sorted((m["player"], m["kind"]) for m in h["moments"])
    assert kinds == [("Ann", "eagle"), ("Ann", "holed out"), ("Bob", "ace")]
    assert [(s["player"], s["holes"]) for s in h["streaks"]] == [("Ann", [1, 2])]
    assert [(b["player"], b["holes"], b["from"], b["to"]) for b in h["bounce_backs"]] == [("Bob", [5, 6], "bogey", "birdie")]
    assert h["blowups"][0]["hole"] == 6 and h["blowups"][0]["over"] == 3


def test_a_scramble_chip_in_is_a_moment_for_who_hit_it(db):
    hole = "Hole 4, par 5, 447 yards"
    shot(db, "Josh", hole=hole, shot_number=4, club="LW", lie_before="deep rough", to_pin_yards=11.3, fmt="scramble")
    shot(db, "Corey", hole=hole, shot_number=4, club="LW", lie_before="deep rough", to_pin_yards=11.3,
         fmt="scramble", outcome="holed", finish_yards=0)
    # An older row's stale hole-out: Josh played on after it on that hole.
    shot(db, "Josh", hole="Hole 5, par 4, 405 yards", shot_number=2, club="9I", lie_before="fairway",
         to_pin_yards=150, fmt="scramble", outcome="holed")
    shot(db, "Josh", hole="par 4, 405 yards", shot_number=3, club="PT", is_putt=1, lie_before="green",
         to_pin_yards=3, fmt="scramble", outcome="holed")
    db.commit()
    h = A.highlights(db, A.holes_played(db))
    assert [(m["player"], m["kind"], m["hole"], m["text"]) for m in h["moments"]] == [
        ("Corey", "holed out", 4, "Holed out from 11 yd (deep rough, LW)")]
    assert [(x["player"], x["outcome"]) for x in h["chips"]][:1] == [("Corey", "holed")]


def test_top_lists_keep_exact_distances_so_the_page_rounds_once(db):
    # A 7.71 ft putt is 2.35 m; rounded to 8 ft first it would show as 2.4 m beside the records' 2.3 m.
    shot(db, hole="Hole 1, par 3, 150 yards", shot_number=1, club="7I", lie_before="tee", to_pin_yards=150)
    shot(db, hole="Hole 1, par 3, 150 yards", shot_number=2, club="PT", is_putt=1, lie_before="green",
         to_pin_yards=2.57, outcome="holed")
    db.commit()
    h = A.highlights(db, A.holes_played(db))
    assert [x["v"] for x in h["putts"]] == [pytest.approx(7.71)]


def test_league_courses_count_a_team_formats_card_once_per_team_and_practice_never(db):
    nine = {h: PARS[str(h)] for h in range(1, 10)}

    def team_round(side, players, scores, league):
        card = json.dumps({str(h): s for h, s in scores.items()})
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, format, side, team, holes, gross, par,"
                   " scores, hole_pars, is_league, players) VALUES (1, 0, '2026-11-16', 'Pebble', 'scramble', ?, ?,"
                   " 9, 0, 36, ?, ?, ?, ?)", (side, side, card, json.dumps(PARS), league, json.dumps(players)))
        for p in players:   # each partner's copy of the team card
            player_round(db, p, scores, fmt="scramble", league=league)

    db.execute("INSERT OR IGNORE INTO sessions (id, date) VALUES (1, '2026-11-16')")
    team_round("Dan and Derek", ["Dan", "Derek"], {**nine, 3: 2}, 1)
    team_round("Kyle and Mike", ["Kyle", "Mike"], {**nine, 7: 6}, 1)
    team_round("Cam and Josh", ["Cam", "Josh"], {**nine, 1: 2, 2: 2}, 0)   # a practice scramble
    player_round(db, "Ann", nine)                                           # a practice individual
    db.commit()
    (c,) = A.courses(db, "league")
    assert c["rounds"] == 2 and c["players"] == ["Dan", "Derek", "Kyle", "Mike"]
    assert c["best"]["player"] == "Dan and Derek" and c["best"]["to_par"] == -1
    assert [h["n"] for h in c["holes"]] == [2] * 9 and c["hardest"] == 7
    (mine,) = A.courses(db, "league", "Derek")
    assert mine["rounds"] == 1 and mine["players"] == ["Dan", "Derek"]
    for ctx in ("practice", None):   # never a scramble's nine outside league play
        (c,) = A.courses(db, ctx)
        assert c["rounds"] == 1 and c["players"] == ["Ann"] and c["best"]["player"] == "Ann"


def test_highlights_point_at_their_stroke_for_links_and_video(db):
    player_round(db, "Ann", {**{h: PARS[str(h)] for h in range(1, 10)}, 4: 3})   # an eagle on the par-5 4th
    db.execute("UPDATE player_rounds SET ended_at = 1e9")
    hole = "Hole 4, par 5, 500 yards"
    shot(db, hole=hole, shot_number=1, club="DR", lie_before="tee", to_pin_yards=500, total_yards=280)
    shot(db, hole=hole, shot_number=2, club="3W", lie_before="fairway", to_pin_yards=220, finish_yards=4)
    putt = shot(db, hole=hole, shot_number=3, club="PT", is_putt=1, lie_before="green", to_pin_yards=4, outcome="holed")
    db.commit()
    h = A.highlights(db, A.holes_played(db))
    (eagle,) = [m for m in h["moments"] if m["kind"] == "eagle"]
    assert eagle["id"] == putt and eagle["ts"] == db.execute("SELECT ts FROM shots WHERE id = ?", (putt,)).fetchone()[0]
    assert h["putts"][0]["id"] == putt


def test_booth_phrases_and_transcript(db):
    sid = shot(db, hole="Hole 1, par 4, 400 yards", shot_number=1, club="DR", lie_before="tee", to_pin_yards=400)
    lines = [("pbp", "shot", "Onto the green, Duke, onto the green.", sid),
             ("color", "shot", "What a strike, Nigel! What a strike.", sid),
             ("pbp", "opener", "Welcome to Pebble.", None)]
    for i, (who, kind, text, shot_id) in enumerate(lines):
        db.execute("INSERT INTO lines (session_id, shot_id, ts, kind, speaker, text) VALUES (1, ?, ?, ?, ?, ?)",
                   (shot_id, i if shot_id is None else 100 + i, kind, who, text))
    db.execute("INSERT INTO predictions (session_id, ts, commentator, kind, predicted, actual, correct)"
               " VALUES (1, 0, 'color', 'putt', 'make', 'made', 1)")
    db.commit()
    names = {"pbp": "Nigel", "color": "Duke"}
    b = A.booth(db, names)
    pbp = next(c for c in b["commentators"] if c["key"] == "pbp")
    assert pbp["name"] == "Nigel" and pbp["lines"] == 2 and pbp["kinds"] == {"shot": 1, "opener": 1}
    assert "onto the green" in pbp["phrases"] and not any("duke" in p for p in pbp["phrases"])
    assert b["calls"][0]["who"] == "Duke"
    t = A.transcript(db, 1, names)
    assert [(x["name"], x["kind"]) for x in t] == [("Nigel", "opener"), ("Nigel", "shot"), ("Duke", "shot")]
    assert [x["id"] for x in A.broadcasts(db)] == [1]


def test_booth_phrases_come_from_the_nights_since_while_its_counts_stay_lifetime(db):
    db.execute("UPDATE sessions SET date = '2025-01-01' WHERE id = 1")
    db.execute("INSERT INTO sessions (id, date, started_at) VALUES (2, '2025-01-08', 2)")
    for sid, text in ((2, "Soft landing now. Soft landing now."), (1, "Big drive there. Big drive there.")):
        db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text) VALUES (?, 0, 'shot', 'pbp', ?)", (sid, text))
    db.commit()
    (lifetime,) = A.booth(db)["commentators"]
    assert lifetime["phrases"][:2] == ["soft landing now", "big drive there"]   # a tie: the line said first
    b = A.booth(db, None, "2025-01-08")
    (pbp,) = b["commentators"]
    assert pbp["lines"] == 2 and "soft landing now" in pbp["phrases"] and not any("big" in p for p in pbp["phrases"])
    assert [n["lines"] for n in b["nights"]] == [1, 1]


def test_broadcasts_list_each_sessions_courses_and_players_in_order(db):
    db.execute("INSERT INTO sessions (id, date, started_at) VALUES (2, '2025-01-08', 2)")
    db.execute("UPDATE sessions SET started_at = 1 WHERE id = 1")
    for sid, player, course in ((1, "Bo", "Pebble"), (2, "Cy", "Augusta"), (1, "Ann", "Pebble"), (2, "unknown", "Pebble"),
                                (1, "Bo", "Augusta"), (2, "Ann", None), (1, None, "Pebble")):
        shot(db, player, session_id=sid, course=course)
    db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text) VALUES (1, 0, 'opener', 'pbp', 'Hi.'),"
               " (2, 0, 'opener', 'pbp', 'Hi.'), (2, 1, 'opener', 'pbp', 'Again.')")
    db.commit()
    assert [(b["id"], b["lines"], b["courses"], b["players"]) for b in A.broadcasts(db)] == [
        (2, 2, ["Augusta", "Pebble"], ["Cy", "Ann"]),
        (1, 1, ["Pebble", "Augusta"], ["Bo", "Ann"])]


def test_published_site_has_the_summary_and_transcripts(db, tmp_path):
    from commentator import stats_site

    player_round(db, "Ann", {1: 4})   # listed under Players: she has a round
    shot(db, hole="Hole 1, par 4, 400 yards", shot_number=1, club="DR", lie_before="tee", to_pin_yards=400)
    db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text) VALUES (1, 0, 'opener', 'pbp', 'Hello.')")
    db.commit()
    vdir = tmp_path / "site" / "v" / stats_site.build(db.path, tmp_path / "site", {"pbp": "Nigel"})
    [data] = json.loads((vdir / "data.json").read_text())
    pub = sqlite3.connect(tmp_path / "site" / data["file"])
    t = json.loads(pub.execute("SELECT json FROM pub_transcript WHERE session_id = 1").fetchone()[0])
    assert t[0]["name"] == "Nigel"
    pub.close()
    body = json.loads((vdir / "summary-all.json").read_text())
    assert {"courses", "highlights", "booth", "broadcasts"} <= set(body)
    assert body["players"][0]["gapping"] is not None and "trend" in body["players"][0]


def test_closest_approaches_leave_out_chips_and_par_4_tee_shots(db):
    shot(db, hole="Hole 1, par 4, 300 yards", shot_number=1, club="DR", lie_before="tee", to_pin_yards=300, finish_yards=1)
    shot(db, hole="Hole 2, par 3, 150 yards", shot_number=1, club="8I", lie_before="tee", to_pin_yards=150, finish_yards=3)
    shot(db, hole="Hole 3, par 4, 400 yards", shot_number=2, club="9I", lie_before="fairway", to_pin_yards=130,
         finish_yards=5)
    shot(db, hole="Hole 4, par 5, 500 yards", shot_number=2, club="3W", lie_before="fairway", to_pin_yards=260,
         finish_yards=0.5)                                                   # too far out to be an approach
    shot(db, hole="Hole 5, par 4, 400 yards", shot_number=3, club="LW", lie_before="rough", to_pin_yards=20,
         finish_yards=0.2)
    shot(db, hole="Hole 6, par 4, 400 yards", shot_number=3, club="SW", lie_before="sand", to_pin_yards=15,
         finish_yards=0, outcome="holed")
    shot(db, hole="Hole 7, par 5, 520 yards", shot_number=2, club="4I", lie_before="fairway", to_pin_yards=210,
         finish_yards=8)
    db.commit()
    h = A.highlights(db, A.holes_played(db))
    assert [x["club"] for x in h["approaches"]] == ["8I", "9I", "4I"]
    assert [(x["club"], x["outcome"]) for x in h["chips"]] == [("SW", "holed"), ("LW", None)]
    # A record for each distance band: the 4-iron from 210 holds its own, however much closer the 8-iron got.
    bands = {(b["from"], b["to"]): b["best"] for b in stats_web.records(db)["approaches"]}
    assert list(bands) == [(50, 100), (100, 150), (150, 200), (200, 250)]
    assert (bands[(100, 150)]["club"], bands[(100, 150)]["from_yd"]) == ("8I", 150)
    assert bands[(200, 250)]["club"] == "4I" and bands[(50, 100)] is None and bands[(150, 200)] is None


def test_a_season_db_from_before_the_stored_nine_still_opens(db):
    # Stats browsing and publishing open the database read-only and never migrate it, so a file
    # copied from the sim PC before the nine columns existed has to fall back to prorating rather
    # than fail to open at all.
    player_round(db, "Ann", {h: 4 for h in range(1, 10)})
    db.execute("ALTER TABLE player_rounds DROP COLUMN nine_to_par")
    db.commit()
    p = stats_web.player(db, "Ann")
    assert p["rounds"] == 1 and p["best_to_par_9"] == 0
    assert [c["rounds"] for c in A.courses(db)] == [1]


def test_dispersion_lands_each_full_swing_and_rings_the_spread(db):
    import math

    from commentator import shot_shape

    # Straight out on a 3° start: carried out sideways, and the curve on top of it.
    assert A.lateral_yards(3, 0, 200) == pytest.approx(200 * math.sin(math.radians(3)))
    assert A.lateral_yards(0, 10, 200) == pytest.approx(shot_shape.curve_yards(10, 200, A.DISPERSION_CURVE))
    assert A.lateral_yards(None, 0, 200) is None
    # Longer swings go further right: the ring leans right with distance.
    for carry, start in ((140, -2), (145, -1), (150, 0), (155, 1), (160, 2)):
        shot(db, club="7I", carry_raw=carry, ball_speed=110, start_direction=start, spin_axis=0)
    for carry in (100, 104):                                   # too few for a spread
        shot(db, club="PW", carry_raw=carry, ball_speed=90, start_direction=-1, spin_axis=0)
    shot(db, club="PW", carry_raw=102, ball_speed=90)          # no launch direction: no landing spot
    db.commit()
    seven, pw = A.gapping(db, "Ann")
    assert len(seven["landing"]) == 5 and seven["side"] == 0.0
    e = seven["ellipse"]
    assert (e["x"], e["y"]) == (pytest.approx(0, abs=0.5), 150) and 0 < e["tilt"] < 45
    assert e["long"] > e["short"] >= 0 and seven["width"] > 0
    assert (pw["n"], len(pw["landing"]), pw["ellipse"], pw["width"]) == (3, 2, None, None)
    assert pw["side"] < 0
    # Where GSPro logged the ball finishing, that, over the estimate; a swing with no direction counts too.
    ids = [r[0] for r in db.execute("SELECT id FROM shots WHERE club = 'PW' ORDER BY id")]
    pw = next(c for c in A.gapping(db, "Ann", finish={ids[0]: 6.0, ids[2]: 8.0}) if c["club"] == "PW")
    assert sorted(x for x, _ in pw["landing"]) == [round(A.lateral_yards(-1, 0, 104), 1), 6.0, 8.0]
    assert pw["side_logged"] == 2
