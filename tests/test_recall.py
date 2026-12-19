import json
from datetime import date

from commentator import recall

TODAY = date(2026, 11, 3)


def _row(day="2026-11-02", course="Pebble", gross=40, par=36, played=9, to_par9=None, scores=None, pars=None,
         **kw):
    pars = pars or {str(h): 4 for h in range(1, 10)}
    scores = scores or {h: 4 for h in pars}
    return {"date": day, "course": course, "gross": gross, "par": par, "played": played, "is_league": 0,
            "holes": played, "complete": 1,
            "to_par9": gross - par if to_par9 is None else to_par9, "scores": json.dumps(scores),
            "hole_pars": json.dumps(pars), "putts": 16, "putt_holes": 9, "fir_hit": 3, "fir_tries": 7,
            "gir_hit": 4, "gir_tries": 9, **kw}


def test_the_last_round_says_when_where_and_the_score():
    assert recall.last_round_fact("Dan", [_row()], TODAY) == \
        "Dan's last round: yesterday, 40 (4 over par) for 9 holes at Pebble."
    assert recall.last_round_fact("Dan", [_row(day="2026-10-06", is_league=1)], TODAY) == \
        "Dan's last round in the league: on October 6, 4 weeks ago, 40 (4 over par) for 9 holes at Pebble."
    assert recall.last_round_fact("Dan", [], TODAY) is None


def test_a_standout_is_measured_against_the_sides_own_usual():
    usual = [_row(gross=g) for g in (40, 41, 42)]
    assert recall.standout("Dan", [_row(gross=39), *usual]).text == "That was Dan's best round of the season."
    # Within the norm on every count: nothing stands out.
    assert recall.standout("Dan", [_row(gross=41), *usual]) is None
    # 22 putts against 16 a nine is a putting story, told on a putt.
    st = recall.standout("Dan", [_row(gross=41, putts=22), *usual])
    assert st.moment == "putt" and "22 putts over 9 holes" in st.text and "1.8 usually" in st.text
    # Too few earlier rounds for a usual: only the round's own blow-up hole can stand out.
    blew = _row(gross=43, scores={**{str(h): 4 for h in range(1, 10)}, "7": 7})
    assert recall.standout("Dan", [blew, usual[0]]) == recall.Standout(
        "score", "In that round Dan made a 7 on the par-4 hole 7, a triple bogey.")


def test_a_hole_fact_needs_a_clear_pattern_on_that_hole():
    def here(**scores):
        return _row(scores={**{str(h): 4 for h in range(1, 10)}, **scores})
    assert recall.hole_fact("Dan", [here(**{"3": 5}), here(**{"3": 6})], "pebble", 3) == \
        "Dan has made bogey or worse on this hole both times they've played it before."
    assert recall.hole_fact("Dan", [here(**{"3": 5}), here(**{"3": 4})], "Pebble", 3) is None   # mixed
    assert recall.hole_fact("Dan", [here(), here(), here()], "Pebble", 3) == \
        "Dan has never dropped a shot on this hole in 3 rounds here."
    assert recall.hole_fact("Dan", [here(**{"3": 8}), here(**{"3": 3})], "Pebble", 3) == \
        "Last time here Dan made an 8 on this hole, a quadruple bogey."
    assert recall.hole_fact("Dan", [here(**{"3": 5}), here(**{"3": 5})], "Augusta", 3) is None   # another course


def test_the_course_fact_tells_a_first_visit_only_against_a_real_record():
    rows = [_row(course="Augusta"), _row(course="Augusta"), _row(course="Pebble", day="2026-10-20", gross=38),
            _row(course="Pebble", day="2026-10-10", gross=41)]
    assert recall.course_fact("Dan", rows, "pebble", TODAY) == \
        "Dan has played Pebble 2 times before, most recently on October 20, 2 weeks ago; best: 38 (2 over par) for 9 holes."
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY) == "This is Dan's first recorded round at Bethpage."
    assert recall.course_fact("Dan", rows[:2], "Bethpage", TODAY) is None
    # Only ever played here in a scramble: not a first visit (a real opener said "never played here").
    team = [{"course": "Bethpage", "date": "2026-10-28", "ended_at": None, "format": "scramble", "side": "Dan & Corey"}]
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY, team) == (
        "Dan has played Bethpage before only as part of Dan & Corey in a scramble, most recently "
        f"{recall.when(team[0], TODAY)}; this is the first time on their own.")
    assert recall.course_fact("Dan", rows, "pebble", TODAY, team).startswith("Dan has played Pebble 2 times")


def test_missing_counts_and_partial_pars_say_nothing_rather_than_something_wrong():
    usual = [_row(gross=g) for g in (40, 41, 42)]
    assert recall.standout("Dan", [_row(gross=41, putts=None, fir_hit=None, gir_hit=None), *usual]) is None
    # A round quit after a -2 nine and two triples isn't the season's best.
    quit = _row(gross=48, par=44, played=11, holes=18, complete=0, to_par9=-2, pars={str(h): 4 for h in range(1, 12)},
                scores={**{str(h): 4 for h in range(1, 10)}, "1": 3, "2": 3, "10": 7, "11": 7})
    assert recall.standout("Dan", [quit, *usual]).text == "In that round Dan made a 7 on the par-4 hole 10, a triple bogey."
    # A ten-hole round whose tenth par is unknown has no score to par to be a best with.
    partial = _row(gross=41, played=10, to_par9=0, scores={**{str(h): 4 for h in range(1, 10)}, "10": 5})
    rows = [_row(gross=42), partial]
    assert recall.course_fact("Dan", rows, "Pebble", TODAY).endswith("; best: 42 (6 over par) for 9 holes.")
    # An abandoned eleven ranks by its finished nine; it isn't shown as the course best.
    quit = _row(gross=52, played=11, holes=18, complete=0, to_par9=-2,
                pars={str(h): 4 for h in range(1, 12)}, scores={**{str(h): 4 for h in range(1, 11)}, "11": 12})
    assert recall.course_fact("Dan", [_row(gross=37), quit], "Pebble", TODAY).endswith(
        "; best: 37 (1 over par) for 9 holes.")


# ---- a paired booth's all-time record (RoundLocker Cloud's, past the rows' year) ---------------------------

def _record(*courses, rounds=12, total=None, since="2025-11-04"):
    """An all-time record: each course (name, own, team, last, best (day, gross, par, holes) or None)."""
    return recall.AllTime(rounds, {c[0].casefold(): recall.Course(*c) for c in courses},
                          total is not None and total > len(courses), since)


def test_a_course_played_before_the_rows_year_is_told_from_the_all_time_record():
    elsewhere = [_row(course="Augusta", id=-1), _row(course="Augusta", id=-2)]
    old = _record(("Pebble Beach", 9, 0, "2024-06-03", ("2023-05-10", 74, 72, 18)))
    # Not a first round: the first time back, with its best and when.
    assert recall.course_fact("Dan", elsewhere, "pebble beach", TODAY, record=old) == (
        "This is Dan's first time back at Pebble Beach since June 2024; they've played it 9 times before; "
        "best: 74 (2 over par) for 18 holes, in May 2023.")
    # With no rows at all, the same (the opener tells it without a last round).
    assert recall.course_fact("Dan", [], "Pebble Beach", TODAY, record=old).startswith(
        "This is Dan's first time back at Pebble Beach since June 2024")
    # A last visit within the year the rows don't hold (a busy player's, past their cap): its date.
    capped = _record(("Pebble", 3, 0, "2025-12-01", None))
    assert recall.course_fact("Dan", elsewhere, "Pebble", TODAY, record=capped) == \
        "Dan has played Pebble 3 times before, most recently on December 1, 2025."
    # Once: no best.
    once = _record(("Pebble", 1, 0, "2026-03-01", ("2026-03-01", 70, 72, 18)))
    assert recall.course_fact("Dan", elsewhere, "Pebble", TODAY, record=once) == \
        "Dan has played Pebble 1 time before, most recently on March 1."


def test_the_best_is_the_lower_of_the_rows_and_the_record_and_the_count_the_records():
    recent = [_row(day="2026-10-20", gross=40, id=-1), _row(day="2026-10-10", gross=41, id=-2)]
    old_best = _record(("Pebble", 5, 0, "2026-10-20", ("2024-05-01", 70, 72, 18)))
    assert recall.course_fact("Dan", recent, "Pebble", TODAY, record=old_best) == (
        "Dan has played Pebble 5 times before, most recently on October 20, 2 weeks ago; "
        "best: 70 (2 under par) for 18 holes, in May 2024.")
    # A better round in the rows than the record's best: the rows' (it's among them), no date.
    worse = _record(("Pebble", 5, 0, "2026-10-20", ("2024-05-01", 80, 72, 18)))
    assert recall.course_fact("Dan", recent, "Pebble", TODAY, record=worse).endswith(
        "; best: 40 (4 over par) for 9 holes.")
    # Never fewer than the rows hold.
    short = _record(("Pebble", 1, 0, "2026-10-20", None))
    assert recall.course_fact("Dan", recent, "Pebble", TODAY, record=short).startswith("Dan has played Pebble 2 times")


def test_this_pcs_own_rows_the_record_doesnt_count_are_added():
    rec = _record(("Pebble", 2, 0, "2026-06-01", None), rounds=2)
    today = _row(day="2026-11-03", gross=38, id=5)          # (earlier today: not in the record)
    unsent = _row(day="2026-10-01", gross=39, id=6)         # (not sent, or not counted yet)
    sent = _row(day="2025-01-01", gross=50, id=7)           # (before the rows' year: the record has it)
    held = _row(day="2026-06-01", gross=41, id=-3)          # (the cloud's row: the record has it)
    assert recall.course_fact("Dan", [today, unsent, held, sent], "Pebble", TODAY, record=rec) == (
        "Dan has played Pebble 4 times before, most recently earlier today; best: 38 (2 over par) for 9 holes.")
    # The first-round bar: the record's rounds and this PC's own it doesn't count.
    elsewhere = [_row(course="Augusta", day="2026-11-03", id=8), _row(course="Augusta", day="2026-10-30", id=9)]
    assert recall.course_fact("Dan", elsewhere, "Bethpage", TODAY, record=_record(rounds=1)) == \
        "This is Dan's first recorded round at Bethpage."
    assert recall.course_fact("Dan", elsewhere[:1], "Bethpage", TODAY, record=_record(rounds=1)) is None
    # Only this PC's own today on a course the record doesn't have: not a first round.
    assert recall.course_fact("Dan", [today], "Pebble", TODAY, record=_record(rounds=5)) == \
        "Dan has played Pebble 1 time before, most recently earlier today."


def test_a_first_round_only_off_a_whole_list_and_team_rounds_kept_apart():
    rows = [_row(course="Augusta", id=-1)]
    whole = _record(("Augusta", 12, 0, "2026-11-02", None), rounds=12)
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY, record=whole) == \
        "This is Dan's first recorded round at Bethpage."
    # The cloud's list was cut at its most played: a course missing from it may not be a first visit.
    cut = _record(("Augusta", 12, 0, "2026-11-02", None), rounds=300, total=250)
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY, record=cut) is None
    # Only ever as part of a team, two years ago: not a first visit, and not their own rounds.
    team = _record(("Augusta", 12, 0, "2026-11-02", None), ("Bethpage", 0, 3, "2024-08-01", None))
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY, record=team) == (
        "Dan has played Bethpage before only as part of a team, most recently on August 1, 2024; "
        "this is the first time on their own.")
    # A team round in the rows: told as the rows tell it.
    team_rows = [{"course": "Bethpage", "date": "2026-10-28", "ended_at": None, "format": "scramble",
                  "side": "Dan & Corey", "id": -9}]
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY, team_rows, record=team).startswith(
        "Dan has played Bethpage before only as part of Dan & Corey in a scramble")
    # Team rounds don't count toward their own; and with team rounds there (their days past the rows
    # unknown) it isn't a first time back: when they last played it on their own.
    both = _record(("Bethpage", 2, 5, "2024-08-01", None))
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY, record=both) == \
        "Dan has played Bethpage 2 times before, most recently on their own in August 2024."
    # Own rounds two years ago and a team round there since (in the rows): not a first time back.
    own_only = _record(("Bethpage", 2, 0, "2024-08-01", None))
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY, team_rows, record=own_only) == \
        "Dan has played Bethpage 2 times before, most recently on their own in August 2024."
    # A team round there before their last own one: a first time back still.
    earlier = [{**team_rows[0], "date": "2023-05-01"}]
    assert recall.course_fact("Dan", rows, "Bethpage", TODAY, earlier, record=own_only).startswith(
        "This is Dan's first time back at Bethpage since August 2024")


def test_this_pcs_own_row_of_the_records_last_visit_a_year_ago_is_told_as_a_first_time_back():
    # (the season file still holds the round the record's last is: told by its date, not "N weeks ago")
    old = _row(day="2024-08-01", gross=40, id=4)
    rec = _record(("Pebble", 3, 0, "2024-08-01", None), since="2025-11-04")
    assert recall.course_fact("Dan", [old], "Pebble", TODAY, record=rec) == \
        "This is Dan's first time back at Pebble since August 2024; they've played it 3 times before; best: " \
        "40 (4 over par) for 9 holes."
