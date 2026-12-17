import json
import random
import time
from pathlib import Path

import pytest

from commentator.config import Config
from commentator.engine import Engine
from commentator.grounding import check_line
from commentator.hud import Hud, OcrItem, OtherPlayer, Scorecard, parse_others
from commentator.league import League
from commentator.models import Shot
from commentator.round import Round, misread_of, normalize_format
from commentator.state import ShotRecord
from tests.engine_patch import patch_engine

LEAGUE = League({
    "league_name": "Test League",
    "teams": [
        {"name": "Aces", "players": [{"name": "Mike", "gspro_name": "MikeD", "handicap": 12.0},
                                     {"name": "Sarah", "handicap": 24.0}]},
        {"name": "Duffers", "players": [{"name": "Tony", "handicap": 6.0}, {"name": "Priya", "handicap": 9.0}]},
    ],
    "schedule": [
        {"week": 3, "course": "Wynn", "format": "Alternate", "hole_count": 9, "start_hole": 1,
         "date": "2026-10-06", "end_date": "2099-01-01"},
        {"week": 4, "course": "Pebble Beach", "format": "Best Ball", "hole_count": 9, "start_hole": 1,
         "end_date": "2099-01-01"},
    ],
})

_t = iter(range(1, 10_000))


def rec(player, seq, par, number, before, after, club="7I", round_id=1):
    shot = Shot(ball_speed=100 if club != "PT" else 6, vla=15, hla=0, total_spin=5000, spin_axis=0, carry=150,
                club=club, timestamp=float(next(_t)))
    return ShotRecord(player, shot, f"hole {seq}", Hud(lie=after), [], round_id=round_id, hole_seq=seq, par=par,
                      lie_before=before, shot_number=number)


def test_roster_position_follows_setup_slot_order_not_the_filtered_roster():
    lg = League.load("data/league.example.json")
    a, b = "MikeD", "SarahK"
    # A guest occupies slot 0; GSPro still indexes the league players by their real slots, so the
    # captured slot order must keep MikeD at 1 (not 0 as the filtered 2-player roster would imply).
    r = Round(league=lg, gspro_players=[a, b], course="X", scheduled_format=None,
              slot_names=["Guest", a, b])
    assert r.roster_position(a) == 1 and r.roster_position(b) == 2
    # Without a captured slot order (a tee-time round), it falls back to roster order.
    r2 = Round(league=lg, gspro_players=[a, b], course="X", scheduled_format=None)
    assert r2.roster_position(a) == 0 and r2.roster_position(b) == 1


def test_formats_and_schedule():
    assert normalize_format("Team Sum") == normalize_format("aggregate") == "aggregate"
    assert normalize_format("Alt Shot") == "alternate" and normalize_format("best-ball") == "best_ball"
    assert LEAGUE.schedule_entry("2026-10-06")["course"] == "Wynn"  # date-only fallback
    assert LEAGUE.schedule_entry("2026-10-07") is None
    assert "schedule" not in LEAGUE.prompt_text()


def test_practice_round_doesnt_infer_a_team_format():
    # A lone league player practising (not a league round) is not playing alternate shot: no team
    # format is inferred from the one ball.
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Augusta National", scheduled_format=None,
              holes=9, is_league=False)
    assert r.format is None and not r.format_warning
    assert r.format_facts() == []


def test_a_tournament_round_is_never_called_practice_in_its_facts():
    # Its season history is the non-league rounds (practice and tournament together), but the round
    # itself isn't practice: the tournament prompt forbids saying so, so the facts mustn't either.
    def nine(tournament):
        r = Round(league=LEAGUE, gspro_players=["MikeD"], course="York", scheduled_format=None,
                  holes=9, is_league=False)
        r.is_tournament = tournament
        r.apply_scorecard(Scorecard(holes=list(range(1, 10)), par={k: 4 for k in range(1, 10)},
                                    index={k: k for k in range(1, 10)},
                                    scores={"MIKED": {k: 4 for k in range(1, 10)}, "SCORECARD": {}}))
        return r
    season = {"Mike": {"rounds": 3, "gross_rounds": 3, "avg_gross_to_par": 8.0, "best_gross_to_par": 5}}
    practice, tournament = nine(False), nine(True)
    assert "best practice round" in " ".join(practice.closing_facts([], season))
    closing = " ".join(tournament.closing_facts([], season))
    opening = " ".join(tournament.opening_facts(season, first_up=None, hole=None))
    assert "best non-league round" in closing
    assert "tournament round" in opening
    assert "practice round" not in closing + opening


def test_one_ball_per_team_is_never_taken_for_alternate_shot():
    # Alternate shot is only GSPro's own mode, both partners set up: one profile for a team isn't it.
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Wynn", scheduled_format=None, holes=9)
    assert r.format is None and [s.label for s in r.sides] == ["Mike"] and not r.anonymous_players()
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course=None, scheduled_format="best ball")
    assert r.format == "best_ball" and not r.format_warning
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course=None, scheduled_format="alternate shot")
    assert r.format is None and "both partners" in r.format_warning
    # A scramble played on one GSPro player stays a scramble, still with no names.
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course=None, scheduled_format="scramble")
    assert r.format == "scramble" and r.anonymous_players()


def test_two_balls_per_team_use_the_schedule():
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course=None, scheduled_format="best ball")
    assert r.format == "best_ball" and not r.anonymous_players()
    assert {s.label: s.strokes for s in r.sides} == {"Mike": 5, "Sarah": 9}  # 75% of 6 and 12, .5 rounds up
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course=None, scheduled_format="alternate shot")
    # GSPro's own alternate shot mode: both partners set up on one ball, the HUD naming who's hitting.
    assert r.format == "alternate" and not r.format_warning and not r.anonymous_players()
    assert [s.gspro for s in r.sides] == [["MikeD", "Sarah"]] and r.no_scramble   # GSPro copies the ball


def test_an_alternate_shot_side_is_only_the_partners_set_up_in_gspro():
    # A partner found never there (a misread slot) leaves the other playing his own ball, not the pair's.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course=None, scheduled_format="alternate shot")
    assert r.remove_player("Sarah")
    assert r.sides[0].players == ["Mike"] and r.player_format("MikeD") is None and not r.anonymous_players()
    # A profile named for a team, left alone by GSPro's team colours, is just that profile.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah", "Duffers"], course=None, scheduled_format=None,
              is_league=False)
    assert r.play_alternate([["MikeD", "Sarah"], ["Duffers"]])
    assert r.side_for("Duffers").players == ["Duffers"] and r.player_format("Duffers") is None
    assert not r.anonymous_players()
    # Two players practising alternate shot are each other's partner, league teammates or not.
    r = Round(league=LEAGUE, gspro_players=["Alex", "Jamie"], course=None, scheduled_format="alternate shot",
              is_league=False)
    assert r.format == "alternate" and [s.gspro for s in r.sides] == [["Alex", "Jamie"]]


def _three_hole_round(fmt="best ball"):
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format=fmt, holes=3)
    card = Scorecard(holes=list(range(1, 19)), par={1: 4, 2: 3, 3: 5}, index={1: 5, 2: 9, 3: 1},
                     scores={"MIKED": {1: 4, 2: 5, 3: 5}, "SARAH": {1: 5, 2: 4, 3: 7}, "SCORECARD": {}})
    shots = [
        # Hole 1, par 4: fairway, green in two, two putts.
        rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "green"),
        rec("Mike", 1, 4, 3, "green", "green", "PT"), rec("Mike", 1, 4, 4, "green", None, "PT"),
        # Hole 2, par 3: misses the green, three putts.
        rec("Mike", 2, 3, 1, "tee", "rough"), rec("Mike", 2, 3, 2, "rough", "green"),
        rec("Mike", 2, 3, 3, "green", "green", "PT"), rec("Mike", 2, 3, 4, "green", "green", "PT"),
        rec("Mike", 2, 3, 5, "green", None, "PT"),
        # Hole 3, par 5: wet second shot (a penalty stroke), one putt.
        rec("Mike", 3, 5, 1, "tee", "fairway", "DR"), rec("Mike", 3, 5, 2, "fairway", "water", "3W"),
        rec("Mike", 3, 5, 4, "fairway", "green"), rec("Mike", 3, 5, 5, "green", None, "PT"),
        rec("Mike", 1, 4, 1, "tee", "fairway", "DR", round_id=-1),  # another round: ignored
    ]
    for s in shots:
        s.round_id = r.id if s.round_id == 1 else s.round_id
    return r, card, shots


def test_scorecard_drives_scores_and_stats():
    r, card, shots = _three_hole_round()
    assert r.apply_scorecard(card) and r.complete()
    mike = r.side_for("Mike")
    s = r.side_stats(mike, shots)
    assert (s.gross, s.par, s.scores) == (14, 12, {1: 4, 2: 5, 3: 5})
    assert s.fir == (2, 2) and s.gir == (1, 3)
    # Two greens missed (holes 2, 3); the par-5 third was saved for par (an up-and-down), the par-3
    # second was a three-putt bogey, so one scramble of two. No greenside bunker played this round.
    assert s.scramble == (1, 2) and s.sand == (0, 0)
    assert (s.putts, s.putt_holes, s.one_putts, s.three_putts, s.penalties) == (6, 3, 1, 1, 1)
    assert s.longest_drive == 150


def test_a_best_ball_cards_team_score_row_isnt_a_player():
    from commentator.hud import OcrItem, parse_scorecard

    xs = [300 + 60 * i for i in range(3)]
    items = [OcrItem("HOLE", 100, 10, 20), *(OcrItem(str(10 + i), x, 10, 20) for i, x in enumerate(xs)),
             OcrItem("PAR", 100, 50, 20), *(OcrItem("4", x, 50, 20) for x in xs),
             OcrItem("OZZY", 100, 90, 20), *(OcrItem("5", x, 90, 20) for x in xs),
             OcrItem("KYLE MARTIN", 100, 130, 20), *(OcrItem("4", x, 130, 20) for x in xs),
             OcrItem("TEAM  SCORE", 100, 170, 20), *(OcrItem("4", x, 170, 20) for x in xs)]
    card = parse_scorecard(items)
    assert set(card.scores) == {"OZZY", "KYLE MARTIN"} and card.scores["OZZY"] == {10: 5, 11: 5, 12: 5}


def test_player_stats_computes_the_same_from_one_players_shots():
    # Per-player stats mirror side_stats. Here the card row keys ("MIKED") don't match the shot player
    # ("Mike"), so it falls back to the shot-based score, which equals the card, so the stats match.
    r, card, shots = _three_hole_round()
    s = r.player_stats("Mike", shots)
    assert (s.gross, s.par) == (14, 12)
    assert s.fir == (2, 2) and s.gir == (1, 3)
    assert s.scramble == (1, 2) and s.sand == (0, 0)
    assert r.player_stats("Nobody", shots).holes_scored == 0   # a player with no shots gets nothing


def test_running_to_par_is_our_own_tally_of_finished_holes():
    r, card, shots = _three_hole_round()
    r.par = {1: 4, 2: 3}                  # hole 3's par only on its shot records
    r.set_log_scores("MikeD", {1: 5, 2: 3})
    r.seq = 3
    assert r.running_to_par("MikeD", shots) == 1          # bogey, par, hole 3 still in play
    r.set_log_scores("MikeD", {1: 5, 2: 3, 3: 3})
    assert r.running_to_par("MikeD", shots) == -1         # an eagle on the par 5
    assert r.running_to_par("MikeD") is None              # no par for hole 3: the screen's read stands
    r.set_log_scores("MikeD", {1: 5})
    assert r.running_to_par("MikeD", shots) is None       # hole 2 finished but not scored
    assert r.running_to_par("Nobody", shots) is None


def test_an_unread_tee_lie_falls_back_to_the_next_shot_or_a_penalty():
    # Hole 1's tee lie wasn't read (the HUD moved on): shot 2 played from the rough is a missed fairway.
    r, card, shots = _three_hole_round()
    shots[0].hud.lie, shots[1].lie_before = None, "rough"
    assert r.player_stats("Mike", shots).fir == (1, 2)
    shots[1].lie_before = "fairway"
    assert r.player_stats("Mike", shots).fir == (2, 2)
    # Out of bounds off the tee: no lie, and the next stroke is the third. A miss.
    shots[1].shot_number = 3
    assert r.player_stats("Mike", shots).fir == (1, 2)


def test_player_stats_reads_the_card_so_a_conceded_bogey_is_not_a_save():
    # Par 4 missed into greenside sand, out to 5 ft, tap-in conceded -> a real bogey 5. The conceded
    # putt leaves no shot record, so the shots alone imply a 4 (a false up-and-down). The scorecard has
    # the true 5 keyed by GSPro name, so player_stats scores a miss, not a save.
    r = Round(league=LEAGUE, gspro_players=["Mike"], course="X", scheduled_format=None, holes=1)
    r.par = {1: 4}
    r.card_scores = {"Mike": {1: 5}}
    r.scorecard_seen = True
    shots = [rec("Mike", 1, 4, 1, "tee", "rough", "DR"), rec("Mike", 1, 4, 2, "rough", "sand"),
             rec("Mike", 1, 4, 3, "sand", "green"), rec("Mike", 1, 4, 4, "green", None, "PT")]
    for s in shots:
        s.round_id = r.id
    st = r.player_stats("Mike", shots)
    assert st.scores[1] == 5                            # the card's bogey, not the shots' implied 4
    assert st.gir == (0, 1) and st.scramble == (0, 1)   # a missed green that was NOT saved for par


def test_a_scramble_tee_ball_the_screen_never_read_counts_for_fir_from_the_team_s_second_shot():
    # Both drives' rests went unread (the screen moved to the partner); the team's second stroke was
    # played from the fairway, so the picked drive found it.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="X", scheduled_format="scramble", holes=2)
    r.par = {1: 4, 2: 4}
    shots = [rec("MikeD", 1, 4, 1, "tee", None, "DR"), rec("Sarah", 1, 4, 1, "tee", None, "DR"),
             rec("MikeD", 1, 4, 2, "fairway", "green"),
             rec("MikeD", 2, 4, 1, "tee", None, "DR"), rec("Sarah", 2, 4, 1, "tee", None, "DR"),
             rec("Sarah", 2, 4, 2, "rough", "green")]
    for x in shots:
        x.round_id = r.id
    assert r.side_stats(r.side_for("MikeD"), shots).fir == (1, 2)


def test_a_scramble_fairway_is_the_picked_drive_s_not_the_partner_s():
    # Sarah's drive found the fairway, but the team played MikeD's from the deep rough: no fairway.
    # Before, either drive in the fairway counted, which over-counted a family scramble 3/6 for 2/6.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="X", scheduled_format="scramble", holes=2)
    r.par = {1: 5, 2: 4}
    shots = [rec("MikeD", 1, 5, 1, "tee", "deep rough", "DR"), rec("Sarah", 1, 5, 1, "tee", "fairway", "DR"),
             rec("MikeD", 1, 5, 2, "deep rough", "fairway"),
             # No second-stroke read: drives that disagree say nothing.
             rec("MikeD", 2, 4, 1, "tee", "rough", "DR"), rec("Sarah", 2, 4, 1, "tee", "fairway", "DR")]
    for x in shots:
        x.round_id = r.id
    assert r.side_stats(r.side_for("MikeD"), shots).fir == (0, 1)


def test_a_scramble_counts_the_team_ball_s_putts_once_and_its_sand_saves():
    # Both partners putt every stroke, so the team's putts come from the card, not the putt records;
    # a lifted ball that finished on the green says nothing about the team's.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="X", scheduled_format="scramble", holes=2)
    r.par = {1: 4, 2: 4}

    def picked(x, yes):
        x.picked = yes
        return x

    shots = [rec("MikeD", 1, 4, 1, "tee", "fairway", "DR"), rec("Sarah", 1, 4, 1, "tee", "rough", "DR"),
             picked(rec("MikeD", 1, 4, 2, "fairway", "green", "9I"), True),
             picked(rec("Sarah", 1, 4, 2, "fairway", "rough", "9I"), False),
             rec("MikeD", 1, 4, 3, "green", "green", "PT"), rec("Sarah", 1, 4, 3, "green", "green", "PT"),
             rec("MikeD", 1, 4, 4, "green", None, "PT"),
             rec("MikeD", 2, 4, 1, "tee", "fairway", "DR"), rec("Sarah", 2, 4, 1, "tee", "fairway", "DR"),
             picked(rec("MikeD", 2, 4, 2, "fairway", "sand", "8I"), True),
             picked(rec("Sarah", 2, 4, 2, "fairway", "green", "8I"), False),
             rec("MikeD", 2, 4, 3, "sand", "green", "SW"), rec("Sarah", 2, 4, 3, "sand", "rough", "SW"),
             rec("MikeD", 2, 4, 4, "green", "green", "PT")]
    shots[6].outcome, shots[-1].outcome = "holed", "conceded"
    for x in shots:
        x.round_id = r.id
    st = r.side_stats(r.side_for("MikeD"), shots)
    assert st.scores == {1: 4, 2: 5}
    assert (st.putts, st.putt_holes, st.one_putts) == (4, 2, 0)
    assert st.gir == (1, 2) and st.sand == (0, 1)


def test_a_scramble_putt_count_skips_a_stroke_off_the_green_and_keeps_a_chip_in():
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="X", scheduled_format="scramble", holes=2)
    r.par = {1: 4, 2: 4}
    shots = [rec("MikeD", 1, 4, 1, "tee", "fairway", "DR"), rec("MikeD", 1, 4, 2, "fairway", "green"),
             rec("MikeD", 1, 4, 3, "green", "fringe", "PT"), rec("Sarah", 1, 4, 3, "green", "fringe", "PT"),
             rec("MikeD", 1, 4, 4, "fringe", "green", "PT"), rec("Sarah", 1, 4, 4, "fringe", "green", "PT"),
             rec("MikeD", 1, 4, 5, "green", None, "PT"),
             rec("MikeD", 2, 4, 1, "tee", "fairway", "DR"), rec("MikeD", 2, 4, 2, "fairway", "rough"),
             rec("MikeD", 2, 4, 3, "rough", "green", "SW")]
    shots[6].outcome, shots[-1].outcome = "holed", "holed"
    for x in shots:
        x.round_id = r.id
    st = r.side_stats(r.side_for("MikeD"), shots)
    assert st.scores == {1: 5, 2: 3}
    assert (st.putts, st.putt_holes) == (2, 2)   # the fringe stroke isn't a putt; the chip-in is a 0


def test_player_stats_counts_a_conceded_stiff_as_a_gir():
    # Par 3, tee shot stiff inside the gimme, tap-in conceded (card 2). There's no green-putt record,
    # but the tee shot reached the green in regulation, so it's a GIR hit, not a miss.
    r = Round(league=LEAGUE, gspro_players=["Mike"], course="X", scheduled_format=None, holes=1)
    r.par = {1: 3}
    r.card_scores = {"Mike": {1: 2}}
    r.scorecard_seen = True
    shots = [rec("Mike", 1, 3, 1, "tee", "green", "7I")]   # tee shot to the green, conceded, no putt
    for s in shots:
        s.round_id = r.id
    st = r.player_stats("Mike", shots)
    assert st.scores[1] == 2 and st.gir == (1, 1)


async def test_round_end_records_per_player_stats(tmp_path):
    from commentator.models import RoundEndEvent

    e = _engine(tmp_path)
    e.cfg.commentary.closer = False   # return right after recording, no closer/speech
    r, card, shots = _three_hole_round()
    r.apply_scorecard(card)
    e.round = r
    e.state.shots = shots
    await e.handle_round_end(RoundEndEvent(reason="test"))
    rows = e.store.db.execute("SELECT player, gir_tries, fir_tries, fmt FROM player_rounds").fetchall()
    assert any(row["player"] == "Mike" and row["gir_tries"] == 3 and row["fir_tries"] == 2
               and row["fmt"] == "best_ball" for row in rows)


async def test_a_round_played_to_the_end_takes_layouts_gspro_didnt_log_from_the_course_file(tmp_path, monkeypatch):
    # GSPro 3.59 logs no layout even for a finished round: its hole replays need the course file's.
    import asyncio

    from commentator import course_layout
    from commentator.models import RoundEndEvent

    patch_engine(monkeypatch, "LAYOUT_WAIT_SECONDS", 0.01)
    calls = []
    monkeypatch.setattr(course_layout, "fill_missing", lambda db, dirs, since=None: calls.append(since) or 0)
    e = _engine(tmp_path)
    e.cfg.commentary.closer = False
    r, card, shots = _three_hole_round()
    r.apply_scorecard(card)
    e.round, e.state.shots = r, shots
    await e.handle_round_end(RoundEndEvent(reason="final scorecard"))
    assert calls == []                  # not before GSPro's own can be read
    for _ in range(500):                # a background job: give a slow runner time
        if calls:
            break
        await asyncio.sleep(0.01)
    assert len(calls) == 1 and calls[0] is not None


def test_pins_gspro_logs_are_kept_for_the_hole_replays(tmp_path):
    e = _engine(tmp_path)
    e.gspro.pins.extend([(1.0, 2.0, 3.0), (4.0, 5.0, 6.0)])
    e._check_log_round()
    e.gspro.pins.append((7.0, 8.0, 9.0))
    e._check_log_round()
    rows = e.store.db.execute("SELECT session_id, x, y, z FROM logged_pins ORDER BY id").fetchall()
    assert [tuple(r)[1:] for r in rows] == [(1.0, 2.0, 3.0), (4.0, 5.0, 6.0), (7.0, 8.0, 9.0)]
    assert {r["session_id"] for r in rows} == {e.store.session_id}


def test_side_stats_final_override_sets_the_last_hole_score():
    # The closer is pre-built before the last putt; final_override supplies the hypothetical last-hole
    # score so each branch's whole-round totals are right.
    r, card, shots = _three_hole_round()
    r.apply_scorecard(card)
    mike = r.side_for("Mike")
    base = r.side_stats(mike, shots)
    assert base.scores[3] == 5 and base.gross == 14
    bumped = r.side_stats(mike, shots, final_override=7)
    assert bumped.scores[3] == 7 and bumped.gross == 16  # only the last hole (seq 3) moves
    assert bumped.scores[1] == 4 and bumped.scores[2] == 5
    # The closer is pre-built with the ball on the last green and its putts still to come: the hole's
    # fairway and green are already known, and the branch's score says how many putts. A closer built
    # without them called the second fairway of the round the first.
    early = [x for x in shots if not (x.hole_seq == 3 and x.shot.club == "PT")]
    par_branch = r.side_stats(mike, early, final_override=5)
    assert (par_branch.fir, par_branch.gir, par_branch.scramble) == (base.fir, base.gir, base.scramble)
    assert (par_branch.putts, par_branch.putt_holes, par_branch.one_putts) == (base.putts, base.putt_holes, base.one_putts)
    three_putt = r.side_stats(mike, early, final_override=7)
    assert three_putt.putts == base.putts + 2 and three_putt.three_putts == base.three_putts + 1
    assert three_putt.scramble == (base.scramble[0] - 1, base.scramble[1])   # the par-5 no longer saved
    # Penalties and the longest drive come from full shots already struck on the overridden hole, so
    # they're preserved (the pre-built closer would otherwise under-report both). The fixture's only
    # penalty is on the last hole, so this is exactly the case that was being dropped.
    assert bumped.penalties == base.penalties == 1
    assert bumped.longest_drive == base.longest_drive == 150
    # closing_facts threads the per-side overrides through.
    facts = "\n".join(r.closing_facts(shots, {}, final_overrides={mike.key: 7}))
    assert "gross 16" in facts


def test_side_stats_counts_sand_saves_and_up_and_downs():
    r = Round(league=LEAGUE, gspro_players=["MikeD", "SarahK"], course="X", scheduled_format="best_ball", holes=3)
    mike = r.side_for("MikeD")
    # Hole 1 par 4: fairway, into a greenside bunker, out to the green, one putt -> par, a sand save.
    sand_out = rec("Mike", 1, 4, 3, "sand", "green")
    sand_out.hud.to_pin = "18 yards"            # greenside, not a fairway bunker
    # Hole 3 par 4: tee into a FAIRWAY bunker a long way out -> not a greenside sand save.
    fairway_bunker = rec("Mike", 3, 4, 2, "sand", "green")
    fairway_bunker.hud.to_pin = "95 yards"
    shots = [
        rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "sand"),
        sand_out, rec("Mike", 1, 4, 4, "green", "green", "PT"),
        # Hole 2 par 4: green in regulation, two putts -> a GIR, no scramble/sand chance.
        rec("Mike", 2, 4, 1, "tee", "fairway", "DR"), rec("Mike", 2, 4, 2, "fairway", "green"),
        rec("Mike", 2, 4, 3, "green", "green", "PT"), rec("Mike", 2, 4, 4, "green", "green", "PT"),
        # Hole 3 par 4: drive, fairway bunker, green, two putts -> par but from a fairway bunker.
        rec("Mike", 3, 4, 1, "tee", "fairway", "DR"), fairway_bunker,
        rec("Mike", 3, 4, 3, "green", "green", "PT"), rec("Mike", 3, 4, 4, "green", "green", "PT"),
    ]
    for s in shots:
        s.round_id = r.id
    st = r.side_stats(mike, shots)
    assert st.sand == (1, 1)         # only hole 1's greenside bunker counts; the fairway bunker doesn't
    assert st.scramble[0] == 1       # hole 1 green missed but par saved
    assert st.gir[0] >= 1            # hole 2 (and maybe 3) found the green in regulation


def test_conceded_stiff_counts_as_a_gir():
    # An approach stuffed inside the gimme is auto-conceded with no putt, so there is no 'green' putt
    # record. The putt signal misses it, but the approach SETTLED on the green in regulation (its finish
    # lie), so it's a real GIR - and NOT an up-and-down (the green wasn't missed).
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball", holes=1)
    card = Scorecard(holes=list(range(1, 19)), par={1: 4}, index={1: 5},
                     scores={"MIKED": {1: 3}, "SARAH": {1: 4}, "SCORECARD": {}})
    shots = [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "green", "9I")]
    for s in shots:
        s.round_id = r.id
    r.apply_scorecard(card)
    st = r.side_stats(r.side_for("Mike"), shots)
    assert st.scramble == (0, 0)   # no fabricated up-and-down: the green was hit, not scrambled
    assert st.gir == (1, 1)        # the regulation approach settled on the green -> a GIR


def test_conceded_chip_from_off_the_green_is_a_gir_miss():
    # Missed the green with the approach, then chipped to a conceded gimme (score par). The chip reaches
    # the green but at shot 3 on a par 4 - past regulation - so it's a GIR MISS (an up-and-down), not a
    # GIR, even though a later shot finished on the green.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball", holes=1)
    card = Scorecard(holes=list(range(1, 19)), par={1: 4}, index={1: 5},
                     scores={"MIKED": {1: 4}, "SARAH": {1: 5}, "SCORECARD": {}})
    shots = [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "rough", "9I"),
             rec("Mike", 1, 4, 3, "rough", "green", "SW")]
    for s in shots:
        s.round_id = r.id
    r.apply_scorecard(card)
    st = r.side_stats(r.side_for("Mike"), shots)
    assert st.gir == (0, 1)        # green reached only at shot 3, past regulation -> a miss


def test_an_approach_read_on_the_green_then_chipped_from_off_it_is_a_gir_miss():
    # The approach's rest was read "green", but the next stroke was played from the rough: it wasn't on
    # the green after all (a misread). A chip to a conceded tap-in for par is a scramble, not a GIR.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball", holes=1)
    card = Scorecard(holes=list(range(1, 19)), par={1: 4}, index={1: 5},
                     scores={"MIKED": {1: 4}, "SARAH": {1: 5}, "SCORECARD": {}})
    shots = [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "green", "9I"),
             rec("Mike", 1, 4, 3, "rough", "green", "SW")]
    for i, s in enumerate(shots):
        s.round_id, s.shot.timestamp = r.id, float(i)
    r.apply_scorecard(card)
    st = r.side_stats(r.side_for("Mike"), shots)
    assert st.gir == (0, 1) and st.scramble == (1, 1)


def test_missed_green_saved_with_a_fringe_putt_is_a_scramble():
    # PGA scrambling: every missed green is a chance, whatever the next stroke. Approach to the fringe,
    # putter from there (not a putt: it's off the green), one putt for par -> a scramble made.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball", holes=1)
    card = Scorecard(holes=list(range(1, 19)), par={1: 4}, index={1: 5},
                     scores={"MIKED": {1: 4}, "SARAH": {1: 5}, "SCORECARD": {}})
    shots = [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "fringe", "9I"),
             rec("Mike", 1, 4, 3, "fringe", "green", "PT"), rec("Mike", 1, 4, 4, "green", "green", "PT")]
    for s in shots:
        s.round_id = r.id
    r.apply_scorecard(card)
    st = r.side_stats(r.side_for("Mike"), shots)
    assert st.gir == (0, 1) and st.scramble == (1, 1) and st.putts == 1


def test_fringe_putt_to_a_conceded_tap_in_in_regulation_is_a_gir():
    # GIR goes by the lie: on a par 5 the approach stops on the fringe, the third stroke is a putter
    # from there that finishes inside the gimme circle, and the tap-in is conceded (no record). On in 3
    # -> a GIR, not a scramble.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball", holes=1)
    card = Scorecard(holes=list(range(1, 19)), par={1: 5}, index={1: 5},
                     scores={"MIKED": {1: 4}, "SARAH": {1: 5}, "SCORECARD": {}})
    shots = [rec("Mike", 1, 5, 1, "tee", "fairway", "DR"), rec("Mike", 1, 5, 2, "fairway", "fringe", "3W"),
             rec("Mike", 1, 5, 3, "fringe", "fringe", "PT")]
    shots[-1].outcome = "conceded"   # inside the gimme circle; the HUD still read the fringe
    for s in shots:
        s.round_id = r.id
    r.apply_scorecard(card)
    st = r.side_stats(r.side_for("Mike"), shots)
    assert st.gir == (1, 1) and st.scramble == (0, 0)
    assert r.side_stats(r.side_for("Mike"), shots, final_override=4).gir == (1, 1)


def test_sand_save_is_up_and_down_from_the_bunker_whatever_the_score():
    # PGA: a greenside bunker, then holed in two strokes or fewer counting the bunker shot.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball", holes=3)
    bogey = rec("Mike", 1, 4, 4, "sand", "green", "SW")       # 4th from the bunker, one putt: bogey, saved
    par5 = rec("Mike", 2, 5, 2, "sand", "green", "SW")        # 2nd from the bunker, three to finish: par, not saved
    long = rec("Mike", 3, 4, 3, "sand", "rough", "SW")        # out long, then chipped in: saved
    for b in (bogey, par5, long):
        b.hud.to_pin = "15 yards"
    card = Scorecard(holes=list(range(1, 19)), par={1: 4, 2: 5, 3: 4}, index={1: 5, 2: 9, 3: 1},
                     scores={"MIKED": {1: 5, 2: 5, 3: 4}, "SARAH": {1: 5, 2: 6, 3: 5}, "SCORECARD": {}})
    shots = [
        rec("Mike", 1, 4, 1, "tee", "rough", "DR"), rec("Mike", 1, 4, 2, "rough", "rough", "7I"),
        rec("Mike", 1, 4, 3, "rough", "sand", "SW"), bogey, rec("Mike", 1, 4, 5, "green", "green", "PT"),
        rec("Mike", 2, 5, 1, "tee", "fairway", "DR"), par5, rec("Mike", 2, 5, 3, "green", "green", "PT"),
        rec("Mike", 2, 5, 4, "green", "green", "PT"), rec("Mike", 2, 5, 5, "green", "green", "PT"),
        rec("Mike", 3, 4, 1, "tee", "fairway", "DR"), rec("Mike", 3, 4, 2, "fairway", "sand", "9I"), long,
        rec("Mike", 3, 4, 4, "rough", None, "LW"),
    ]
    for s in shots:
        s.round_id = r.id
    r.apply_scorecard(card)
    assert r.side_stats(r.side_for("Mike"), shots).sand == (2, 3)


def test_holed_recovery_counts_as_a_scramble_and_sand_save():
    # The asymmetry fix: an up-and-down HOLED from the bunker leaves no putt record, but must still
    # count - and as a success - or the rate skews low by dropping only the successes (misses always
    # putt out). Keyed off the recovery shot, not a putt.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball", holes=3)
    holed = rec("Mike", 1, 4, 3, "sand", None, "SW")        # holed out of the bunker for par, no putt
    holed.hud.to_pin = "15 yards"
    missed = rec("Mike", 2, 4, 3, "sand", "green", "SW")     # out to the green, two putts, bogey
    missed.hud.to_pin = "15 yards"
    far_bunker = rec("Mike", 3, 4, 3, "sand", "green", "SW")  # a recovery, but a FAIRWAY bunker (90 yd)
    far_bunker.hud.to_pin = "90 yards"
    card = Scorecard(holes=list(range(1, 19)), par={1: 4, 2: 4, 3: 4}, index={1: 5, 2: 9, 3: 1},
                     scores={"MIKED": {1: 4, 2: 5, 3: 4}, "SARAH": {1: 5, 2: 6, 3: 5}, "SCORECARD": {}})
    shots = [
        rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "sand"), holed,
        rec("Mike", 2, 4, 1, "tee", "fairway", "DR"), rec("Mike", 2, 4, 2, "fairway", "sand"), missed,
        rec("Mike", 2, 4, 4, "green", "green", "PT"), rec("Mike", 2, 4, 5, "green", "green", "PT"),
        rec("Mike", 3, 4, 1, "tee", "fairway", "DR"), rec("Mike", 3, 4, 2, "fairway", "sand"),
        far_bunker, rec("Mike", 3, 4, 4, "green", "green", "PT"),
    ]
    for s in shots:
        s.round_id = r.id
    r.apply_scorecard(card)
    st = r.side_stats(r.side_for("Mike"), shots)
    # Hole 1 saved (holed), hole 2 missed, hole 3 saved - all three are recoveries so all are scramble
    # chances. Only holes 1-2 are greenside bunkers; hole 3's 90-yd fairway bunker is a scramble but
    # not a sand save (the greenside <=30 yd gate, exercised here independent of shot number).
    assert st.scramble == (2, 3) and st.sand == (1, 2)
    # Both reach the closer, so a round saved out of the sand can be talked about as one.
    facts = "\n".join(r.closing_facts(shots, {}))
    assert "Mike got up and down 2 of 3 times after missing the green." in facts
    assert "Mike got up and down from a greenside bunker 1 of 2 times." in facts


def test_a_sand_save_on_a_bogey_hole_is_not_called_a_par_save():
    # A sand save is two strokes from a greenside bunker whatever the score, so a card that reads
    # bogey can still hold one. Calling the stat "saved par" handed the booth a number it could say
    # out loud as something that never happened.
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Wynn", scheduled_format="best ball", holes=1)
    splash = rec("Mike", 1, 4, 4, "sand", "green", "SW")
    splash.hud.to_pin = "15 yards"
    card = Scorecard(holes=list(range(1, 19)), par={1: 4}, index={1: 5},
                     scores={"MIKED": {1: 5}, "SCORECARD": {}})
    shots = [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "rough", "7I"),
             rec("Mike", 1, 4, 3, "rough", "sand", "LW"), splash,
             rec("Mike", 1, 4, 5, "green", None, "PT")]
    for s in shots:
        s.round_id = r.id
    r.apply_scorecard(card)
    assert r.side_stats(r.side_for("Mike"), shots).sand == (1, 1)
    facts = "\n".join(r.closing_facts(shots, {}))
    assert "got up and down from a greenside bunker 1 of 1 times." in facts
    assert "saved par" not in facts


def test_closing_facts_trace_the_score_against_par_hole_by_hole():
    # Given only the final -2, the closer said the player "never left red figures", though he was
    # back to even par midway. The path, as runs, makes that checkable.
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Wynn", scheduled_format="best ball", holes=5)
    card = Scorecard(holes=list(range(1, 19)), par={1: 4, 2: 4, 3: 4, 4: 4, 5: 4}, index={q: q for q in range(1, 6)},
                     scores={"MIKED": {1: 4, 2: 3, 3: 3, 4: 5, 5: 3}, "SCORECARD": {}})
    r.apply_scorecard(card)
    facts = "\n".join(r.closing_facts([], {}))
    assert ("Mike's score against par as the round went: even par after hole 1; 1 under par after hole 2; "
            "2 under par after hole 3; 1 under par after hole 4; 2 under par after hole 5.") in facts

    card.scores["MIKED"] = {1: 3, 2: 4, 3: 4, 4: 4, 5: 5}
    r.apply_scorecard(card)
    facts = "\n".join(r.closing_facts([], {}))
    assert "1 under par after holes 1 to 4; even par after hole 5." in facts


def test_closing_facts_judge_net_and_team_best_ball():
    r, card, shots = _three_hole_round()
    r.apply_scorecard(card)
    facts = "\n".join(r.closing_facts(shots, {"Mike": {"rounds": 2, "net_rounds": 2, "avg_net_to_par": 3.0, "best_net_to_par": -1}}))
    # 3 holes: Mike's 12 index is 2 course strokes, 85% of that rounds to 2.
    assert "Mike: gross 14 over 3 holes (2 over par, par 12); with 2 handicap strokes that's a net 12, net even par." in facts
    assert "Mike hit 2 of 2 fairways" in facts and "1 of 3 greens in regulation" in facts
    # Two greens missed, one saved: the closer can now talk about scrambling, not just ball-striking.
    assert "Mike got up and down 1 of 2 times after missing the green." in facts
    assert "one three-putt and one one-putt" in facts and "1 penalty stroke" in facts
    assert "1 double bogey (hole 2)" in facts
    # A game shorter than nine holes isn't measured against the season's per-nine rounds.
    assert "earlier league rounds" not in facts and "best net league round" not in facts
    # Best ball net: strokes fall on the hardest holes; hole 3 is index 1.
    assert "Team Aces (best ball): net" in facts


def test_scorecard_corrects_an_assumed_back_nine_start():
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course=None, scheduled_format=None)
    assert r.start_hole == 1 and r.start_hole_assumed
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MIKED": {10: 4, 11: 5}}))
    assert r.start_hole == 10 and r.card_scores["MikeD"] == {1: 4, 2: 5}


def test_grounding_bans_partner_names_and_round_mode_skips_lie_checks():
    facts = "Aces: gross 44.\nAces hit 3 of 6 fairways."
    ban = [(["mike", "miked"], ["sarah"]), (["sarah"], ["mike", "miked"])]
    assert not check_line("Mike pured that one.", facts, "", banned_names=ban).ok
    assert check_line("The Aces will take that.", facts, "", banned_names=ban).ok
    assert check_line("Sarah and Mike are rolling.", facts, "", banned_names=ban).ok
    assert check_line("They found the fairway three times and it never mattered.", facts, "", mode="round").ok
    assert not check_line("A birdie on the last saved them.", facts, "", mode="round").ok


def test_parse_others_reads_rows_with_distances_only():
    items = [OcrItem("Wes", 113, 42, 47), OcrItem("400.3yds", 329, 42, 41), OcrItem(" 8.0yds", 472, 42, 39),
             OcrItem("E", 622, 40, 37), OcrItem("212.5", 100, 300, 40), OcrItem("CARRY (game)", 100, 340, 20)]
    assert parse_others(items) == [OtherPlayer("Wes", "400.3 yards", "E")]
    # A name that is (or holds) a lie word is still a name on a one-line row.
    for name in ("Green", "Alex Green"):
        row = [OcrItem(name, 113, 42, 47), OcrItem("400.3yds", 329, 42, 41), OcrItem("E", 622, 40, 37)]
        assert parse_others(row) == [OtherPlayer(name, "400.3 yards", "E")]


def test_parse_others_doesnt_take_the_hole_result_banner_for_a_player():
    # 4K at the hole's end: the result banner's word read on the board's distance line.
    for word in ("Par", "Birdie"):
        items = [OcrItem("Derek", 114, 43, 52), OcrItem("+2", 594, 70, 87), OcrItem("0ft2", 130, 94, 49),
                 OcrItem("▲ Oft 4", 260, 92, 42), OcrItem(word, 393, 95, 44)]
        assert parse_others(items) == [OtherPlayer("Derek", "0 feet 2 inches", "+2")]
    # A player called that is still one, on one line or over a distance line.
    row = [OcrItem("Ace", 113, 42, 47), OcrItem("400.3yds", 329, 42, 41), OcrItem("E", 622, 40, 37)]
    assert parse_others(row) == [OtherPlayer("Ace", "400.3 yards", "E")]
    two = [OcrItem("Par", 60, 300, 20), OcrItem("E", 200, 300, 20), OcrItem("391.5yd", 60, 325, 16),
           OcrItem("Fairway", 160, 325, 16)]
    assert parse_others(two) == [OtherPlayer("Par", "391.5 yards", "E")]


def test_parse_others_drops_a_lie_cell_with_a_stray_mark():
    # GSPro 4.0: the distance line's lie OCR'd as "; Tee" became a phantom player.
    items = [OcrItem("Corey", 60, 300, 20), OcrItem("E", 200, 300, 20), OcrItem("391.5yd", 60, 325, 16),
             OcrItem("; Tee", 160, 325, 16)]
    assert parse_others(items) == [OtherPlayer("Corey", "391.5 yards", "E")]
    row = [OcrItem("; Wes", 113, 42, 47), OcrItem("400.3yds", 329, 42, 41), OcrItem("E", 622, 40, 37)]
    assert parse_others(row) == [OtherPlayer("Wes", "400.3 yards", "E")]


def test_the_player_box_lie_beats_the_minimap(monkeypatch):
    # 4.0/3.59 write the lie in the player box ("Deep" for deep rough): it wins over the minimap's.
    from commentator.config import ScreenConfig
    from commentator.screen import Screen

    s = Screen(ScreenConfig())
    boxes = {"player_box": [OcrItem("Josh", 20, 10, 12, 5), OcrItem("E", 60, 10, 12, 55),
                            OcrItem("165.7yd", 120, 10, 12, 100), OcrItem("7ft 0", 180, 10, 12, 160),
                            OcrItem("Deep", 230, 10, 12, 215), OcrItem("1 234", 280, 10, 12, 260)],
             "lie": [OcrItem("Rough", 50, 10, 12, 30)]}
    monkeypatch.setattr(Screen, "ocr_items", lambda self, img: boxes[img.info["name"]])
    from PIL import Image

    def crop(name):
        img = Image.new("RGB", (300, 20))
        img.info["name"] = name
        return img
    hud = s.read_hud(["player_box", "lie"], crops={"player_box": crop("player_box"), "lie": crop("lie")},
                     other_side=False)
    assert hud.box_lie == "deep rough" and hud.lie == "deep rough"
    boxes["player_box"] = boxes["player_box"][:4]   # 3.1: no lie in the box, the minimap's stands
    hud = s.read_hud(["player_box", "lie"], crops={"player_box": crop("player_box"), "lie": crop("lie")},
                     other_side=False)
    assert hud.box_lie is None and hud.lie == "rough"


def test_parse_others_reads_3_59_two_line_rows():
    # 3.59 puts the name and score on one line and the distance (and lie) on the next.
    items = [OcrItem("Corey", 60, 300, 20), OcrItem("E", 200, 300, 20), OcrItem("19.6 yds", 60, 325, 16),
             OcrItem("Fairway", 160, 325, 16), OcrItem("Josh", 60, 360, 20), OcrItem("E", 200, 360, 20),
             OcrItem("5ft 5", 60, 385, 16), OcrItem("Oft 0", 160, 385, 16)]
    assert parse_others(items) == [OtherPlayer("Corey", "19.6 yards", "E"), OtherPlayer("Josh", "5 feet 5 inches", "E")]


def test_scorecard_ocr_on_real_frame():
    pytest.importorskip("rapidocr")
    frame = Path("data/screens/mgq_scorecard_after_h9_t0269.png")
    if not frame.exists():
        pytest.skip("GSPro frames not downloaded")
    from PIL import Image

    from commentator.config import ScreenConfig
    from commentator.screen import Screen

    hud = Screen(ScreenConfig()).read_hud(["scorecard_title", "scorecard"], Image.open(frame).convert("RGB"))
    assert hud.scorecard_open
    card = hud.scorecard
    assert card.holes == list(range(1, 19)) and card.par[3] == 5 and card.index[11] == 1
    # The player's name is under a camera inset in this video; the scores still line up.
    assert card.scores["ST"] == {1: 4, 2: 5, 3: 5, 4: 3, 5: 4, 6: 4, 7: 3, 8: 5, 9: 4}


def _engine(tmp_path):
    from commentator.sources.replay import ReplaySource
    from commentator.speech import SpeechQueue
    from commentator.tts.console_tts import ConsoleTTS
    from tests.test_core import FakeLLM

    cfg = Config(log_dir=str(tmp_path))
    cfg.commentary.preround = True  # the setup watch's early opener
    llm = FakeLLM(cfg.llm.live)
    return Engine(cfg=cfg, league=LEAGUE, source=ReplaySource("data/sample_shots.jsonl"), live_llm=llm,
                  segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0))


def test_contrast_fact_league_vs_practice(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot

    e = _engine(tmp_path)

    def putt(who, made, league):
        e.store.record_shot(player=who, hole="hole 1 par 4", shot=Shot(club="PT"),
                            before=Hud(lie="green", to_pin="8 feet", shot_number=2), after=Hud(lie="green"),
                            tags=[], carry_game_yards=None, total_yards=None, offline_yards=None, course="X",
                            to_pin_yards=8 / 3.0, gimme_yards=1.3, fmt="best_ball", attributed=True,
                            outcome="holed" if made else "missed", is_league=league)

    # League 8/10 (80%) vs practice 2/10 (20%): a 60-point gap, past the 20-point margin, 10 each clears
    # the 10-attempt gate (large enough that one putt can't manufacture the contrast).
    for m in [True] * 8 + [False] * 2:
        putt("Toby", m, league=True)
    for m in [True] * 2 + [False] * 8:
        putt("Toby", m, league=False)
    hud = Hud(lie="green", to_pin="8 feet", shot_number=2)
    out = e._contrast_facts("Toby", True, hud)
    assert len(out) == 1 and "league" in out[0] and "practice" in out[0]

    # A fresh player with thin slices (6 each, below the 10 gate) -> no contrast, even if they differ.
    for m in [True] * 5 + [False]:
        putt("Dana", m, league=True)
    for m in [True] + [False] * 5:
        putt("Dana", m, league=False)
    assert e._contrast_facts("Dana", True, hud) == []


def test_round_start_needs_everyone_on_the_first_tee(tmp_path):
    e = _engine(tmp_path)
    tee = Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1, score_to_par="E", to_pin="400.3 yards",
              others=[OtherPlayer("Sarah", "400.3 yards", "E")])
    assert e._is_round_start(tee)
    assert not e._is_round_start(Hud(**{**tee.__dict__, "shot_number": 2}))
    # Distance isn't checked (GSPro's elevation readout bleeds into the others region and misreads
    # it); the score is: an other who is level is fine, an other with a score has already played.
    assert e._is_round_start(Hud(**{**tee.__dict__, "others": [OtherPlayer("Sarah", "8.0 yards", "E")]}))
    assert not e._is_round_start(Hud(**{**tee.__dict__, "others": [OtherPlayer("Sarah", "300.0 yards", "+1")]}))
    # The back nine starts a round as well as the front; the hole number isn't consulted.
    e.hole_number = 10
    assert e._is_round_start(tee)
    # Shots recorded earlier today don't block a fresh tee: restarting the booth still opens.
    e.current_course = "Wynn"
    e.store.db.execute("INSERT INTO shots (session_id, ts, course, is_putt) VALUES (?, 0, 'Wynn', 0)", (e.store.session_id,))
    assert e._is_round_start(tee)
    # But a just-read scorecard with holes played means the booth started mid-round: no opener.
    import time as _t
    e._holes_played, e._holes_played_at = 3, _t.monotonic()
    assert not e._is_round_start(tee)


WYNN_CSV = "\n".join([
    "CourseName\tWynn Golf Club\t",
    "CourseLocation\tLas Vegas, NV\t",
    "Altitude(m)(ft)\t2080\t6824.064\t",
    "HOLE \t 1 \t 2 \t 3 \t 4 \t 5 \t 6 \t 7 \t 8 \t 9 \t OUT \t \t 10 \t 11 \t 12 \t 13 \t 14 \t 15 \t 16 \t 17 \t 18 \t IN \t TOTAL\t",
    "Par \t4\t3\t5\t4\t3\t4\t3\t5\t4\t35\t\t3\t5\t3\t5\t4\t4\t4\t4\t3\t35\t70\t",
    "Index \t13\t11\t1\t5\t17\t9\t15\t7\t3\t\t\t10\t2\t16\t12\t6\t18\t4\t14\t8\t",
    "Black\t393\t176\t471\t384\t134\t343\t144\t490\t424\t2959.0\t\t213\t540\t191\t476\t404\t329\t444\t361\t228\t0.0\t6145\t",
])


def test_course_card_reads_par_and_index_from_gspro_files(tmp_path):
    from commentator import course_card

    folder = tmp_path / "wynn_gsp"
    folder.mkdir()
    (folder / "wynn_gsp.unity3d.csv").write_text(WYNN_CSV, encoding="utf-8")
    card = course_card.load(tmp_path, "Wynn Golf Club")
    assert card and card.name == "Wynn Golf Club"
    assert sum(card.par.values()) == 70 and card.par[3] == 5 and card.par[18] == 3
    assert card.index[3] == 1 and card.index[12] == 16 and len(card.index) == 18
    assert card.altitude_ft == 2080 and card.yards["Black"][9] == 464   # the CSV's 424 is metres
    # A name that matches nothing in the directory gives nothing, not a wrong course.
    assert course_card.load(tmp_path, "Pebble Beach") is None


def test_course_card_reads_each_tee_boxs_whole_length_from_the_course_file(tmp_path):
    import json

    from commentator import course_card
    from commentator.store import Store

    folder = tmp_path / "wynn_gsp"
    folder.mkdir()
    (folder / "wynn_gsp.unity3d.csv").write_text(WYNN_CSV, encoding="utf-8")

    def tee(box, metres, on=True):
        return {"TeeType": box, "Enabled": on, "Distance": metres}
    holes = [{"HoleNumber": h, "Enabled": True, "Tees": [tee("Blue", 320), tee("Red", 250), tee("AimPoint1", 99),
                                                         tee("White", 300 if h < 3 else 0)]} for h in (1, 2, 3)]
    holes.append({"HoleNumber": 4, "Enabled": False, "Tees": [tee("Blue", 999), tee("White", 999)]})
    holes[2]["Tees"][1]["Enabled"] = False   # no Red box on hole 3
    (folder / "wynn_gsp.gkd").write_text(json.dumps({"Holes": holes}), encoding="utf-8")
    (folder / "par3.gkd").write_text(json.dumps({"Holes": holes[:1]}), encoding="utf-8")   # its par-3 course
    card = course_card.load(tmp_path, "Wynn Golf Club")
    # Metres to yards, over the course's own holes; a box missing one isn't the course's length.
    assert card.lengths == {"Blue": (1050, 3)}

    store = Store(None)
    store.db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes) VALUES (1, 1, '2026-10-01', 'Wynn Golf Club', 'Ann', 18)")
    store.record_course_tees("Wynn Golf Club", card)
    assert [tuple(r) for r in store.db.execute("SELECT tee, yards, holes FROM tee_lengths")] == [("Blue", 1050, 3)]
    # A course kept before lengths were is filled again by the startup backfill.
    assert store.courses_without_tees() == []
    store.db.execute("DELETE FROM tee_lengths")
    assert store.courses_without_tees() == ["Wynn Golf Club"]
    # One whose file has no box on every hole isn't read again at each start.
    card.lengths = {}
    store.record_course_tees("Wynn Golf Club", card)
    assert store.courses_without_tees() == []


def test_a_season_kept_with_metre_tee_yardages_has_them_made_yards_once(tmp_path):
    import json

    from commentator.store import Store

    path = str(tmp_path / "season.db")
    st = Store(path)
    st.db.execute("INSERT INTO course_tees (course, tee, yards) VALUES ('Wynn Golf Club', 'Black', '{\"9\": 424}')")
    st.db.execute("INSERT INTO tee_lengths VALUES ('Wynn Golf Club', 'Black', 6721, 18)")
    st.db.execute("PRAGMA user_version = 0")   # as kept before
    st.db.commit()
    st.db.close()
    st = Store(path, new_session=False)
    assert json.loads(st.db.execute("SELECT yards FROM course_tees").fetchone()[0]) == {"9": 464}
    # Its lengths go, so the startup backfill reads the course again.
    assert st.db.execute("SELECT count(*) FROM tee_lengths").fetchone()[0] == 0
    st.db.execute("INSERT INTO tee_lengths VALUES ('Wynn Golf Club', 'Black', 6721, 18)")
    st.db.commit()
    st.db.close()
    # Once.
    st = Store(path, new_session=False)
    assert json.loads(st.db.execute("SELECT yards FROM course_tees").fetchone()[0]) == {"9": 464}
    assert st.db.execute("SELECT count(*) FROM tee_lengths").fetchone()[0] == 1


def test_a_driver_recorded_off_the_deck_becomes_a_three_wood_once(tmp_path):
    from commentator.store import Store

    path = str(tmp_path / "season.db")
    st = Store(path)
    for n, (num, lie) in enumerate([(1, "tee"), (3, "tee"), (2, "fairway"), (None, "rough"), (None, None)]):
        st.db.execute("INSERT INTO shots (session_id, ts, shot_number, club, is_putt, lie_before) VALUES (?, ?, ?, 'DR', 0, ?)",
                      (st.session_id, n, num, lie))
    st.db.execute("PRAGMA user_version = 1")   # as kept before
    st.db.commit()
    st.db.close()
    st = Store(path, new_session=False)
    assert [r[0] for r in st.db.execute("SELECT club FROM shots ORDER BY ts")] == ["DR", "DR", "3W", "3W", "DR"]


def test_alternate_shot_finishes_kept_as_the_holes_end_are_repaired_once(tmp_path):
    import json
    from commentator.store import Store

    path = str(tmp_path / "season.db")
    st = Store(path)
    rows = [  # (ts, player, hole, shot_number, is_putt, to_pin, finish, outcome)
        (1, "Pat", "Hole 3", 2, 0, 166.0, 1.33, None),    # approach kept as the gimme radius
        (2, "Kim", "Hole 3", 2, 0, 150.0, 0.0, None),     # the other team's approach
        (3, "Lee", "Hole 3", 3, 1, 10.0, None, None),     # ... their putt: not Pat's team's ball
        (4, "Sam", "Hole 3", 3, 1, 7.7, 0.0, "gimme"),    # Sam's conceded putt's own row
        (5, "Sam", "Hole 3", 3, 1, 7.7, None, None),      # Sam's putt
        (6, "Pat", "Hole 4", 1, 0, 400.0, 0.0, "holed"),  # an ace keeps its 0
        (7, "Sam", "Hole 5", 2, 0, 120.0, 0.0, None),     # nothing played after it this round: left alone
        (200, "Pat", "Hole 5", 3, 1, 9.0, None, None),    # the next round's Hole 5
    ]
    for ts, who, hole, num, putt, pin, fin, out in rows:
        st.db.execute("INSERT INTO shots (session_id, ts, player, hole, shot_number, is_putt, to_pin_yards, "
                      "finish_yards, outcome, fmt, mulligan) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'alternate', 0)",
                      (st.session_id, ts, who, hole, num, putt, pin, fin, out))
    for ended, team in ((10, ["Pat", "Sam"]), (10.4, ["Kim", "Lee"]), (300, ["Pat", "Sam"])):
        st.db.execute("INSERT INTO rounds (session_id, ended_at, date, format, side, holes, players) "
                      "VALUES (?, ?, '2026-11-08', 'alternate', 'x', 9, ?)", (st.session_id, ended, json.dumps(team)))
    st.db.execute("PRAGMA user_version = 2")   # as kept before
    st.db.commit()
    st.db.close()
    st = Store(path, new_session=False)
    got = [r[0] for r in st.db.execute("SELECT finish_yards FROM shots ORDER BY ts")]
    assert got == [7.7, 10.0, None, 0.0, None, 0.0, 0.0, None]


def test_mid_hole_strokes_misread_as_shot_one_are_renumbered_and_their_phantom_penalty_dropped(tmp_path):
    import json
    from commentator.store import Store

    path = str(tmp_path / "season.db")
    st = Store(path)
    h2, h3 = "Hole 2, par 4, 361 yards", "Hole 3, par 3, 150 yards"
    h4, h5, h6 = "Hole 4, par 4, 400 yards", "Hole 5, par 4, 400 yards", "Hole 6, par 4, 400 yards"
    rows = [  # (ts, player, hole, shot_number, lie_before, lie_after, to_pin, mulligan)
        (1, "Dan", h2, 1, "tee", "fairway", 361.0, 0),
        (2, "Dan", h2, 2, "fairway", "fairway", 120.0, 0),
        (3, "Dan", h2, 1, "tee", "green", 19.6, 0),       # the misread third
        (4, "Dan", h2, 4, "green", "holed", 5.0, 0),
        (5, "Dan", h3, 1, "tee", "green", 150.0, 0),
        (6, "Dan", h3, 2, "green", "green", 30.0, 0),
        (7, "Dan", h3, 1, "tee", "green", 148.0, 0),      # a restart from the tee: left alone
        (8, "Dan", h4, 1, "tee", "fairway", 400.0, 0),
        (9, "Dan", h4, 2, "fairway", "water", 150.0, 0),
        (10, "Dan", h4, 1, "tee", "green", 30.0, 0),      # the misread fourth, after a drop
        (11, "Dan", h4, 5, "green", "holed", 3.0, 0),
        (12, "Dan", h5, 1, "tee", "fairway", 400.0, 0),
        (13, "Dan", h5, 2, "fairway", "water", 150.0, 0),
        (14, "Dan", h5, 1, "tee", "green", 30.0, 0),      # third or fourth: nothing after says, so left alone
        (15, "Dan", h6, 1, "tee", "fairway", 400.0, 0),
        (16, "Dan", h6, 2, "fairway", "water", 150.0, 0),
        (17, "Dan", h6, 1, "tee", "water", 30.0, 0),      # wet after a drop: the next stroke can't say, so alone
        (18, "Dan", h6, 6, "green", "holed", 3.0, 0),
    ]
    for ts, who, hole, num, lb, la, pin, mull in rows:
        st.db.execute("INSERT INTO shots (session_id, ts, player, course, hole, shot_number, is_putt, lie_before, "
                      "lie_after, to_pin_yards, mulligan) VALUES (?, ?, ?, 'Sand Valley', ?, ?, 0, ?, ?, ?, ?)",
                      (st.session_id, ts, who, hole, num, lb, la, pin, mull))
    st.db.execute("INSERT INTO rounds (session_id, ended_at, date, format, side, holes, players, course, penalties) "
                  "VALUES (?, 20, '2026-11-10', 'stroke', 'Dan', 18, ?, 'SAND VALLEY', 3)",
                  (st.session_id, json.dumps(["Dan"])))
    st.db.execute("PRAGMA user_version = 3")   # as kept before
    st.db.commit()
    st.db.close()
    st = Store(path, new_session=False)
    got = [tuple(r) for r in st.db.execute("SELECT shot_number, lie_before FROM shots ORDER BY ts")]
    assert got == [(1, "tee"), (2, "fairway"), (3, "fairway"), (4, "green"), (1, "tee"), (2, "green"), (1, "tee"),
                   (1, "tee"), (2, "fairway"), (4, None), (5, "green"), (1, "tee"), (2, "fairway"), (1, "tee"),
                   (1, "tee"), (2, "fairway"), (1, "tee"), (6, "green")]
    # The drop's penalty stays; the misreads' phantoms go.
    assert st.db.execute("SELECT penalties FROM rounds").fetchone()[0] == 1


def test_full_shots_saved_finishing_on_the_tee_take_the_next_strokes_lie(tmp_path):
    from commentator.store import Store

    # Bethpage, 11-11: Corey's 275-yard opening drive, the team's pick, kept the lie it was hit from.
    path = str(tmp_path / "season.db")
    st = Store(path)
    h1, h2, h3 = "Hole 1, par 4, 426 yards", "Hole 2, par 4, 389 yards", "Hole 3, par 4, 400 yards"
    rows = [  # (ts, player, hole, shot_number, lie_before, lie_after, total, fmt, picked, mulligan)
        (1, "Josh", h1, 1, "tee", "rough", 250.0, "scramble", 0, 0),
        (2, "Corey", h1, 1, "tee", "tee", 275.5, "scramble", 1, 0),     # the pick: the team's next lie
        (3, "Josh", h1, 2, "fairway", "green", 140.0, "scramble", 1, 0),
        (3.5, "Corey", h1, 2, "fairway", "green", 150.0, "scramble", 0, 0),
        (4, "Josh", h2, 1, "tee", "tee", 230.0, "scramble", 0, 0),      # not picked: its rest never played,
        (5, "Corey", h2, 1, "tee", "fairway", 260.0, "scramble", 1, 0),
        (6, "Josh", h2, 2, "fairway", "green", 120.0, "scramble", 1, 0),  # though he plays on next
        (7, "Dan", h1, 1, "tee", "tee", 240.0, None, None, 1),          # a mulligan: hit again
        (8, "Dan", h1, 1, "tee", "tee", 3.0, None, None, 0),            # a whiff
        (9, "Dan", h1, 2, "tee", "tee", 230.0, None, None, 0),          # hit again from there: so alone
        (10, "Dan", h1, 3, "tee", "fairway", 230.0, None, None, 0),
        (11, "Josh", h3, 1, "tee", "tee", 250.0, "scramble", 1, 0),     # another team's next comes first
        (12, "Kyle", h3, 2, "sand", "green", 90.0, "scramble", 1, 0),
        (13, "Corey", h3, 2, "fairway", "green", 120.0, "scramble", 1, 0),
        (14, "Josh", h2, 1, "tee", "tee", 250.0, "scramble", 1, 0),     # a penalty: only Kyle plays a 2nd
        (15, "Kyle", h2, 2, "sand", "green", 90.0, "scramble", 1, 0),
        (16, "Josh", h2, 3, "rough", "green", 90.0, "scramble", 1, 0),
        (17, "Josh", h3, 1, "tee", "tee", 250.0, "scramble", 1, 0),     # the hole started over: alone
        (18, "Josh", h3, 1, "tee", "rough", 250.0, "scramble", 1, 0),
        (19, "Josh", h3, 2, "rough", "green", 90.0, "scramble", 1, 0),
    ]
    for ts, who, hole, num, lb, la, total, fmt, picked, mull in rows:
        st.db.execute("INSERT INTO shots (session_id, ts, player, course, hole, shot_number, is_putt, lie_before, "
                      "lie_after, total_yards, fmt, picked, mulligan) VALUES (?, ?, ?, 'Bethpage', ?, ?, 0, ?, ?, ?, "
                      "?, ?, ?)", (st.session_id, ts, who, hole, num, lb, la, total, fmt, picked, mull))
    st.db.execute("PRAGMA user_version = 4")   # as kept before
    st.db.commit()
    st.db.close()
    st = Store(path, new_session=False)
    got = [r[0] for r in st.db.execute("SELECT lie_after FROM shots ORDER BY ts")]
    assert got == ["rough", "fairway", "green", "green", "tee", "fairway", "green", "tee", "tee", "tee", "fairway",
                   "tee", "green", "green", "tee", "green", "green",
                   "tee", "rough", "green"]


def test_the_misread_shot_one_repair_keeps_restarts_alternate_shot_and_shares_a_scramble_gap(tmp_path):
    import json
    from commentator.store import Store

    path = str(tmp_path / "season.db")
    st = Store(path)
    h = "Hole 4, par 4, 400 yards"

    def shot(ts, who, num, lb, pin, fmt=None, la="fairway"):
        st.db.execute("INSERT INTO shots (session_id, ts, player, course, hole, shot_number, is_putt, lie_before, "
                      "lie_after, to_pin_yards, mulligan, fmt) VALUES (?, ?, ?, 'C', ?, ?, 0, ?, ?, ?, 0, ?)",
                      (st.session_id, ts, who, h, num, lb, la, pin, fmt))

    def rnd(ended, team, penalties, fmt):
        st.db.execute("INSERT INTO rounds (session_id, ended_at, date, format, side, holes, players, course, "
                      "penalties) VALUES (?, ?, '2026-11-10', ?, 'x', 18, ?, 'C', ?)",
                      (st.session_id, ended, fmt, json.dumps(team), penalties))

    # A full hole, then a restart from the tee: the misread third is a 3, not a 7.
    for ts, n, lb, pin in ((1, 1, "tee", 400.0), (2, 2, "fairway", 150), (3, 3, "green", 9), (4, 4, "green", 2),
                           (5, 1, "tee", 400.0), (6, 2, "fairway", 160), (7, 1, "tee", 40)):
        shot(ts, "Pat", n, lb, pin)
    rnd(10, ["Pat"], 0, "stroke")
    # A scramble where both partners' thirds were misread: one gap, one phantom penalty.
    for ts, who, n, lb, pin in ((101, "Dan", 1, "tee", 400.0), (102, "Derek", 1, "tee", 400.0),
                                (103, "Dan", 2, "fairway", 150), (104, "Derek", 2, "fairway", 150),
                                (105, "Dan", 1, "tee", 20), (106, "Derek", 1, "tee", 20),
                                (107, "Dan", 4, "green", 2)):
        shot(ts, who, n, lb, pin, "scramble", la="sand" if ts == 103 else "fairway")
    rnd(110, ["Dan", "Derek"], 1, "scramble")
    # Alternate shot: a partner's stroke comes between a player's own, so it's left as saved.
    for ts, who, n, lb, pin in ((201, "Kim", 1, "tee", 400.0), (202, "Lee", 2, "fairway", 150),
                                (203, "Kim", 3, "green", 20), (204, "Lee", 1, "tee", 5)):
        shot(ts, who, n, lb, pin, "alternate")
    rnd(210, ["Kim", "Lee"], 0, "alternate")
    # A scramble hole restarted: the partner's third on this visit gives the lie, not the one before it.
    for ts, who, n, lb, pin in ((301, "Dan", 1, "tee", 400.0), (302, "Derek", 1, "tee", 400.0),
                                (303, "Dan", 2, "fairway", 150), (304, "Derek", 2, "fairway", 150),
                                (305, "Derek", 3, "sand", 20),
                                (306, "Dan", 1, "tee", 400.0), (307, "Derek", 1, "tee", 400.0),
                                (308, "Dan", 2, "fairway", 150), (309, "Derek", 2, "fairway", 150),
                                (310, "Derek", 3, "fairway", 20), (311, "Dan", 1, "tee", 20)):
        shot(ts, who, n, lb, pin, "scramble")
    rnd(320, ["Dan", "Derek"], 0, "scramble")
    # Both partners' seconds wet: the team's drop is a real penalty, so the misread is the fourth.
    for ts, who, n, lb, la, pin in ((401, "Dan", 1, "tee", "fairway", 400.0), (402, "Derek", 1, "tee", "fairway", 400.0),
                                    (403, "Dan", 2, "fairway", "water", 150), (404, "Derek", 2, "fairway", "water", 150),
                                    (405, "Dan", 1, "tee", "green", 30), (406, "Derek", 4, "rough", "green", 30),
                                    (407, "Dan", 5, "green", "holed", 3)):
        shot(ts, who, n, lb, pin, "scramble", la=la)
    rnd(420, ["Dan", "Derek"], 1, "scramble")
    st.db.execute("PRAGMA user_version = 3")
    st.db.commit()
    st.db.close()
    st = Store(path, new_session=False)
    nums = [r[0] for r in st.db.execute("SELECT shot_number FROM shots ORDER BY ts")]
    assert nums == [1, 2, 3, 4, 1, 2, 3] + [1, 1, 2, 2, 3, 3, 4] + [1, 2, 3, 1] + [1, 1, 2, 2, 3, 1, 1, 2, 2, 3, 3] \
        + [1, 1, 2, 2, 4, 4, 5]
    assert [r[0] for r in st.db.execute("SELECT penalties FROM rounds ORDER BY ended_at")] == [0, 0, 0, 0, 1]
    # Which partner's second was picked isn't known: neither one's own finish is the thirds' lie.
    assert [r[0] for r in st.db.execute("SELECT lie_before FROM shots WHERE ts IN (105, 106)")] == [None, None]
    assert st.db.execute("SELECT lie_before FROM shots WHERE ts = 311").fetchone()[0] == "fairway"

DETAILS = ("Test Links|Someone|1010|A scenic place, links style.|Erin, WI|1|1|72|"
           "5|4|4|4|4|3|5|4|3|4|4|4|3|5|4|3|4|5|"
           "13|7|11|9|15|1|5|17|4|14|10|18|2|12|16|8|6|3|"
           "76.9|145|70.5|129|#$%^&*")


def test_course_card_from_coursedetails_and_matches_by_name_not_folder(tmp_path):
    from commentator import course_card

    # Folder name deliberately unlike the course name, to prove matching uses the file's name.
    folder = tmp_path / "zz7_gsp"
    folder.mkdir()
    (folder / "coursedetails.txt").write_text(DETAILS, encoding="utf-8")
    card = course_card.load(tmp_path, "Test Links")
    assert card and card.name == "Test Links"
    assert sum(card.par.values()) == 72 and card.par[1] == 5 and card.par[6] == 3
    assert len(card.index) == 18 and card.index[6] == 1 and card.altitude_ft == 1010
    # Rating and slope per tee, in GSPro's tee order; a tee the course lacks isn't rated.
    assert card.ratings == {"Black": (76.9, 145), "White": (70.5, 129)}


def test_two_builds_of_a_course_take_the_card_of_the_one_gspro_loaded(tmp_path):
    from commentator import course_card

    course_card._index_cache.clear()
    for name in ("links_v1_gsp", "links_v2_gsp"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "coursedetails.txt").write_text(DETAILS, encoding="utf-8")
    for loaded in ("links_v1_gsp", "links_v2_gsp"):
        path, unsure = course_card.locate(tmp_path, "Test Links", loaded)
        assert path.name == loaded and unsure   # (still unsure: the folder may be the last course's)
        assert course_card.identify(tmp_path, "Test Links", loaded) == loaded   # (a past week's name is it)
    # A past week's course isn't this round's longer-named one just because this round loaded that.
    (tmp_path / "links_east_gsp").mkdir()
    (tmp_path / "links_east_gsp" / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Test Links East"),
                                                                     encoding="utf-8")
    course_card._index_cache.clear()
    assert course_card.identify(tmp_path, "Test Links", "links_east_gsp") in ("links_v1_gsp", "links_v2_gsp")
    (tmp_path / "links_v3_gsp").mkdir()   # a build whose name differs only by punctuation is the course
    (tmp_path / "links_v3_gsp" / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Test Links!"),
                                                                  encoding="utf-8")
    course_card._index_cache.clear()
    assert course_card.identify(tmp_path, "Test Links", "links_v3_gsp") == "links_v3_gsp"
    assert course_card.identify(tmp_path, "Test Links 4", "links_v1_gsp") is None   # (another course's number)
    course_card._index_cache.clear()


def test_course_card_merges_the_details_ratings_into_the_csv_card(tmp_path):
    from commentator import course_card

    folder = tmp_path / "wynn_gsp"
    folder.mkdir()
    (folder / "wynn_gsp.unity3d.csv").write_text(WYNN_CSV, encoding="utf-8")
    (folder / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Wynn Golf Club"), encoding="utf-8")
    card = course_card.load(tmp_path, "Wynn Golf Club")
    assert card.yards["Black"][9] == 464 and card.ratings["Black"] == (76.9, 145)


def test_course_card_reads_the_listings_notes_without_disturbing_the_scorecard(tmp_path):
    import json

    from commentator import course_card

    folder = tmp_path / "zz7_gsp"
    folder.mkdir()
    about = ("Test Links opened in 1911 on a windswept bay.\n\nIts   greens are firm,\r\nand the wind "
             "decides most days.")
    (folder / "coursedetails.txt").write_text(DETAILS.replace("A scenic place, links style.", about),
                                              encoding="utf-8")
    gkd = {"CourseInfo": "Unused: coursedetails.txt has its own description.", "KeywordLinks": True, "KeywordParkland": False, "KeywordMajorVenue": True,
           "KeywordLowPoly": True, "KeywordTourStop": "yes", "KeywordsString": "Links, Seaside cliffs"}
    (folder / "zz7_gsp.GKD").write_text(json.dumps(gkd), encoding="utf-8")
    card = course_card.load(tmp_path, "Test Links")
    assert sum(card.par.values()) == 72 and card.ratings == {"Black": (76.9, 145), "White": (70.5, 129)}
    assert card.description == ("Test Links opened in 1911 on a windswept bay. Its greens are firm, and the "
                                "wind decides most days.")
    assert card.styles == ["links", "major championship venue", "seaside cliffs"]
    off_air = course_card.load(tmp_path, "Test Links", notes=False)
    assert off_air.description is None and off_air.styles == []
    course_card.add_notes(off_air)   # the booth went on air
    assert off_air.description == card.description and off_air.styles == card.styles
    assert course_card.clean_description("No description can do justice to the views from the high tees.")

    # No description of its own (a placeholder): the course file's; a malformed file costs only the notes.
    (folder / "coursedetails.txt").write_text(DETAILS, encoding="utf-8")
    gkd |= {"CourseInfo": "  A cliff-top course,\n carved into the headland by the sea. "}
    (folder / "zz7_gsp.GKD").write_text(json.dumps(gkd), encoding="utf-8")
    card = course_card.load(tmp_path, "Test Links")
    assert card.description == "A cliff-top course, carved into the headland by the sea."
    (folder / "zz7_gsp.GKD").write_text('{"CourseInfo": ', encoding="utf-8")
    card = course_card.load(tmp_path, "Test Links")
    assert card.description is None and card.styles == []
    assert sum(card.par.values()) == 72
    (folder / "zz7_gsp.GKD").write_text('{"Holes": 1, "CourseInfo": 5, "KeywordsString": 3}', encoding="utf-8")
    card = course_card.load(tmp_path, "Test Links")
    assert sum(card.par.values()) == 72 and card.lengths == {} and card.description is None


def test_the_listings_description_is_cut_at_a_sentence():
    from commentator.course_card import brief

    text = "First sentence here. " * 60
    cut = brief(text.strip(), 100)
    assert cut == "First sentence here. First sentence here. First sentence here. First sentence here."
    assert brief("short.", 100) == "short."
    assert brief("Built in 1922. " + "And on " * 30, 100) == "Built in 1922."
    # Not at an abbreviation or an initial: no sentence end fits, so a word end does.
    assert brief("The links at St. Andrews by A. W. Tillinghast host the U.S. Open on broad fairways near the sea.",
                 80) == "The links at St. Andrews by A. W. Tillinghast host the U.S. Open on broad..."
    # Never over the limit, "..." and all, even with no word end to cut at.
    assert len(brief(("the " * 1001).strip(), 4000)) <= 4000 and len(brief("x" * 4001, 4000)) == 4000
    assert [brief("xyz long words", n) for n in (0, 2)] == ["", "xy"]


def test_course_card_reads_the_current_format_csv_over_an_old_one_beside_it(tmp_path):
    from commentator import course_card

    folder = tmp_path / "wynn_gsp"
    folder.mkdir()
    # The old-format file left from an earlier version of the course: another par on 18, other yards.
    (folder / "wynn_gsp.unity3d.csv").write_text(WYNN_CSV.replace("\t4\t3\t35\t70\t", "\t4\t4\t36\t71\t")
                                                 .replace("\t228\t0.0", "\t300\t0.0"), encoding="utf-8")
    (folder / "wynn_gsp.gspcrse.csv").write_text(WYNN_CSV, encoding="utf-8")
    card = course_card.load(tmp_path, "Wynn Golf Club")
    assert card.par[18] == 3 and card.yards["Black"][18] == 249


def test_course_card_takes_the_folder_gspro_logged_when_two_names_match(tmp_path):
    from commentator import course_card

    for folder, name in (("Alpine Valley_GSP", "Swiss Alpine Valley"),
                         ("AlpineValley_Lidar_Scene", "Alpine Valley - Meadows & Sugar Creek")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "coursedetails.txt").write_text(DETAILS.replace("Test Links", name), encoding="utf-8")
    assert course_card.load(tmp_path, "ALPINE VALLEY", folder="alpinevalley_lidar_scene").name == \
        "Alpine Valley - Meadows & Sugar Creek"
    assert course_card.load(tmp_path, "ALPINE VALLEY", folder="alpine valley_gsp").name == "Swiss Alpine Valley"
    # A stale folder (the last course's) whose name doesn't match the read is ignored.
    (tmp_path / "pinevalley_v1_gsp").mkdir()
    (tmp_path / "pinevalley_v1_gsp" / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Pine Valley"),
                                                                       encoding="utf-8")
    assert "Alpine" in course_card.load(tmp_path, "ALPINE VALLEY", folder="pinevalley_v1_gsp").name
    # Nor does it beat a better match: the last course was Swiss, this one's full name was read.
    assert course_card.load(tmp_path, "Alpine Valley - Meadows & Sugar Creek", folder="alpine valley_gsp").name == \
        "Alpine Valley - Meadows & Sugar Creek"
    # A tie (the folder may be the last course's) is no ground for the commentary's course notes.
    assert course_card.load(tmp_path, "ALPINE VALLEY", folder="alpine valley_gsp").name_unsure
    assert not course_card.load(tmp_path, "Alpine Valley - Meadows & Sugar Creek").name_unsure
    # A near miss isn't sure either: Swiss Alpine Valley's scorecard, maybe, but not its notes.
    assert course_card.load(tmp_path, "Swiss Alpine Valley").name == "Swiss Alpine Valley"
    import shutil
    shutil.rmtree(tmp_path / "Alpine Valley_GSP")
    course_card._index_cache.clear()
    card = course_card.load(tmp_path, "Swiss Alpine Valley")
    assert card.name.startswith("Alpine Valley - Meadows") and card.name_unsure
    # Two builds of one course share its name: which one's notes these are isn't known.
    assert not course_card.load(tmp_path, "Pine Valley").name_unsure
    (tmp_path / "pinevalley_v2_gsp").mkdir()
    (tmp_path / "pinevalley_v2_gsp" / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Pine Valley"),
                                                                       encoding="utf-8")
    assert course_card.load(tmp_path, "Pine Valley").name_unsure
    # Nor is a course of another number: No. 2's scorecard, maybe, but not its notes for No. 4.
    (tmp_path / "pinehurst2_gsp").mkdir()
    (tmp_path / "pinehurst2_gsp" / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Pinehurst No. 2"),
                                                                    encoding="utf-8")
    assert not course_card.load(tmp_path, "Pinehurst No 2").name_unsure
    assert course_card.load(tmp_path, "Pinehurst No. 4").name_unsure


def test_a_prebuilt_rounds_card_is_refound_once_gspro_logs_the_course(tmp_path):
    for folder, name in (("Alpine Valley_GSP", "Swiss Alpine Valley"),
                         ("AlpineValley_Lidar_Scene", "Alpine Valley - Meadows & Sugar Creek")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "coursedetails.txt").write_text(DETAILS.replace("Test Links", name), encoding="utf-8")
    e = _log_engine(tmp_path)
    e.cfg.source.gspro_courses_dirs = [str(tmp_path)]
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="ALPINE VALLEY", scheduled_format=None)
    e.gspro.course = "alpine valley_gsp"     # still the last course's: the setup was read before the new one logged
    r.apply_course_card(e._load_course_card("ALPINE VALLEY"))
    assert r.course_card.name == "Swiss Alpine Valley"
    e.gspro.course = "alpinevalley_lidar_scene"
    e._refresh_course_card(r, "ALPINE VALLEY")
    assert r.course_card.name == "Alpine Valley - Meadows & Sugar Creek"


def test_league_history_at_a_course_needs_the_same_gspro_course_not_a_shared_name(tmp_path, monkeypatch):
    from commentator.history import History

    for folder, name in (("Alpine Valley_GSP", "Swiss Alpine Valley"),
                         ("AlpineValley_Lidar_Scene", "Alpine Valley - Meadows & Sugar Creek")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "coursedetails.txt").write_text(DETAILS.replace("Test Links", name), encoding="utf-8")
    e = _engine(tmp_path)
    e.cfg.source.gspro_courses_dirs = [str(tmp_path)]
    h = History({"current_year": 2026, "seasons": [{"year": 2025, "complete": True, "teams": [
        {"label": "Alex/Jamie", "players": ["Alex Rivera", "Jamie Avery"], "rank": 3,
         "weeks": [{"week": 6, "course": "Swiss Alpine Valley", "format": "scramble", "place": 4, "tied": False}]}]}]})

    def facts(course):
        r = Round(league=LEAGUE, gspro_players=["MikeD"], course=course, scheduled_format=None)
        r.apply_course_card(e._load_course_card(course))
        return " ".join(h.team_facts("Alex and Jamie", ["Alex Rivera", "Jamie Avery"], None, r.course,
                                     same_course=e._course_test(r)))

    assert "Swiss Alpine Valley" not in facts("Alpine Valley - Meadows & Sugar Creek")
    assert "played Swiss Alpine Valley in 2025" in facts("Swiss Alpine Valley")
    # Swiss not installed: its week isn't put on the nearest installed namesake, nor through a
    # schedule alias for a near name.
    import shutil
    shutil.rmtree(tmp_path / "Alpine Valley_GSP")
    monkeypatch.setitem(e.league.data, "schedule", [{"week": 1, "course": "Alpine Valley",
                                  "gspro_course": "Alpine Valley - Meadows & Sugar Creek"}])
    assert "Swiss Alpine Valley" not in facts("Alpine Valley - Meadows & Sugar Creek")
    # A week played under the schedule's name for the course still counts.
    h.seasons[0]["teams"][0]["weeks"][0]["course"] = "Alpine Valley"
    assert "played Alpine Valley in 2025" in facts("Alpine Valley - Meadows & Sugar Creek")
    # No card for the round: by name, as before.
    assert "played Alpine Valley" in " ".join(
        h.team_facts("Alex and Jamie", ["Alex Rivera", "Jamie Avery"], None, "Alpine Valley"))


def test_a_settings_menu_over_the_tee_doesnt_rename_the_course(tmp_path):
    e = _log_engine(tmp_path)
    hud = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", course="GAME MENU")
    e.gspro.mode, e.gspro.course_display = "course", "Alpine Valley - Meadows & Sugar Creek"
    assert e._tee_course(hud) == "Alpine Valley - Meadows & Sugar Creek"
    hud.course = "ALPINE VALLEY"   # the HUD's own short name for the loaded course is kept
    assert e._tee_course(hud) == "ALPINE VALLEY"
    e.gspro.mode = "menu"          # no course loaded: the HUD read stands
    hud.course = "GAME MENU"
    assert e._tee_course(hud) == "GAME MENU"


def test_a_new_course_selection_forgets_the_last_courses_loaded_name():
    from commentator.sources.gspro_log import GsproState, LogEvent

    g = GsproState()
    g.apply(LogEvent("course", course="pinevalley_v1_gsp"))
    g.apply(LogEvent("course_display", display="Pine Valley"))
    g.apply(LogEvent("course", course="alpinevalley_lidar_scene"))
    assert g.course_display is None


def test_round_seeds_par_and_index_from_the_course_card():
    from commentator.course_card import CourseCard

    card = CourseCard(name="Wynn", par={10: 3, 11: 5, 12: 3}, index={10: 10, 11: 2, 12: 16})
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball",
              holes=9, start_hole=10)
    r.apply_course_card(card)
    # Back-nine round: the first hole of the round is hole 10.
    assert r.par[1] == 3 and r.index[1] == 10 and r.par[2] == 5 and r.index[2] == 2


def test_a_late_start_keeps_only_the_holes_the_round_plays():
    from commentator.course_card import CourseCard

    card = CourseCard(name="Riviera", par={h: 4 for h in range(1, 19)} | {16: 3, 17: 5},
                      index={h: h for h in range(1, 19)})
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Riviera", scheduled_format="individual", holes=18)
    r.apply_course_card(card)
    r.start_hole, r.start_hole_assumed = 16, False
    r.apply_course_card(card)
    r.set_holes(3)
    assert r.par == {1: 3, 2: 5, 3: 4} and sorted(r.index) == [1, 2, 3]
    assert {r.hole_number(q) for q in r.par} == {16, 17, 18}


def test_abandoned_round_does_not_block_a_new_start(tmp_path):
    import time

    e = _engine(tmp_path)
    tee = Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1, score_to_par="E", to_pin="400.3 yards",
              others=[OtherPlayer("Sarah", "400.3 yards", "E")])
    e.round = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball")
    assert not e.round.ended
    # A round still in progress and recently active: the next tee after an all-par hole is not a start.
    e._prev_activity = time.monotonic()
    e._holes_played, e._holes_played_at = 3, time.monotonic()
    assert not e._is_round_start(tee)
    # A just-read scorecard with no holes played means GSPro reset to a fresh round.
    e._holes_played, e._holes_played_at = 0, time.monotonic()
    assert e._is_round_start(tee)
    # Or a long quiet gap before this tee, i.e. the previous round was abandoned, not finished.
    e._holes_played, e._holes_played_at = 3, time.monotonic()
    e._prev_activity = time.monotonic() - e.cfg.commentary.round_restart_idle_seconds - 1
    assert e._is_round_start(tee)


async def test_alternate_shot_round_speaks_of_the_team(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    e.current_course, e._setup_format = "Wynn", "alternate"  # week 3: alternate shot in GSPro's mode
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400.3 yards",
                                                       others=[OtherPlayer("Sarah", "400.3 yards", "E")])))
    assert e.round.format == "alternate" and e.round.is_league
    opener = e.live_llm.prompts[-1]
    assert "THE ROUND IS ABOUT TO START" in opener and "Alternate shot" in opener
    # GSPro's HUD names who's hitting, so the player is named, with the team beside him.
    assert e._display("Mike") == "Mike" and e._who("Mike") == ("Mike", "Aces")
    assert not e.round.anonymous_players()
    # The team is offered in the header, but naming an individual is allowed (not banned): forcing
    # team-only wording rejected a line on nearly every call and drove a costly retry.
    assert e._banned_names() == []


async def test_wrap_states_the_finished_hole_score_from_the_scorecard(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    e.current_course, e._setup_format = "Wynn", "alternate"  # week 3: alternate shot in GSPro's mode
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400.3 yards",
                                                       others=[OtherPlayer("Sarah", "400.3 yards", "E")])))
    r = e.round
    r.par[1] = 4
    assert r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {1: 5}}))
    r.seq = 2  # play has moved to hole 2, so hole 1 just finished
    facts = e._hole_score_facts("Hole 1, par 4, 400 yards")  # par comes from the hole's HUD label
    # From the scorecard (no banner needed): a 5 on a par 4 is a bogey, stated with the numbers so
    # the grounding check lets the wrap say "bogey" / "one over".
    assert facts and "made 5" in facts[0] and "par-4" in facts[0] and "1 over" in facts[0] and "bogey" in facts[0]
    # And the round's running score beside it: told only the hole's "2 under par" for an eagle, the
    # wrap said "moving two under overall" with the team at three under.
    assert "Round score after the finished hole: Aces is 1 over par through 1 hole " in facts[1]
    r.par[2] = 5   # a pre-made branch counts the hole it's for: an eagle three on the par 5
    assert "Aces is 1 under par through 2 holes" in e._round_total_facts(2, (r.sides[0].key, 2, 3, 5))[0]


async def test_pre_made_wrap_branch_plays_for_the_scored_result(tmp_path):
    from commentator.models import Line, RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    e.current_course = "Wynn"  # one ball on an alternate shot week: practice
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400.3 yards")))
    r = e.round
    r.par[1] = 4
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {1: 5}}))
    r.seq = 2
    e.state.current_hole = "Hole 1, par 4, 400 yards"
    # Branches pre-voiced during the putt, keyed by the score the deciding side might come in on.
    e._wrap_branches = {"hole": e.state.current_hole, "side": r.sides[0].key, "by_score": {
        4: ([Line("pbp", "A tidy par to open.")], [b"clip"]),
        5: ([Line("pbp", "A bogey five to start.")], [b"clip"]),
    }}
    # The scorecard says 5 at seq 1, so the 5 branch plays and the on-demand wrap is skipped.
    assert e._play_prepared_wrap("Hole 1, par 4, 400 yards", 1) is True
    assert e._wrap_branches is None  # consumed
    assert e._wrapped_hole == "Hole 1, par 4, 400 yards"  # so the hole change won't repeat it
    # No branch for the scored result -> fall back to the on-demand wrap.
    e._wrap_branches = {"hole": e.state.current_hole, "side": r.sides[0].key,
                        "by_score": {3: ([Line("pbp", "A birdie!")], [b"clip"])}}
    assert e._play_prepared_wrap("Hole 1, par 4, 400 yards", 1) is False


async def test_pre_made_wrap_that_guessed_the_finish_wrong_is_dropped(tmp_path):
    """Branches are written before the last putt: three holed birdie putts aired as "stopped inside
    the gimme circle". A branch telling the wrong finish falls back to the on-demand wrap."""
    from commentator.models import Line, RoundStartEvent
    from commentator.state import ShotRecord

    e = _engine(tmp_path)
    e.current_par = 4
    e.current_course = "Wynn"
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400.3 yards")))
    r = e.round
    r.par[1] = 4
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {1: 3}}))
    r.seq = 2
    hole = e.state.current_hole = "Hole 1, par 4, 400 yards"
    putt = ShotRecord("MikeD", Shot(), hole, Hud(), [], round_id=r.id, hole_seq=1, par=4,
                      shot_number=3, outcome="holed")
    e.state.shots.append(putt)

    def branch(text):
        e._wrap_branches = {"hole": hole, "side": r.sides[0].key,
                            "by_score": {3: ([Line("pbp", text)], [b"clip"])}}

    branch("Birdie three, the putt stopped inside the gimme circle for the tap-in.")
    assert e._play_prepared_wrap(hole, 1) is False
    assert e._wrap_branches is None and e._wrapped_hole is None   # the hole change wraps it on demand
    branch("Birdie three to open: a dropped shot nowhere in sight.")   # says nothing of the finish
    assert e._play_prepared_wrap(hole, 1) is True
    # The other way round: a branch that drained the putt, on a hole finished by a conceded one.
    putt.outcome = "conceded"
    e._wrapped_hole = None
    branch("Birdie three, and he drained it.")
    assert e._play_prepared_wrap(hole, 1) is False
    branch("Birdie three, he sinks the putt.")
    assert e._play_prepared_wrap(hole, 1) is False
    branch("Birdie three, a tap-in to finish.")
    assert e._play_prepared_wrap(hole, 1) is True
    putt.outcome = "holed"
    e._wrapped_hole = None
    branch("Birdie three, and that was no gimme.")
    assert e._play_prepared_wrap(hole, 1) is True
    branch("Birdie three, though the putt never found the cup.")   # denies the make it had
    assert e._play_prepared_wrap(hole, 1) is False
    # The result isn't in yet: a branch that tells the finish waits for the hole change, then goes.
    putt.outcome = None
    e._wrapped_hole = None
    branch("Birdie three, the putt stopped inside the gimme circle.")
    assert e._play_prepared_wrap(hole, 1, last_chance=False) is False and e._wrap_branches is not None
    assert e._play_prepared_wrap(hole, 1) is False and e._wrap_branches is None
    branch("Birdie three to open.")
    assert e._play_prepared_wrap(hole, 1, last_chance=False) is True
    # A chip from the green that dropped (GSPro called it a full shot): a make named a putt is wrong.
    putt.outcome, putt.lie_before, putt.shot = "holed", "green", Shot(putter=False)
    e._wrapped_hole = None
    branch("Birdie three, he drains the putt.")
    assert e._play_prepared_wrap(hole, 1) is False
    branch("Birdie three from the edge of the green.")
    assert e._play_prepared_wrap(hole, 1) is True


def test_a_wrap_telling_a_finish_is_unsafe_when_the_sides_finished_differently():
    from commentator.engine import _wrap_contradicts_finish
    from commentator.models import Line

    # One side holed, another was conceded: "Mike drains his birdie" can't be checked against who.
    assert _wrap_contradicts_finish([Line("pbp", "Mike drains his birdie putt. Paul walks off with par.")], "mixed")
    assert not _wrap_contradicts_finish([Line("pbp", "A birdie for Mike, par for Paul.")], "mixed")
    # A miss told for a putt that dropped, and a make for a hole finished on a conceded putt.
    assert _wrap_contradicts_finish([Line("pbp", "Par, but the birdie putt didn't drop.")], "holed")
    assert _wrap_contradicts_finish([Line("pbp", "He made the birdie putt.")], "conceded")
    assert _wrap_contradicts_finish([Line("pbp", "He made the birdie putt.")], None)
    assert not _wrap_contradicts_finish([Line("pbp", "He made the birdie putt.")], "holed")
    assert _wrap_contradicts_finish([Line("pbp", "The last putt didn\u2019t drop.")], "holed")
    assert _wrap_contradicts_finish([Line("pbp", "The last putt never dropped.")], "holed")
    assert _wrap_contradicts_finish([Line("pbp", "He chips in for birdie.")], "holed")
    # A hole finished on a full shot (GSPro's round file has the chip-in as a non-putt): a make it calls
    # a putt is wrong; one that doesn't say how is fine.
    assert _wrap_contradicts_finish([Line("pbp", "Mike made the birdie putt.")], "holed_out")
    assert _wrap_contradicts_finish([Line("pbp", "Mike tapped it in for birdie.")], "holed_out")
    assert not _wrap_contradicts_finish([Line("pbp", "Mike sinks it for birdie.")], "holed_out")
    assert _wrap_contradicts_finish([Line("pbp", "Mike drains the birdie putt.")], "holed_out")
    assert _wrap_contradicts_finish([Line("pbp", "Mike putts it in for birdie.")], "holed_out")
    assert _wrap_contradicts_finish([Line("pbp", "Dan rolls it home for birdie.")], "conceded")
    assert _wrap_contradicts_finish([Line("pbp", "Mike tapped it in for birdie.")], "holed")
    assert _wrap_contradicts_finish([Line("pbp", "The birdie putt missed.")], "holed")
    assert _wrap_contradicts_finish([Line("pbp", "The birdie putt stopped inside the circle.")], "holed")
    # A scramble side: which partner holed it isn't checked, so a make credited to one is a guess.
    assert _wrap_contradicts_finish([Line("pbp", "Mike drains the birdie putt.")], "holed", shared=True)
    assert not _wrap_contradicts_finish([Line("pbp", "Birdie for the team.")], "holed", shared=True)


async def test_wrap_fires_on_the_scorecard_not_only_the_hole_change(tmp_path):
    from commentator.models import Line, RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    e.current_course = "Wynn"  # one ball on an alternate shot week: practice
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400.3 yards")))
    r = e.round  # hole 1 in progress, seq 1
    r.par[1] = 4
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {1: 4}}))  # holed out for par
    e.state.current_hole = "par 4, 400 yards"
    e._wrap_branches = {"hole": "par 4, 400 yards", "side": r.sides[0].key,
                        "by_score": {4: ([Line("pbp", "Par.")], [b"clip"]), 5: ([Line("pbp", "Bogey.")], [b"clip"])}}
    e.speech.is_idle = lambda: True  # the opener queued above never plays here: don't wait it out
    # Scorecard posts the score while the hole is still "current" (seq 1), before any hole change.
    assert await e._wrap_after_last_putt("par 4, 400 yards", r.seq) is True
    assert e._wrapped_hole == "par 4, 400 yards"  # the hole change will now skip it


async def test_tee_order_assigns_gspro_indexes_when_setup_slots_missing_or_wrong(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e.current_par = 4
    e.current_course = "Pebble Beach"  # best ball, two balls
    tee = Hud(player_text="Sarah E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("MikeD", "400 yards", "E")])
    # No setup-screen read at all: the tee's top-to-bottom order (up first, then the others) is a guess
    # at the index, and GSPro's log isn't attributed until screen reads place each player.
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert e.round.slot_names == ["Sarah", "MikeD"] and e.round.slot_guess
    assert e._gspro_idx("Sarah") is None and e._gspro_idx("Mike") is None
    e.round.slot_reads = {"Sarah": {0: 2}, "MikeD": {1: 2}}
    assert e._gspro_idx("Sarah") == 0 and e._gspro_idx("Mike") == 1

    # Setup slots that disagree with the tee (a misread "Connor") give way to the tee order.
    r = e._build_round(["Toby", "Connor"], "Pebble Beach", {}, False, slot_names=["Toby", "Connor"])
    e._reconcile_slots(r, ["Sarah", "MikeD"])
    assert r.slot_names == ["Sarah", "MikeD"]
    # Setup slots that cover everyone on the tee are kept (they also place empty slots/guests exactly).
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", {}, False, slot_names=["MikeD", None, "Sarah"])
    e._reconcile_slots(r, ["Sarah", "MikeD"])
    assert r.slot_names == ["MikeD", None, "Sarah"]


async def test_multiplayer_wrap_pre_builds_for_the_last_side_still_out(tmp_path):
    from commentator.models import RoundStartEvent, ScorecardEvent

    e = _engine(tmp_path)
    e.current_par = 4
    e.current_course = "Pebble Beach"  # week 4: best ball, both partners play their own ball
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Sarah", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    r = e.round
    assert len(r.sides) == 2 and r.is_league  # two sides, both Aces: Mike and Sarah
    r.par[1] = 4
    e.state.current_hole = "par 4, 400 yards"
    mike = next(s for s in r.sides if "MikeD" in s.gspro)
    sarah = next(s for s in r.sides if "Sarah" in s.gspro)
    # Capture the pre-build call (skip the real model/TTS) to check the decision, not the generation.
    calls = []
    e._kick_wrap_branches = lambda side_key, scores, other, *pinned: calls.append((side_key, scores, other, *pinned))
    # Mike has holed out on hole 1, Sarah hasn't: the second-to-last is in, one side left to putt.
    await e.handle_scorecard(ScorecardEvent(card=Scorecard(holes=list(range(1, 19)),
                                                           scores={"MikeD": {1: 4}, "Sarah": {}})))
    assert calls, "the second-to-last holing out should trigger a pre-build"
    side_key, scores, other, pinned = calls[-1]
    assert side_key == sarah.key  # branched on the side still to putt
    assert set(scores) == {3, 4, 5, 6}  # par-1..par+2 for a par 4
    assert any("made 4" in f for f in other)  # Mike's known score is fixed in the facts
    assert pinned == {mike.key: 4}  # ...and kept to check again before a branch airs
    assert mike.key != sarah.key
    assert r.card_score(mike, 1) == 4

    # A branch airs only while the scores written into it still hold: GSPro's round file moving
    # Mike's 4 to Sarah (a stroke credited to the wrong slot) leaves Mike still out, so every branch
    # (each saying Mike made 4) is dropped for the on-demand wrap.
    from commentator.models import Line
    hole = e.state.current_hole

    def branches(others):
        e._wrap_branches = {"hole": hole, "side": sarah.key, "others": others,
                            "by_score": {4: ([Line("pbp", "Pars all round.")], [b"clip"])}}

    r.log_scores, r.card_scores = {}, {"Sarah": {1: 4}}
    branches({mike.key: 4})
    assert e._play_prepared_wrap(hole, 1) is False and e._wrap_branches is None
    r.card_scores = {"MikeD": {1: 4}, "Sarah": {1: 4}}
    branches({mike.key: 5})
    assert e._play_prepared_wrap(hole, 1) is False   # Mike's score was corrected after the branch was written
    branches({mike.key: 4})
    assert e._play_prepared_wrap(hole, 1) is True


def test_classify_round_separates_league_from_practice(tmp_path):
    e = _engine(tmp_path)
    # League rounds: a scheduled course, in date, the right ball count, one registered team.
    entry, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")  # week 4: best ball, two partners
    assert practice is None and entry["week"] == 4
    # Alternate shot in GSPro's own mode: both partners set up on the one ball.
    e._setup_format = "alternate"
    entry, practice = e._classify_round(["MikeD", "Sarah"], "Wynn")
    assert practice is None and entry["week"] == 3
    # One ball for the team isn't alternate shot: that's GSPro's own mode, both partners set up.
    e._setup_format = None
    _, practice = e._classify_round(["MikeD"], "Wynn")
    assert practice == "1 ball(s) on the tee, alternate shot shows 2"
    # Both partners in stroke play on an alternate shot week is two balls: practice.
    e._setup_format, e._setup_mode_read = None, True
    _, practice = e._classify_round(["MikeD", "Sarah"], "Wynn")
    assert practice and "alternate" in practice
    e._setup_mode_read = False
    # A course we aren't playing this year is practice, even on a scheduled date.
    _, practice = e._classify_round(["MikeD"], "Augusta National")
    assert practice and "schedule" in practice
    # Wrong ball count for the format: best ball shows two balls, not one.
    _, practice = e._classify_round(["MikeD"], "Pebble Beach")
    assert practice and "ball" in practice
    # The two players aren't partners on one team (Mike is an Ace, Tony a Duffer).
    _, practice = e._classify_round(["MikeD", "Tony"], "Pebble Beach")
    assert practice and "partners" in practice
    # A stranger who isn't in the league at all.
    _, practice = e._classify_round(["MikeD", "Rando"], "Pebble Beach")
    assert practice and "Rando" in practice


async def test_the_schedule_lists_bookings_from_now_with_names(monkeypatch):
    from datetime import datetime

    import httpx

    from commentator import booking
    from commentator.booking import Bookings, schedule_json

    rows = [{"start": "2026-10-26T17:00", "finish": "2026-10-26T18:00", "field_1_r": "Practice", "full_name": "Dan M"},
            {"start": "2026-10-26T19:00", "finish": "2026-10-26T21:00", "field_1_r": "League Week 4", "created_by": "jim@x.com"},
            {"start": "2026-10-28T18:00", "finish": "2026-10-28T19:00", "field_1_r": "Practice", "full_name": "Dave", "deleted": True},
            {"start": "2026-10-27T18:00", "finish": "2026-10-27T19:00", "field_1_r": "Practice", "full_name": " Dave "}]
    seen = {}

    def handler(request):
        seen.update(request.url.params)
        return httpx.Response(200, json={"bookings": rows})

    real = httpx.AsyncClient
    monkeypatch.setattr(booking.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    now = datetime(2026, 10, 26, 19, 30)
    got = await Bookings("GolfShed", 792418, "k").upcoming(14, now=now)
    assert seen["from"] == "2026-10-26 00:00:00" and seen["to"] == "2026-11-10 00:00:00"
    assert [(b.start.day, b.name) for b in got] == [(26, "jim@x.com"), (27, "Dave")]   # the one that's over is gone
    sched = json.loads(schedule_json(got, now))["bookings"]
    assert sched[1] == {"start": "2026-10-27T18:00", "finish": "2026-10-27T19:00", "kind": "Practice", "name": "Dave"}
    assert sched[0]["name"] == ""                                     # never an email address on the page


async def test_a_practice_booking_makes_a_league_looking_round_practice(tmp_path, monkeypatch, caplog):
    import logging
    from datetime import datetime

    import httpx

    from commentator import booking
    from commentator.booking import Bookings

    rows = [{"start": "2026-10-21T17:00", "finish": "2026-10-21T18:00", "field_1_r": "Practice", "deleted": False},
            {"start": "2026-10-21T19:00", "finish": "2026-10-21T21:00", "field_1_r": "League Week 1", "deleted": False},
            {"start": "2026-10-21T18:00", "finish": "2026-10-21T19:00", "field_1_r": "Practice", "deleted": True}]
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"bookings": rows})

    real = httpx.AsyncClient
    monkeypatch.setattr(booking.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    e = _engine(tmp_path)
    e.bookings = b = Bookings("GolfShed", 792418, "k", slack_minutes=30)
    with caplog.at_level(logging.INFO, logger="commentator.booking"):
        e._fetch_bookings("setup screen")      # in the background, as a setup screen comes up
        await e._bookings_ready()              # and a round classified now waits for it to land
    assert seen["auth"].startswith("Basic ") and len(b.bookings) == 2   # the deleted one is dropped
    assert "SuperSaaS bookings (setup screen) in " in caplog.text
    with caplog.at_level(logging.INFO, logger="commentator.booking"):
        await e._bookings_ready()              # fresh: no second fetch
        assert "(round start)" not in caplog.text
        e._bookings_fetched -= 601             # no setup screen seen in a while (preround off): fetch now
        await e._bookings_ready()
    assert "SuperSaaS bookings (round start) in " in caplog.text

    monkeypatch.setattr(b, "at", lambda: Bookings.at(b, datetime(2026, 10, 21, 18, 20)))   # just over a practice
    _, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")
    assert practice and "booked for practice" in practice
    monkeypatch.setattr(b, "at", lambda: Bookings.at(b, datetime(2026, 10, 21, 18, 45)))   # nearer the league block
    entry, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")
    assert practice is None and entry["week"] == 4
    monkeypatch.setattr(b, "at", lambda: Bookings.at(b, datetime(2026, 10, 21, 22, 0)))    # no booking: as before
    assert e._classify_round(["MikeD", "Sarah"], "Pebble Beach")[1] is None
    e.cfg.commentary.round_week = 4                                     # a forced week beats the booking
    monkeypatch.setattr(b, "at", lambda: Bookings.at(b, datetime(2026, 10, 21, 17, 30)))
    assert e._classify_round(["MikeD", "Sarah"], "Pebble Beach")[1] is None
    e.cfg.commentary.round_week = None

    # A league opener written before the practice booking was read doesn't air over the load.
    from commentator.engine import PendingOpening

    e._pending_opening = PendingOpening("Pebble Beach", frozenset({"Aces"}), frozenset({"Mike", "Sarah"}), True,
                                        None, [], awaiting_load=True, roster_key=e._roster_key(["MikeD", "Sarah"]))
    assert not e._front_loaded_fits("Pebble Beach", ["MikeD", "Sarah"])
    monkeypatch.setattr(b, "at", lambda: Bookings.at(b, datetime(2026, 10, 21, 22, 0)))
    assert e._front_loaded_fits("Pebble Beach", ["MikeD", "Sarah"])

    # SuperSaaS unreachable: the last list is dropped, not trusted, so the schedule decides.
    def down(request):
        return httpx.Response(503)

    monkeypatch.setattr(booking.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(down), **kw))
    await b.refresh(datetime(2026, 10, 21, 17, 30))
    assert b.bookings is None and Bookings.at(b, datetime(2026, 10, 21, 17, 30)) is None


def test_classify_round_rejects_a_round_past_its_due_date(tmp_path):
    e = _engine(tmp_path)
    e.league = League({"teams": [{"name": "Aces", "players": [
        {"name": "Mike", "gspro_name": "MikeD"}, {"name": "Sarah"}]}],
        "schedule": [{"week": 1, "course": "Wynn", "format": "Alternate", "end_date": "2000-01-01"}]})
    _, practice = e._classify_round(["MikeD"], "Wynn")
    assert practice and "due by" in practice


async def test_practice_round_is_called_without_league_framing(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    e.current_course = "Augusta National"  # not on this year's schedule
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400 yards")))
    assert e.round is not None and not e.round.is_league
    opener = e.live_llm.prompts[-1]
    assert "practice round" in opener.lower()  # the booth knows it's practice
    assert "judged on the net score" not in opener  # no handicap-league framing


def test_play_button_course_reads_the_setup_button():
    from commentator.engine import _play_button_course

    assert _play_button_course("Play Pebble Beach") == "Pebble Beach"
    assert _play_button_course("PLAY BALSAMS PANORAMA!") == "BALSAMS PANORAMA"  # real button text
    assert _play_button_course("PLAY  Wynn Golf Club") == "Wynn Golf Club"
    assert _play_button_course("PLAY ABACOA GOLF CLUB! 0") == "ABACOA GOLF CLUB"   # a stray mark past the "!"
    assert _play_button_course("Settings") is None   # a different screen/button
    assert _play_button_course("Play") is None        # the button before a course is chosen
    assert _play_button_course("") is None


def test_setup_slot_name_drops_the_empty_add_button():
    from commentator.engine import _setup_slot_name

    assert _setup_slot_name(["Alex"]) == "Alex"
    assert _setup_slot_name(["  Jamie "]) == "Jamie"
    assert _setup_slot_name(["Alex Rivera"]) == "Alex Rivera"   # first + last on one line is one name
    # An empty slot's centered "+" OCRs to a stray mark; none of these is a name.
    assert _setup_slot_name(["+"]) is None
    assert _setup_slot_name(["1"]) is None
    assert _setup_slot_name(["C"]) is None   # a lone letter clipped off the "+"
    assert _setup_slot_name(["上"]) is None
    assert _setup_slot_name([]) is None
    # An open name dropdown stacks several players over the slot; reject it rather than merge them.
    assert _setup_slot_name(["Alex", "Jamie", "Morgan"]) is None
    assert _setup_slot_name(["Alex Rivera", "Jamie Stone"]) is None


async def test_preround_opener_airs_during_the_load_and_the_tee_only_sets_up(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    # Setup screen read, Play pressed: both Aces, Pebble Beach (week 4). The opener airs now, over the
    # load, and the round is kept pending for the tee.
    await e._prepare_speculative_round("Pebble Beach", ["MikeD", "Sarah"])
    assert e._pending_opening is not None and e._pending_opening.aired
    assert e._pending_opening.teams == frozenset({"Aces"}) and e._pending_opening.is_league
    aired_text = e._pending_opening.lines[0].text
    transcript_path = next(tmp_path.glob("transcript-*.txt"))
    assert aired_text in transcript_path.read_text()  # aired during the load, not at the tee
    prompts_before_tee = len(e.live_llm.prompts)

    # At the tee the same round is confirmed: it's set up, with no second opener and no model call.
    e.current_course = "Pebble Beach"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Sarah", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert e._pending_opening is None  # consumed
    assert e.round is not None and e.round.is_league and e.round.course == "Pebble Beach"
    assert len(e.live_llm.prompts) == prompts_before_tee  # no tee-time generation
    assert transcript_path.read_text().count(aired_text) == 1  # opener aired once, not twice


async def test_a_superseded_front_load_does_not_revive_the_pending_opener(tmp_path):
    # The double-air race: a front-load is still composing when the opener is committed (aired over the
    # load, or taken at the tee), which bumps _opener_gen. The in-flight compose must then bail at its
    # gen guard rather than overwrite _pending_opening with a fresh awaiting_load object that the tee
    # would air as a second opener.
    e = _engine(tmp_path)
    e.current_par = 4
    e._opener_gen = 8          # the committed opener bumped the gen past this compose's gen
    e._pending_opening = None
    await e._prepare_speculative_round("Pebble Beach", ["MikeD", "Sarah"], air=False, gen=7)
    assert e._pending_opening is None   # stale gen bailed; nothing revived to double-air at the tee
    # The load-screen recompose path (air=True) carries the gen too: a tee that superseded it mid-compose
    # bumps the gen, so this one bails before airing a second opener over the load.
    e._opener_gen = 8
    e._pending_opening = None
    await e._prepare_speculative_round("Pebble Beach", ["MikeD", "Sarah"], air=True, gen=7)
    assert e._pending_opening is None   # bailed before airing; no second opener


def test_a_game_mode_change_waits_for_the_mode_to_settle_before_rewriting_the_opener(tmp_path, monkeypatch):
    import types

    import commentator.engine as eng

    e = _engine(tmp_path)
    started: list[int] = []
    monkeypatch.setattr(e, "_bg", lambda coro: (coro.close(), started.append(e._opener_gen)))
    now = [100.0]
    monkeypatch.setattr(eng.time, "monotonic", lambda: now[0])
    e._maybe_front_load("Pebble Beach", ["MikeD", "Sarah"])
    assert len(started) == 1   # a new roster writes at once

    # Clicking through the modes: each change restarts the wait, so nothing is written mid-click, and
    # the opener held for the old mode is dropped so the tee can't air it.
    e._pending_opening = types.SimpleNamespace(awaiting_load=True, aired=False)
    for fmt in ("scramble", None, "shamble"):
        e._setup_format, e._setup_format_at = fmt, now[0]
        now[0] += 2
        e._maybe_front_load("Pebble Beach", ["MikeD", "Sarah"])
    assert len(started) == 1 and e._pending_opening is None
    now[0] += eng.FORMAT_SETTLE_SECONDS
    e._maybe_front_load("Pebble Beach", ["MikeD", "Sarah"])
    assert len(started) == 2   # settled on shamble: written once
    e._maybe_front_load("Pebble Beach", ["MikeD", "Sarah"])
    assert len(started) == 2

    # Back to the mode it started on: the dropped opener is still re-written once settled.
    e._setup_format, e._setup_format_at = "scramble", now[0]
    e._maybe_front_load("Pebble Beach", ["MikeD", "Sarah"])
    e._setup_format, e._setup_format_at = "shamble", now[0] + 1
    now[0] += 1 + eng.FORMAT_SETTLE_SECONDS
    e._maybe_front_load("Pebble Beach", ["MikeD", "Sarah"])
    assert len(started) == 3

    # A roster change still writes at once, even mid-wait.
    e._setup_format, e._setup_format_at = "scramble", now[0]
    e._maybe_front_load("Pebble Beach", ["MikeD"])
    assert len(started) == 4


async def test_no_second_opener_when_an_occluded_tee_drops_a_partner(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    # A league best-ball opener airs over the load for both Aces.
    await e._prepare_speculative_round("Pebble Beach", ["MikeD", "Sarah"])
    assert e._pending_opening is not None and e._pending_opening.aired
    prompts_before_tee = len(e.live_llm.prompts)

    # The tee HUD reads only MikeD (Sarah's row occluded, e.g. a window over GSPro), so it classifies
    # practice and the aired league opener doesn't match - but the tee roster is a subset of what aired,
    # so no second opener is generated (the aired one stands).
    e.current_course = "Pebble Beach"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert e._pending_opening is None
    assert len(e.live_llm.prompts) == prompts_before_tee  # no second opener at the tee


async def test_an_opener_aired_for_another_course_does_not_stand_in_at_the_tee(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    # An opener airs over the Pebble Beach load, then the player backs out and tees off somewhere else.
    await e._prepare_speculative_round("Pebble Beach", ["MikeD", "Sarah"])
    assert e._pending_opening is not None and e._pending_opening.aired
    prompts_before_tee = len(e.live_llm.prompts)
    e.current_course = "Kapalua - Plantation Course"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert e._pending_opening is None
    assert len(e.live_llm.prompts) > prompts_before_tee  # this course gets its own opener


async def test_preround_opener_is_set_aside_when_the_tee_differs(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    await e._prepare_speculative_round("Pebble Beach", ["MikeD", "Sarah"])  # Aces prepared
    assert e._pending_opening is not None
    prompts_before_tee = len(e.live_llm.prompts)

    # A different team is on the tee (the roster changed after we read the setup screen): the held
    # opener doesn't fit, so it's dropped and a fresh one is made at the tee, exactly as before.
    e.current_course = "Pebble Beach"
    tee = Hud(player_text="Tony E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Priya", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert e._pending_opening is None  # consumed
    assert e.round is not None and {t for t in e.round.teams} == {"Duffers"}
    assert len(e.live_llm.prompts) > prompts_before_tee  # a tee-time opener was generated


def test_a_card_found_by_a_near_miss_schedule_name_keeps_its_scorecard_but_not_its_notes(tmp_path, monkeypatch):
    (tmp_path / "meadows_gsp").mkdir()
    (tmp_path / "meadows_gsp" / "coursedetails.txt").write_text(
        DETAILS.replace("Test Links", "Alpine Valley - Meadows & Sugar Creek"), encoding="utf-8")
    (tmp_path / "balsams_gsp").mkdir()
    (tmp_path / "balsams_gsp" / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Wentworth by the Sea"),
                                                                encoding="utf-8")
    e = _engine(tmp_path)
    e.cfg.source.gspro_courses_dirs = [str(tmp_path)]
    near = {"week": 6, "course": "Alpine Valley - Meadows & Sugar Creek"}
    r = e._build_round(["MikeD"], "Swiss Alpine Valley", near, is_league=False)
    assert r.course_card.folder == "meadows_gsp" and r.course_card.name_unsure
    # The alias GSPro lists the course by is no near miss.
    alias = {"week": 7, "course": "Wentworth by the Sea", "gspro_course": "Balsams Panorama"}
    r = e._build_round(["MikeD"], "Balsams Panorama", alias, is_league=False)
    assert r.course_card.folder == "balsams_gsp" and not r.course_card.name_unsure
    # A read that finds another installed course itself doesn't take the alias's notes.
    (tmp_path / "north_gsp").mkdir()
    (tmp_path / "north_gsp" / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Balsams Panorama North"),
                                                              encoding="utf-8")
    from commentator import course_card
    course_card._index_cache.clear()
    r2 = e._build_round(["MikeD"], "Balsams Panorama North", alias, is_league=False)
    assert r2.course_card.folder == "balsams_gsp" and r2.course_card.name_unsure
    assert e._build_round(["MikeD"], None, alias, is_league=False).course_card.name_unsure   # nothing read
    e.commentary_on = False   # off air the search isn't run, and the notes stay unsaid; the exact alias keeps them
    assert e._build_round(["MikeD"], "Balsams Panorama North", alias, is_league=False).course_card.name_unsure
    assert not e._build_round(["MikeD"], "Balsams Panorama", alias, is_league=False).course_card.name_unsure
    e.commentary_on = True
    monkeypatch.setattr(e.league, "schedule_entry", lambda date, course, fits=None: near)   # the setup read, the tee's refresh
    e._refresh_course_card(r, "Swiss Alpine Valley")
    assert r.course_card.folder == "meadows_gsp" and r.course_card.name_unsure
    # A name as read that two installed courses share is unsure, though the schedule's name is exact.
    (tmp_path / "swiss_gsp").mkdir()
    (tmp_path / "swiss_gsp" / "coursedetails.txt").write_text(DETAILS.replace("Test Links", "Swiss Alpine Valley"),
                                                              encoding="utf-8")
    course_card._index_cache.clear()
    e._refresh_course_card(r, "Alpine Valley")
    assert r.course_card.folder == "meadows_gsp" and r.course_card.name_unsure
    # A sure card isn't unseated by a short name two courses share, unless GSPro's log loaded the other.
    sure = e._build_round(["MikeD"], "Alpine Valley - Meadows & Sugar Creek", {}, is_league=False)
    assert sure.course_card.folder == "meadows_gsp" and not sure.course_card.name_unsure
    monkeypatch.setattr(e.league, "schedule_entry", lambda date, course, fits=None: None)
    kept = []
    monkeypatch.setattr(e, "_keep_course_tees", lambda course, card: kept.append(card.folder))
    e._refresh_course_card(sure, "Alpine Valley")
    assert sure.course_card.folder == "meadows_gsp" and not sure.course_card.name_unsure
    assert set(kept) == {"meadows_gsp"}   # (its tees, not the other's)
    # A card corrected at the tee keeps its tees under the round's own name too.
    kept.clear()
    monkeypatch.setattr(e, "_keep_course_tees", lambda course, card: kept.append((course, card.folder)))
    unsure = e._build_round(["MikeD"], "Alpine Valley", {}, is_league=False)
    e._refresh_course_card(unsure, "Alpine Valley - Meadows & Sugar Creek")
    assert unsure.course_card.folder == "meadows_gsp"
    assert kept[-2:] == [("Alpine Valley - Meadows & Sugar Creek", "meadows_gsp"), ("Alpine Valley", "meadows_gsp")]
    monkeypatch.undo()
    # A card found by the name as read, which the near-miss week didn't pick, keeps its notes.
    r = e._build_round(["MikeD"], "Swiss Alpine Valley", near, is_league=False)
    assert r.course_card.folder == "swiss_gsp" and not r.course_card.name_unsure


def test_wentworth_listed_as_balsams_panorama_gets_wentworths_card(tmp_path):
    # The league copies Wentworth's files into GSPro's Balsams folder (GSPro lists it as Balsams
    # Panorama); the real Balsams is kept aside, and still names itself Balsams Panorama.
    for folder, name, par in (("balsams_gsp", "Wentworth by the Sea", "4"), ("balsams_gsp - bak", "Balsams Panorama", "5")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "coursedetails.txt").write_text(
            DETAILS.replace("Test Links", name).replace("72|5|", f"72|{par}|", 1), encoding="utf-8")
    e = _engine(tmp_path)
    e.cfg.source.gspro_courses_dirs = [str(tmp_path)]
    entry = {"week": 7, "course": "Wentworth by the Sea", "gspro_course": "Balsams Panorama", "hole_count": 18}
    r = e._build_round(["MikeD", "Sarah"], "Wentworth by the Sea", entry, is_league=False)
    assert r.course_card.name == "Wentworth by the Sea" and r.course_card.folder == "balsams_gsp"
    assert r.par[1] == 4
    # A practice round (no week of its own) by GSPro's name for the scheduled course: Wentworth's too.
    e.league = League({**LEAGUE.data, "schedule": [{**entry, "end_date": "2099-01-01"}]})
    r = e._build_round(["MikeD"], "Balsams Panorama", {}, is_league=False)
    assert r.course_card.folder == "balsams_gsp" and e._round_course_folder(r) == "balsams_gsp"
    # GSPro loads Wentworth's files from balsams_gsp and says so (lines from its log, 2026-11-18): its
    # round file keys the strokes by Wentworth's own course, so the folder can't tie them; the name does.
    # (read from the log already there as the booth starts: GSPro loaded the course before it)
    from types import SimpleNamespace
    from commentator.sources.gspro_log import GsproLogFollower, parse_events
    gspro_log = tmp_path / "Player.log"
    gspro_log.write_text("Selected Course: balsams_gsp\nLoading course Wentworth by the Sea\n")
    follower = GsproLogFollower(str(gspro_log))
    follower._prime()
    e.gspro = follower.state
    with gspro_log.open("a") as f:   # (its load finishing once the booth is up)
        f.write("[Pipeline] Active cameras: 3\nCourse File Mismatch Detected!\n")
    for ev in parse_events(follower._read_new()):
        e.gspro.apply(ev)
    r.loaded_folder, r.uuid, e.round = "balsams_gsp", "u1", r
    e.store.apply_round_file([], now=0.0, folders={"u1": "balsams_gsp"})   # kept before the fix
    e.store.courses_played = lambda: ["Riviera", "Wentworth by the Sea"]
    stroke = SimpleNamespace(round_id=None, course_key="wentworth_sea_rpn")
    assert e._round_course_folder(r) is None
    assert e._file_round_test(r)(stroke, "Wentworth by the Sea")
    assert not e._file_round_test(r)(SimpleNamespace(round_id=None, course_key="riviera_gsp"), "Wentworth by the Sea")
    e.store.apply_round_file([], now=0.0, folders=e._round_file_folders())
    assert e.store.round_folder("u1") is None
    # Nothing installed by the league's name: GSPro's name, as before.
    (tmp_path / "balsams_gsp" / "coursedetails.txt").unlink()
    (tmp_path / "balsams_gsp").rmdir()
    from commentator import course_card
    course_card._index_cache.clear()
    assert e._card_name(entry) == "Balsams Panorama"


async def test_preround_opener_survives_the_gspro_course_alias(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    # GSPro names this course "Balsams Panorama"; the league calls it Wentworth by the Sea.
    e.league = League({"teams": [{"name": "Aces", "players": [
        {"name": "Mike", "gspro_name": "MikeD"}, {"name": "Sarah"}]}],
        "schedule": [{"week": 7, "course": "Wentworth by the Sea", "gspro_course": "Balsams Panorama",
                      "format": "Best Ball", "hole_count": 9, "start_hole": 1, "end_date": "2099-01-01"}]})
    # The setup screen reads GSPro's name; the held opener should still say the league's name.
    await e._prepare_speculative_round("Balsams Panorama", ["MikeD", "Sarah"])
    assert e._pending_opening is not None
    assert e._pending_opening.round.course == "Wentworth by the Sea"
    prompts_before_tee = len(e.live_llm.prompts)

    # The HUD shows the course's real name, a different string, but the same week: the opener airs.
    e.current_course = "Wentworth By The Sea"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Sarah", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert e._pending_opening is None
    assert e.round is not None and e.round.course == "Wentworth by the Sea"
    assert len(e.live_llm.prompts) == prompts_before_tee  # aired the prepared opener, no tee-time call


def test_an_opener_written_for_another_numbered_or_installed_course_is_set_aside(tmp_path, monkeypatch):
    import time

    from commentator import course_card
    from commentator.engine import PendingOpening

    for folder, name in (("pinehurst2_gsp", "Pinehurst No. 2"), ("pinehurst4_gsp", "Pinehurst No. 4"),
                         ("swiss_gsp", "Swiss Alpine Valley"), ("meadows_gsp", "Alpine Valley - Meadows & Sugar Creek"),
                         ("balsams_gsp", "Wentworth by the Sea")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "coursedetails.txt").write_text(DETAILS.replace("Test Links", name), encoding="utf-8")
    course_card._index_cache.clear()
    e = _engine(tmp_path)
    e.cfg.source.gspro_courses_dirs = [str(tmp_path)]
    e.league = League({**LEAGUE.data, "schedule": [*LEAGUE.data.get("schedule", []), {
        "week": 99, "course": "Wentworth by the Sea", "gspro_course": "Balsams Panorama", "end_date": "2099-01-01"}]})

    def held(course):
        is_league = e._classify_round(["MikeD"], course)[1] is None
        return PendingOpening(course, frozenset(), frozenset({"Mike"}), is_league, None, [], awaiting_load=True,
                              roster_key=e._roster_key(["MikeD"]))
    for written, now in (("Pinehurst No. 2", "Pinehurst No. 4"),
                         ("Swiss Alpine Valley", "Alpine Valley - Meadows & Sugar Creek")):
        e._pending_opening = held(written)
        assert not e._front_loaded_fits(now, ["MikeD"])   # at the load
        assert e._pending_mismatch(e._pending_opening, e._pending_opening.is_league, now, ["MikeD"])   # at the tee
        assert e._front_loaded_fits(written, ["MikeD"])
    # A short name two installed courses share proves nothing.
    assert not e._other_course("ALPINE VALLEY", "Alpine Valley - Meadows & Sugar Creek")
    # The schedule's own two names for one course are one.
    p = held("Balsams Panorama")
    assert not e._pending_mismatch(p, p.is_league, "Wentworth by the Sea", ["MikeD"])
    # The tee's remembered No. 2 gives way to the No. 4 GSPro's log loaded.
    e.cfg.source.gspro_log_truth, e.cfg.source.type = True, "gsprolog"
    e.gspro.mode, e.gspro.course_display, e.current_course = "course", "Pinehurst No. 4", "Pinehurst No. 2"
    assert e._tee_course(Hud(course="Pinehurst No. 2")) == "Pinehurst No. 4"
    # A week's generic alias doesn't put a numbered week on another number.
    week = {"course": "Pinehurst No. 2", "gspro_course": "Pinehurst"}
    assert not e._course_matches(week, "Pinehurst No. 4")
    assert e._course_matches(week, "Pinehurst") and e._course_matches(week, "pinehurst no. 2")
    # With that alias scheduled, a No. 4 week further on is No. 4's; and an opener written off the
    # alias is No. 2's, not No. 4's.
    e.league = League({**LEAGUE.data, "schedule": [{"week": 1, **week, "end_date": "2099-01-01"},
                                                   {"week": 2, "course": "Pinehurst No. 4", "end_date": "2098-01-01"}]})
    assert e._course_week("Pinehurst No. 4")["week"] == 2
    assert e._course_week("Pinehurst")["week"] == 1
    p = held("Pinehurst")
    assert e._pending_mismatch(p, p.is_league, "Pinehurst No. 4", ["MikeD"])
    assert not e._pending_mismatch(p, p.is_league, "Pinehurst No. 2", ["MikeD"])
    # Players set up on No. 2 aren't added to a No. 4 tee.
    e._played_setup = ("Pinehurst No. 2", ["MikeD", "Sarah"], ["MikeD", "Sarah"], time.monotonic())
    assert e._with_setup_players(["MikeD"], "Pinehurst No. 4") == (["MikeD"], None)
    # Nor No. 2's nines and game mode (its load screen missed).
    for tee, kept in (("Pinehurst No. 2", True), ("Pinehurst No. 4", False)):
        e._setup_course, e._setup_holes, e._setup_holes_read, e._setup_format = "Pinehurst No. 2", (10, 9), True, "scramble"
        e._with_setup_players(["MikeD"], tee)
        assert (e._setup_holes == (10, 9) and e._setup_format == "scramble") is kept

    # Another course picked for the same players on the setup screen: written again, the old one dropped.
    started: list[int] = []
    monkeypatch.setattr(e, "_bg", lambda coro: (coro.close(), started.append(e._opener_gen)))
    e._pending_opening = None
    e._maybe_front_load("Pinehurst No. 2", ["MikeD"])
    e._pending_opening = held("Pinehurst No. 2")
    e._maybe_front_load("Pinehurst No. 2", ["MikeD"])
    assert len(started) == 1
    e._maybe_front_load("Pinehurst No. 4", ["MikeD"])
    assert len(started) == 2 and e._pending_opening is None
    e._maybe_front_load("Pinehurst No. 4", ["MikeD"])
    assert len(started) == 2


async def test_the_tee_refreshes_a_held_openers_card_by_the_tees_course(tmp_path, monkeypatch):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    e.league = League({**LEAGUE.data, "schedule": [
        {"week": 7, "course": "Wentworth by the Sea", "gspro_course": "Balsams Panorama", "format": "Best Ball",
         "hole_count": 9, "start_hole": 1, "end_date": "2099-01-01"}]})
    await e._prepare_speculative_round("Balsams Panorama", ["MikeD", "Sarah"])
    refreshed = []
    monkeypatch.setattr(e, "_refresh_course_card", lambda r, course: refreshed.append(course))
    e.current_course = "Wentworth By The Sea"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Sarah", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert refreshed == ["Wentworth By The Sea"]


def test_a_sure_refresh_replaces_an_unsure_card_of_the_same_name(tmp_path):
    from dataclasses import replace

    from commentator import course_card
    from commentator.round import Round

    (tmp_path / "links_gsp").mkdir()
    (tmp_path / "links_gsp" / "coursedetails.txt").write_text(DETAILS, encoding="utf-8")
    course_card._index_cache.clear()
    e = _engine(tmp_path)
    e.cfg.source.gspro_courses_dirs = [str(tmp_path)]
    r = Round(league=e.league, gspro_players=["MikeD"], course="Test Links", scheduled_format=None, holes=18,
              start_hole=1, is_league=False)
    r.apply_course_card(replace(e._load_course_card("Test Links"), name_unsure=True))
    assert e._round_course_folder(r) is None
    e._refresh_course_card(r, "Test Links")
    assert not r.course_card.name_unsure and e._round_course_folder(r) == "links_gsp"


async def test_preround_preloads_a_practice_opener_and_airs_it(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.current_par = 4
    # Two balls on Wynn, which is alternate shot, set up in stroke play: a practice round, but still preloaded.
    e._setup_mode_read = True
    await e._prepare_speculative_round("Wynn", ["MikeD", "Sarah"])
    assert e._pending_opening is not None and not e._pending_opening.is_league
    held = e._pending_opening.lines[0].text
    prompts_before_tee = len(e.live_llm.prompts)

    # The tee confirms the same practice round (same course, same players): the opener airs as-is.
    e.current_course = "Wynn"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Sarah", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert e._pending_opening is None
    assert e.round is not None and not e.round.is_league
    assert len(e.live_llm.prompts) == prompts_before_tee  # no tee-time generation
    assert held in next(tmp_path.glob("transcript-*.txt")).read_text()


async def test_preround_preloads_an_off_schedule_practice_opener(tmp_path):
    e = _engine(tmp_path)
    # A course that isn't on this year's schedule is a practice round; its opener still preloads.
    await e._prepare_speculative_round("Augusta National", ["MikeD", "Sarah"])
    assert e._pending_opening is not None and not e._pending_opening.is_league


async def test_setup_watcher_prepares_the_opener_when_the_screen_clears(tmp_path):
    import asyncio

    e = _engine(tmp_path)
    e.cfg.commentary.preround_poll_seconds = 0.01
    # The setup screen is up for two polls (course + roster), then clears when Play is pressed.
    # slot_3 is an empty "+" that OCR'd to junk (as seen live: 'nemory...'); it must be dropped, not
    # treated as a third player that would sink the classification.
    reads = [
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah", "setup_slot_3": "nemory..."},
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah", "setup_slot_3": "nemory..."},
        {"load_course": "Pebble Beach"},  # the load screen for the course that was set up
    ]

    class FakeScreen:
        def __init__(self):
            self.i = 0

        def grab_and_read(self, names):  # one poll: grab + gate regions; the read dict is the "frame"
            r = reads[min(self.i, len(reads) - 1)]
            self.i += 1
            return r, {n: r.get(n, "") for n in names}

        def read_region_lines(self, names, image):  # slots read from the same frame, one line each
            return {n: ([v] if (v := image.get(n, "").strip()) else []) for n in names}

        def read_region_lines_cached(self, names, image, cache):
            return self.read_region_lines(names, image), cache

    e.screen = FakeScreen()
    task = asyncio.create_task(e._watch_setup())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if e._pending_opening is not None:
            break
    task.cancel()
    assert e._pending_opening is not None
    assert e._pending_opening.course == "Pebble Beach"
    assert e._pending_opening.teams == frozenset({"Aces"})


async def test_setup_watcher_reads_nothing_until_gspros_window_is_up(tmp_path):
    import asyncio

    e = _engine(tmp_path)
    e.cfg.commentary.preround_poll_seconds = 0.01
    reads = [
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"load_course": "Pebble Beach"},
    ]

    class FakeScreen:
        def __init__(self):
            self.i, self.looks, self.gone, self.blind = 0, 0, True, 0

        def gspro_gone(self):
            self.looks += 1
            self.gone = self.looks <= 10   # GSPro's window comes up after a few polls
            return self.gone

        def grab_and_read(self, names):
            self.blind += self.gone   # (an assert here would only be logged by the watch)
            r = reads[min(self.i, len(reads) - 1)]
            self.i += 1
            return r, {n: r.get(n, "") for n in names}

        def read_region_lines_cached(self, names, image, cache):
            return {n: ([v] if (v := image.get(n, "").strip()) else []) for n in names}, cache

    e.screen = FakeScreen()
    task = asyncio.create_task(e._watch_setup())
    for _ in range(300):
        await asyncio.sleep(0.01)
        if e._pending_opening is not None:
            break
    task.cancel()
    assert e.screen.blind == 0 and e.screen.looks > 10
    assert e._pending_opening is not None and e._pending_opening.course == "Pebble Beach"


async def test_setup_watcher_airs_a_practice_opener_over_the_load(tmp_path):
    import asyncio

    e = _engine(tmp_path)
    e.cfg.commentary.preround_poll_seconds = 0.01
    # An unscheduled course is a practice round. Practice airs over the load screen exactly like league:
    # both round types behave the same way.
    reads = [
        {"setup_course": "Play Augusta National", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"setup_course": "Play Augusta National", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"load_course": "Augusta National"},  # the course's load screen: Play was pressed
    ]

    class FakeScreen:
        def __init__(self):
            self.i = 0

        def grab_and_read(self, names):
            r = reads[min(self.i, len(reads) - 1)]
            self.i += 1
            return r, {n: r.get(n, "") for n in names}

        def read_region_lines(self, names, image):
            return {n: ([v] if (v := image.get(n, "").strip()) else []) for n in names}

        def read_region_lines_cached(self, names, image, cache):
            return self.read_region_lines(names, image), cache

    e.screen = FakeScreen()
    task = asyncio.create_task(e._watch_setup())
    for _ in range(300):
        await asyncio.sleep(0.01)
        if e._pending_opening is not None and e._pending_opening.aired:
            break
    task.cancel()
    p = e._pending_opening
    assert p is not None and not p.is_league  # a practice round
    assert p.aired and not p.awaiting_load     # aired over the load, not held for the tee
    assert p.lines[0].text in next(tmp_path.glob("transcript-*.txt")).read_text()


async def test_setup_watcher_keeps_the_roster_across_a_settings_tab(tmp_path):
    import asyncio

    e = _engine(tmp_path)
    e.cfg.commentary.preround_poll_seconds = 0.01
    # Add players on the Players tab, switch to Match Settings (the Play button stays, but the slots
    # now read settings labels), then hit Play from there. The roster must survive.
    reads = [
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "Stroke Play", "setup_slot_2": "18 Holes"},
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "Handicap", "setup_slot_2": "Tees"},
        {"load_course": "Pebble Beach"},  # Play hit from the settings tab: the course's load screen
    ]

    class FakeScreen:
        def __init__(self):
            self.i = 0

        def grab_and_read(self, names):
            r = reads[min(self.i, len(reads) - 1)]
            self.i += 1
            return r, {n: r.get(n, "") for n in names}

        def read_region_lines(self, names, image):
            return {n: ([v] if (v := image.get(n, "").strip()) else []) for n in names}

        def read_region_lines_cached(self, names, image, cache):
            return self.read_region_lines(names, image), cache

    e.screen = FakeScreen()
    task = asyncio.create_task(e._watch_setup())
    for _ in range(300):
        await asyncio.sleep(0.01)
        if e._pending_opening is not None:
            break
    task.cancel()
    assert e._pending_opening is not None
    assert e._pending_opening.teams == frozenset({"Aces"})  # the settings-tab reads didn't clobber it


async def test_setup_watcher_ignores_a_popup_over_the_setup_screen(tmp_path):
    import asyncio

    e = _engine(tmp_path)
    e.cfg.commentary.preround_poll_seconds = 0.01
    # A window pops up over the setup screen: it hides the Play button and covers the slots, but it is
    # NOT the course's load screen. The opener must not fire on that; it fires only when the real load
    # screen appears.
    reads = [
        {"setup_course": "Play Pebble Beach", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"setup_course": "Windows Update", "setup_slot_1": "Restart now", "load_course": "Windows Update"},
        {"setup_course": "Windows Update", "setup_slot_1": "Restart now", "load_course": "Notification"},
    ]

    class FakeScreen:
        def __init__(self):
            self.i = 0

        def grab_and_read(self, names):
            r = reads[min(self.i, len(reads) - 1)]
            self.i += 1
            return r, {n: r.get(n, "") for n in names}

        def read_region_lines(self, names, image):
            return {n: ([v] if (v := image.get(n, "").strip()) else []) for n in names}

        def read_region_lines_cached(self, names, image, cache):
            return self.read_region_lines(names, image), cache

    e.screen = FakeScreen()
    task = asyncio.create_task(e._watch_setup())
    for _ in range(60):
        await asyncio.sleep(0.01)
    task.cancel()
    # The opener may be front-loaded (composed, held) from the real setup read, but the popup never
    # looked like the course load screen, so nothing is AIRED over it.
    p = e._pending_opening
    assert p is None or (not p.aired and p.awaiting_load)


async def test_backing_out_to_a_course_search_for_the_course_is_not_its_load(tmp_path):
    import asyncio

    e = _engine(tmp_path)
    e.cfg.commentary.preround_poll_seconds = 0.01
    # Back to course select with the search box still holding the course's name (seen live: the DPC
    # Pebble opener aired as the players went to pick another course).
    reads = [
        {"setup_course": "Play DPC Pebble", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"setup_course": "Play DPC Pebble", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah"},
        {"load_course": "pebble  FILTERS 目 田"},
    ]
    e.screen = _ListScreen(reads)
    task = asyncio.create_task(e._watch_setup())
    for _ in range(60):
        await asyncio.sleep(0.01)
    task.cancel()
    p = e._pending_opening
    assert p is None or (not p.aired and p.awaiting_load)


class _ListScreen:
    def __init__(self, reads):
        self.reads, self.i = reads, 0

    def grab_and_read(self, names):
        r = self.reads[min(self.i, len(self.reads) - 1)]
        self.i += 1
        return r, {n: r.get(n, "") for n in names}

    def read_region_lines(self, names, image):
        return {n: ([v] if (v := image.get(n, "").strip()) else []) for n in names}

    def read_region_lines_cached(self, names, image, cache):
        return self.read_region_lines(names, image), cache


class _PixelSetupScreen:
    """A setup screen with pixel tones: each frame is a dict of region text plus "tones" (region ->
    Tone). Regions without a tone read as an empty "+" slot; the PLAYERS tab is dark unless given.
    Records every OCR'd region so tests can check which slots were (not) read."""

    def __init__(self, reads):
        self.reads, self.i, self.ocred = reads, 0, []

    def setup_frame(self):
        r = self.reads[min(self.i, len(self.reads) - 1)]
        self.i += 1
        return r

    def region_tones(self, names, image):
        t = image.get("tones", {})
        return {n: t.get(n, _EMPTY) for n in names}

    def read_region_lines_cached(self, names, image, cache):
        self.ocred.extend(names)
        return {n: ([v] if (v := str(image.get(n, "")).strip()) else []) for n in names}, cache


from commentator.screen import Tone  # noqa: E402

# Measured on the sim PC's GSPro screenshots (see engine._slot_state).
_TAB_ON, _TAB_OFF = Tone(242, 255, 0.9), Tone(28, 20, 0.0)
_PILL, _EMPTY, _LIST = Tone(121, 122, 0.01), Tone(32, 29, 0.0), Tone(200, 238, 0.59)


def _players_tab(course, names, tab=_TAB_ON, **extra_tones):
    """A PLAYERS-tab frame: `names` maps slot number -> name (each a filled pill)."""
    frame = {"setup_course": f"Play {course}", **{f"setup_slot_{i}": n for i, n in names.items()}}
    frame["tones"] = {"setup_players_tab": tab, **{f"setup_slot_{i}": _PILL for i in names}, **extra_tones}
    return frame


async def _run_setup_watch(e, reads, until, polls=300, screen=None):
    import asyncio

    e.cfg.commentary.preround_poll_seconds = 0.01
    e.screen = screen or _PixelSetupScreen(reads)
    task = asyncio.create_task(e._watch_setup())
    for _ in range(polls):
        await asyncio.sleep(0.01)
        if until(e._pending_opening):
            break
    task.cancel()
    return e._pending_opening


async def test_the_course_select_screen_reads_the_bookings_before_setup(tmp_path):
    e = _engine(tmp_path)
    fetched = []

    class FakeBookings:
        async def refresh(self, now=None, why=""):
            fetched.append(why)

    e.bookings = FakeBookings()
    reads = [{"course_select": "SELECT COURSE"}] * 3 + [_players_tab("Pebble Beach", {1: "MikeD"})] * 3
    # Until every frame has been read (and the last re-read), however slow the machine.
    await _run_setup_watch(e, reads, until=lambda p: e.screen.i > len(reads) + 2, polls=1000)
    # Fetched once at course select; the setup screen right after counts that read as fresh.
    assert fetched == ["course select"]


async def test_the_setup_screen_is_not_read_on_the_range(tmp_path):
    import asyncio

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e.gspro.mode = "range"
    e.cfg.commentary.preround_poll_seconds = 0.01
    # The range's sky behind the PLAYERS tab reads as a lit tab.
    e.screen = _PixelSetupScreen([{"setup_course": "DRO Tee 2 51", "tones": {"setup_players_tab": _TAB_ON}}])
    task = asyncio.create_task(e._watch_setup())
    await asyncio.sleep(0.2)
    assert e.screen.i == 0 and e.screen.ocred == []   # no frame grabbed, nothing OCR'd
    e.gspro.mode = "menu"
    for _ in range(300):
        if e.screen.ocred.count("setup_course") >= 3:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    assert e.screen.ocred.count("setup_course") >= 3   # back in the menus: every poll


def _engine_with(tmp_path, league):
    from commentator.sources.replay import ReplaySource
    from commentator.speech import SpeechQueue
    from commentator.tts.console_tts import ConsoleTTS
    from tests.test_core import FakeLLM

    cfg = Config(log_dir=str(tmp_path))
    cfg.commentary.preround = True  # the setup watch's early opener
    llm = FakeLLM(cfg.llm.live)
    return Engine(cfg=cfg, league=league, source=ReplaySource("data/sample_shots.jsonl"), live_llm=llm,
                  segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0))


async def test_setup_watcher_includes_a_guest_with_league_players(tmp_path):
    # Two league players plus a guest on the PLAYERS tab; slot 4 is an empty "+" whose OCR would be junk.
    frame = _players_tab("Augusta National", {1: "MikeD", 2: "Sarah", 3: "Guesty"})
    frame["setup_slot_4"] = "nemory..."
    e = _engine(tmp_path)
    scr = _PixelSetupScreen([frame, frame, {"load_course": "Augusta National"}])
    p = await _run_setup_watch(e, None, until=lambda p: p is not None and p.aired, screen=scr)
    assert p is not None and p.aired
    assert p.roster_key == frozenset({"Mike", "Sarah", "Guesty"})   # the guest is in, the empty slot isn't
    assert p.players == frozenset({"Mike", "Sarah"})                # league players, as the tee checks them
    assert "setup_slot_4" not in scr.ocred                          # an empty slot is never OCR'd


async def test_backing_out_after_an_opener_aired_reads_the_next_setup(tmp_path):
    # An opener airs over the Augusta load; the player backs out before the tee, sets up Pebble Beach
    # and presses Play. Pebble gets its own opener (the watch didn't stay parked on Augusta's).
    augusta = _players_tab("Augusta National", {1: "MikeD", 2: "Sarah"})
    pebble = _players_tab("Pebble Beach", {1: "MikeD", 2: "Sarah"})
    loading = {"load_course": "Augusta National"}
    e = _engine(tmp_path)
    scr = _PixelSetupScreen([augusta, augusta, loading, loading, {}, {}, pebble, pebble,
                             {"load_course": "Pebble Beach"}])
    aired = []

    def until(p):
        if p is not None and p.aired and p.course not in aired:
            aired.append(p.course)
        return "Pebble Beach" in aired
    p = await _run_setup_watch(e, None, screen=scr, until=until)
    assert aired == ["Augusta National", "Pebble Beach"] and p.aired


async def test_a_load_screen_for_another_numbered_course_gets_its_own_opener(tmp_path):
    # The setup was last read on Pinehurst No. 2, then No. 4 was picked and loaded: the opener written
    # for No. 2 doesn't air over No. 4's load; No. 4's is written, its players (a setup missed) a guess
    # held for the tee rather than aired as No. 4's.
    setup = _players_tab("Pinehurst No. 2", {1: "MikeD", 2: "Sarah"})
    e = _engine(tmp_path)
    e.league = League({**LEAGUE.data, "schedule": [
        {"week": 3, "course": "Pinehurst No. 2", "format": "Best Ball", "end_date": "2099-01-01"}]})
    # (a pair that loaded No. 4 earlier and backed out isn't these players either)
    e._played_setup = ("Pinehurst No. 4", ["MikeD", "Sarah"], ["MikeD", "Sarah"], __import__("time").monotonic())
    p = await _run_setup_watch(e, [setup, setup, setup, {"load_course": "Pinehurst No. 4"}],
                               until=lambda p: p is not None and p.course == "Pinehurst No. 4")
    assert p is not None and p.round.course == "Pinehurst No. 4" and p.guessed and not p.aired
    assert not p.is_league   # No. 2's week isn't No. 4's
    assert e._played_setup is None and e._setup_seen is None   # No. 2's players aren't No. 4's confirmed
    assert (e._setup_holes, e._setup_holes_read, e._setup_format, e._setup_tints) == (None, False, None, None)


async def test_players_read_on_another_courses_setup_are_a_guess_at_the_next(tmp_path):
    # Players read on No. 2's setup; No. 4 is then set up with only its HOLES tab seen and loaded: its
    # opener is written for them as a guess held for the tee, not as No. 4's confirmed players.
    setup = _players_tab("Pinehurst No. 2", {1: "MikeD", 2: "Sarah"})
    other = _holes_tab("Pinehurst No. 4", True, True)
    e = _engine(tmp_path)
    # (a pair that loaded No. 4 earlier and backed out isn't these players either)
    e._played_setup = ("Pinehurst No. 4", ["MikeD", "Sarah"], ["MikeD", "Sarah"], __import__("time").monotonic())
    p = await _run_setup_watch(e, [setup, setup, other, other, other, {"load_course": "Pinehurst No. 4"}],
                               until=lambda p: p is not None and p.course == "Pinehurst No. 4"
                               and e.screen.i >= 6)
    assert p is not None and p.guessed and not p.aired and e._played_setup is None


async def test_setup_watcher_fires_the_opener_with_no_league(tmp_path):
    from commentator.league import League

    frame = _players_tab("Pebble Beach", {1: "Alex", 2: "Jamie"})
    e = _engine_with(tmp_path, League({}))
    p = await _run_setup_watch(e, [frame, frame, {"load_course": "Pebble Beach"}],
                               until=lambda p: p is not None and p.aired)
    assert p is not None and p.aired and not p.is_league
    assert p.roster_key == frozenset({"Alex", "Jamie"})
    assert p.lines[0].text in next(tmp_path.glob("transcript-*.txt")).read_text()


async def test_players_swapped_after_the_opener_was_written_take_gspros_slots(tmp_path):
    from commentator.league import League
    from commentator.models import RoundStartEvent

    # The opener was written for Dan in slot 1; the players were then swapped (same players, so it
    # wasn't rewritten). GSPro's log goes by the slots at Play: a round left on the old order pins
    # every log line (a holed putt included) on the partner.
    first, swapped = _players_tab("Pebble Beach", {1: "Dan", 2: "Derek"}), _players_tab("Pebble Beach", {1: "Derek", 2: "Dan"})
    e = _engine_with(tmp_path, League({}))
    p = await _run_setup_watch(e, [first, first, swapped, swapped, {"load_course": "Pebble Beach"}],
                               until=lambda p: p is not None and p.aired and e._played_setup is not None)
    assert p is not None and p.round.slot_names[:2] == ["Dan", "Derek"]
    assert p.round.play_alternate([["Dan", "Derek"]])
    e.current_par, e.current_course = 4, "Pebble Beach"
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="Derek E Shot 1 150 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="150 yards")))
    assert e.round is p.round and [n for n in e.round.slot_names if n] == ["Derek", "Dan"]
    assert e.round.setup_slots == e.round.slot_names
    assert [s.key for s in e.round.sides] == ["Derek & Dan"]


def test_the_played_slots_are_matched_to_the_rounds_own_spellings(tmp_path):
    e = _engine(tmp_path)
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", {}, is_league=False, slot_names=["MikeD", "Sarah"])
    assert r.reorder_slots(e._as_round_names(r, ["SARAH", "MIKED", None]))
    assert r.slot_names == ["Sarah", "MikeD", None]


_RED, _GREEN = (131, 18, 21), (19, 122, 38)   # GSPro 3.59's red and green name pills, off the sim PC


def _pill(tint):
    return Tone(121, 122, 0.01, color=0.6, tint=tint)


async def test_a_four_player_scramble_takes_its_teams_from_the_pill_colours(tmp_path):
    from commentator.models import RoundStartEvent

    # Teams first set Alex+Blake red, then Blake moved to green with Drew: the colours at Play stand,
    # and the opener written for the first teams is rewritten (it may name the partners).
    names = {1: "Alex", 2: "Blake", 3: "Casey", 4: "Drew"}
    first = _players_tab("Pebble Beach", names, setup_slot_1=_pill(_RED), setup_slot_2=_pill(_RED),
                         setup_slot_3=_pill(_RED), setup_slot_4=_pill(_GREEN), setup_match_tab=_TAB_ON)
    final = _players_tab("Pebble Beach", names, setup_slot_1=_pill(_RED), setup_slot_2=_pill(_GREEN),
                         setup_slot_3=_pill(_RED), setup_slot_4=_pill(_GREEN), setup_match_tab=_TAB_ON)
    first["setup_game_mode"] = final["setup_game_mode"] = "SCRAMBLE"
    e = _engine(tmp_path)
    p = await _run_setup_watch(e, [first, first, final, final, {"load_course": "Pebble Beach"}],
                               until=lambda p: p is not None and p.aired and e._played_setup is not None)
    teams = {"Alex & Casey": ["Alex", "Casey"], "Blake & Drew": ["Blake", "Drew"]}
    assert p is not None and p.round.teams == teams
    e.current_par, e.current_course = 4, "Pebble Beach"
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="Alex E Shot 1 150 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="150 yards")))
    assert e.round is p.round and e.round.format == "scramble" and e.round.teams == teams
    # GSPro's first copy ties Alex and Casey; Blake and Drew haven't picked yet but are still a team.
    e.gspro.teammates = {(0, 2)}
    e._sync_scramble()
    assert e.round.teams == teams and e.round.player_format("Drew") == "scramble"
    # A copy confirming two of a three-player colour team keeps the third with them.
    e.round.colour_teams, e._scramble_pairs = [["Alex", "Blake", "Casey"], ["Drew"]], set()
    e._sync_scramble()
    assert e.round.side_for("Blake").players == ["Alex", "Casey", "Blake"] and e.round.player_format("Drew") is None


def test_alternate_shot_pairs_by_colour_and_an_unread_colour_guesses_nothing(tmp_path):
    from PIL import Image

    from commentator.engine import _tint_groups
    from commentator.screen import tone_of

    def crop(pill, bar):   # a slot's crop: the dark pill inside its brighter header bar, white name text
        img = Image.new("RGB", (120, 30), bar)
        img.paste(Image.new("RGB", (100, 20), pill), (10, 5))
        img.paste(Image.new("RGB", (40, 8), (255, 255, 255)), (40, 11))
        return img

    red, green = crop(_RED, (193, 38, 44)), crop(_GREEN, (40, 170, 70))
    slots = ["MikeD", "Sarah", "Tony", "Rando", None]
    tints = [tone_of(i).tint for i in (red, green, green, red)] + [None]
    assert _tint_groups(slots, tints) == [["MikeD", "Rando"], ["Sarah", "Tony"]]

    e = _engine(tmp_path)
    e._setup_format = "alternate"
    e._setup_tints = (slots, tints)
    r = e._build_round(slots[:4], "Pebble Beach", {}, is_league=False, slot_names=slots)
    assert r.format == "alternate"
    assert r.teams == {"MikeD & Rando": ["MikeD", "Rando"], "Sarah & Tony": ["Sarah", "Tony"]}
    # One pill not read (a grey pill on the old menus, say): no teams are guessed from the rest.
    e._setup_tints = (slots, tints[:3] + [None, None])
    r = e._build_round(slots[:4], "Pebble Beach", {}, is_league=False, slot_names=slots)
    assert r.format != "alternate"
    # Three players, one left alone in their own colour: the pair shares a ball, the single plays their own.
    e._setup_tints = (slots[:3], tints[:3])
    r = e._build_round(slots[:3], "Pebble Beach", {}, is_league=False, slot_names=slots[:3])
    assert r.format == "alternate" and r.player_format("Sarah") == "alternate" and r.player_format("MikeD") is None


async def test_a_setup_that_never_shows_the_players_tab_uses_the_last_roster_held_for_the_tee(tmp_path):
    from commentator.models import RoundStartEvent

    # An earlier setup read MikeD + a guest; this one goes straight from another tab to Play, so no
    # players are read. The opener is made for the last roster and held (not aired over the load).
    e = _engine(tmp_path)
    first = _players_tab("Augusta National", {1: "MikeD", 2: "Guesty"})
    await _run_setup_watch(e, [first, first], until=lambda p: p is not None, polls=100)
    e._pending_opening, e._opener_prepared_for = None, frozenset()
    holes_tab = _players_tab("Pebble Beach", {}, tab=_TAB_OFF)
    p = await _run_setup_watch(e, [holes_tab, {"load_course": "Pebble Beach"}],
                               until=lambda p: p is not None and p.course == "Pebble Beach")
    assert p is not None and p.course == "Pebble Beach" and p.guessed
    assert not p.aired and not p.awaiting_load and p.roster_key == frozenset({"Mike", "Guesty"})
    prompts = len(e.live_llm.prompts)

    # A different guest on the tee (same league players): the guess doesn't fit, so the tee makes its own.
    e.current_par, e.current_course = 4, "Pebble Beach"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Other", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert len(e.live_llm.prompts) > prompts

    # The same roster on the tee airs the held opener with no tee-time call.
    e2 = _engine(tmp_path / "b")
    e2._last_setup_roster = (["MikeD", "Guesty"], ["MikeD", "Guesty"])
    await _run_setup_watch(e2, [holes_tab, {"load_course": "Pebble Beach"}],
                           until=lambda p: p is not None and p.course == "Pebble Beach")
    prompts = len(e2.live_llm.prompts)
    e2.current_par, e2.current_course = 4, "Pebble Beach"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Guesty", "400 yards", "E")])
    await e2.handle_round_start(RoundStartEvent(hud=tee))
    assert len(e2.live_llm.prompts) == prompts and e2._pending_opening is None


_JAY = League({
    "league_name": "Tuesday", "teams": [{"name": "Jay and Brian", "players": [{"name": "Jay"}, {"name": "Brian"}]}],
    "schedule": [{"week": 1, "course": "Pebble Beach", "format": "Scramble", "hole_count": 9, "start_hole": 1,
                  "end_date": "2099-01-01"}],
})


def _brian_up_with_ray():
    # The tee's list of who's still to play reads Jay as "ray".
    return Hud(player_text="Brian E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
               others=[OtherPlayer("ray", "400 yards", "E")])


async def test_a_tee_name_a_letter_off_a_setup_player_is_that_player(tmp_path):
    from commentator.models import RoundStartEvent

    # The setup screen read Brian and Jay: its roster still stands, so it's the league round.
    e = _engine_with(tmp_path, _JAY)
    e.current_par, e.current_course = 4, "Pebble Beach"
    e._played_setup = ("Pebble Beach", ["Brian", "Jay"], ["Brian", "Jay"], time.monotonic())
    await e.handle_round_start(RoundStartEvent(hud=_brian_up_with_ray()))
    assert e.round.is_league and set(e.round.roster) == {"Brian", "Jay"}
    # A league player's own name is never taken for another.
    assert e._tee_misreads(["Brian", "Jay"], ["Brian", "Kay"]) == ["Brian", "Jay"]


async def test_a_misread_guest_is_the_league_player_who_sets_up_and_the_round_is_league_again(tmp_path, monkeypatch):
    from commentator.models import RoundStartEvent

    # No setup screen read: Brian and a guest "ray" is practice. Jay's own first tee shot reads his
    # name: the guest who never hit was him (as "J0hn" would be John's), and once everyone's off the
    # tee it's the league round after all.
    e = _engine_with(tmp_path, _JAY)
    e.current_par, e.current_course = 4, "Pebble Beach"
    await e.handle_round_start(RoundStartEvent(hud=_brian_up_with_ray()))
    r = e.round
    assert not r.is_league and set(r.roster) == {"Brian", "ray"}
    kicks = []
    monkeypatch.setattr(e, "_squabbit_kick", lambda: kicks.append(r.is_league))
    e._note_player(_tee("Jay"))
    assert set(r.roster) == {"Brian", "Jay"} and not r.is_league   # (a third may be still to tee off)
    e._league_now(r)   # everyone's off the first tee
    assert misread_of("J0hn", "John") and not misread_of("John", "john")
    assert r.is_league and r.schedule["week"] == 1 and kicks == [True]

    # A round the players said was practice stays practice; so does one past its first hole.
    for case in ("kept", "hole 2"):
        e2 = _engine_with(tmp_path / case, _JAY)
        e2.current_par, e2.current_course = 4, "Pebble Beach"
        await e2.handle_round_start(RoundStartEvent(hud=_brian_up_with_ray()))
        if case == "kept":
            e2.round.make_practice()
        else:
            e2.round.seq = 2
        e2._note_player(_tee("Jay"))
        e2._league_now(e2.round)
        assert not e2.round.is_league


async def test_setup_watcher_skips_the_slots_when_the_players_tab_is_off(tmp_path):
    # Match Settings tab: the slot boxes land on lit settings widgets, but the PLAYERS tab is dark, so
    # the slots aren't even OCR'd (no labels as players, and no time spent reading them).
    frame = _players_tab("Pebble Beach", {1: "MikeD", 2: "Sarah"}, tab=_TAB_OFF)
    e = _engine(tmp_path)
    scr = _PixelSetupScreen([frame])
    p = await _run_setup_watch(e, None, until=lambda p: p is not None, polls=40, screen=scr)
    assert p is None
    assert not [n for n in scr.ocred if n.startswith("setup_slot")]


async def test_setup_watcher_ignores_frames_with_a_player_dropdown_open(tmp_path):
    # Slot 1's dropdown is open and its list spills over slot 5, where an entry (a league player!)
    # sits right where slot 5's name would. That frame must not count; once the list closes, the
    # real roster (MikeD + a guest) is read and front-loaded.
    dropdown = _players_tab("Augusta National", {1: "MikeD"}, setup_slot_5=_LIST)
    dropdown["setup_slot_5"] = "Sarah"
    picked = _players_tab("Augusta National", {1: "MikeD", 2: "Guesty"})
    e = _engine(tmp_path)
    p = await _run_setup_watch(e, [dropdown], until=lambda p: p is not None, polls=40)
    assert p is None and not e._opener_prepared_for   # nothing front-loaded off the open list
    p = await _run_setup_watch(e, [dropdown, picked, picked, {"load_course": "Augusta National"}],
                               until=lambda p: p is not None and p.aired)
    assert p is not None and p.aired
    assert p.roster_key == frozenset({"Mike", "Guesty"})


async def test_a_name_misread_for_one_frame_goes_once_its_slot_reads_empty(tmp_path):
    # As seen live: one frame read a closing dropdown's leftovers in slot 6 as a pill holding "KY";
    # the next showed slot 6 empty, then the players clicked on to MATCH SETTINGS before a third
    # PLAYERS frame. An empty slot isn't an OCR dropout: KY goes at once, not after a repeat.
    phantom = _players_tab("Pebble Beach", {1: "MikeD", 2: "Sarah", 6: "KY"})
    clean = _players_tab("Pebble Beach", {1: "MikeD", 2: "Sarah"})
    match = _players_tab("Pebble Beach", {}, tab=_TAB_OFF, setup_match_tab=_TAB_ON)
    e = _engine(tmp_path)
    p = await _run_setup_watch(e, [phantom, clean, match, {"load_course": "Pebble Beach"}],
                               until=lambda p: p is not None and p.aired)
    assert p is not None and p.aired and p.roster_key == frozenset({"Mike", "Sarah"})

    # A pill still there that just didn't OCR, though, is a dropout: the roster keeps its player.
    dropout = _players_tab("Pebble Beach", {1: "MikeD", 2: "Sarah", 6: ""})
    full = _players_tab("Pebble Beach", {1: "MikeD", 2: "Sarah", 6: "Guesty"})
    e = _engine(tmp_path / "b")
    p = await _run_setup_watch(e, [full, dropout, match, {"load_course": "Pebble Beach"}],
                               until=lambda p: p is not None and p.aired)
    assert p is not None and p.aired and p.roster_key == frozenset({"Mike", "Sarah", "Guesty"})


async def test_a_players_tab_shown_briefly_between_slow_polls_is_still_read(tmp_path):
    import time

    from PIL import Image

    # As seen live: the setup screen's first frame is mid fade-in (PLAYERS not lit yet), reading it
    # takes ~a second, and by the next poll the player has clicked on to MATCH SETTINGS. Only the quick
    # PLAYERS-tab sampler saw the names; the opener over the load must still be for them.
    fading = {"setup_course": "Play Pebble Beach", "tones": {"setup_players_tab": Tone(120, 120, 0.0)}}
    players = _players_tab("Pebble Beach", {1: "MikeD", 2: "Sarah"})
    match = _players_tab("Pebble Beach", {}, tab=_TAB_OFF, setup_match_tab=_TAB_ON)
    loading = {"load_course": "Pebble Beach"}

    class Timed(_PixelSetupScreen):
        def __init__(self):
            super().__init__([])
            self.t0, self.slow = time.monotonic(), True

        def setup_frame(self):
            t = time.monotonic() - self.t0
            return fading if t < 0.35 else players if t < 0.9 else match if t < 2.0 else loading

        def region(self, name):
            return name

        def grab(self, region):
            return Image.new("L", (4, 4), int(self.region_tones([region], self.setup_frame())[region].mean))

        def read_region_lines_cached(self, names, image, cache):
            if self.slow and image is fading:
                self.slow = False
                time.sleep(0.9)
            return super().read_region_lines_cached(names, image, cache)

    e = _engine(tmp_path)
    p = await _run_setup_watch(e, None, until=lambda p: p is not None and p.aired, polls=400, screen=Timed())
    assert p is not None and p.aired and p.roster_key == frozenset({"Mike", "Sarah"})


async def test_an_older_players_tab_sample_does_not_undo_a_newer_read(tmp_path):
    import time

    # The sampler caught MikeD + Sarah; the watch then read the PLAYERS tab itself with Guesty swapped
    # in, and the player clicked on to another tab. The older sample mustn't put Sarah back.
    old = _players_tab("Pebble Beach", {1: "MikeD", 2: "Sarah"})
    new = _players_tab("Pebble Beach", {1: "MikeD", 2: "Guesty"})
    other = _players_tab("Pebble Beach", {}, tab=_TAB_OFF)
    e = _engine(tmp_path)
    e._players_snap = (time.monotonic(), old, old["tones"])
    p = await _run_setup_watch(e, [new, new, other, other, {"load_course": "Pebble Beach"}],
                               until=lambda p: p is not None and p.aired)
    assert p is not None and p.aired and p.roster_key == frozenset({"Mike", "Guesty"})


async def test_a_players_tab_sample_from_another_course_is_not_used(tmp_path):
    import time

    # A sample from the Augusta setup, then a quick switch to Pebble Beach whose PLAYERS tab is never
    # seen: Augusta's players aren't taken as Pebble's.
    augusta = _players_tab("Augusta National", {1: "MikeD", 2: "Sarah"})
    other = _players_tab("Pebble Beach", {}, tab=_TAB_OFF)
    e = _engine(tmp_path)
    e._players_snap = (time.monotonic(), augusta, augusta["tones"])
    p = await _run_setup_watch(e, [other, other, {"load_course": "Pebble Beach"}],
                               until=lambda p: p is not None and p.aired, polls=150)
    assert p is None or not p.aired


def test_setup_slot_name_rejects_the_empty_slot_entry():
    from commentator.engine import _setup_slot_name, _slot_state

    assert _setup_slot_name(["Empty Slot"]) is None and _setup_slot_name(["Toby"]) == "Toby"
    assert [_slot_state(t) for t in (_PILL, _EMPTY, _LIST)] == ["filled", "empty", "list"]


def test_gspro_3_59_setup_screen_tones_and_regions():
    """GSPro 3.59's setup screen, its tones measured on 3.59.11 captures: the selected tab is a blue
    underline and a filled name pill is a dark team colour. The booth picks its regions from the
    version GSPro logs, keeping any region the config sets itself."""
    from commentator.config import DEFAULT_REGIONS, NEW_UI_REGIONS, Region, ScreenConfig
    from commentator.engine import _HOLES_TAB_LIT, _nines_picked, _setup_slot_name, _slot_state, _tab_lit, gspro_ui
    from commentator.screen import Screen

    tab_on, tab_off = Tone(64, 71, 0.0, blue=0.6, color=0.6), Tone(35, 31, 0.0)
    red_pill, empty, dropdown = Tone(69, 62, 0.03, color=0.96), Tone(21, 21, 0.0), Tone(149, 238, 0.59)
    assert _tab_lit(tab_on, _HOLES_TAB_LIT) and not _tab_lit(tab_off, _HOLES_TAB_LIT)
    assert [_slot_state(t) for t in (red_pill, empty, dropdown)] == ["filled", "empty", "list"]
    box_on, box_off = Tone(228, 254, 0.86), Tone(66, 66, 0.0, color=0.29)
    assert _nines_picked({"setup_holes_tab": tab_on, "setup_front9_box": box_off, "setup_back9_box": box_on}) == (10, 9)
    assert _setup_slot_name(["Empty  Slot"]) is None   # an added pill with no player picked

    assert gspro_ui("3.59.11 PUBLIC BETA") == "new" and gspro_ui("3.1.6.20") == "classic"
    # The version line not read yet: 3.59 writes Player.log, 3.1 output_log.txt.
    assert gspro_ui(None, r"C:\Users\x\AppData\LocalLow\GSPro\GSPro\Player.log") == "new"
    assert gspro_ui(None, "C:/GSPro/GSPro_Data/output_log.txt") == "classic"

    mine = Region(left=0.1, top=0.1, width=0.1, height=0.05)
    sc = Screen(ScreenConfig(regions={"setup_slot_2": mine}, regions_new={"setup_slot_3": mine}))
    assert sc.region("setup_slot_1") == DEFAULT_REGIONS["setup_slot_1"]
    sc.ui = "new"
    assert sc.region("setup_slot_1") == NEW_UI_REGIONS["setup_slot_1"]
    # A 3.1 box doesn't apply where 3.59 moved it; 3.59's own list does.
    assert sc.region("setup_slot_2") == NEW_UI_REGIONS["setup_slot_2"]
    assert sc.region("setup_slot_3") == mine
    assert sc.region("setup_course") == DEFAULT_REGIONS["setup_course"]   # didn't move


async def test_setup_watcher_without_a_pixel_probe_trusts_league_players_only(tmp_path):
    # A screen that can't probe pixels falls back to the league roster alone: the guest is dropped.
    frame = {"setup_course": "Play Augusta National", "setup_slot_1": "MikeD", "setup_slot_2": "Sarah",
             "setup_slot_3": "Guesty"}

    class NoProbe(_PixelSetupScreen):
        setup_frame = None
        region_tones = None

        def grab_and_read(self, names):
            r = self.reads[min(self.i, len(self.reads) - 1)]
            self.i += 1
            return r, {n: r.get(n, "") for n in names}

    e = _engine(tmp_path)
    p = await _run_setup_watch(e, None, until=lambda p: p is not None, polls=200, screen=NoProbe([frame, frame]))
    assert p is not None
    assert p.roster_key == frozenset({"Mike", "Sarah"})


async def test_tee_opener_with_no_league_calls_players_by_gspro_name(tmp_path):
    from commentator.league import League
    from commentator.models import RoundStartEvent

    e = _engine_with(tmp_path, League({}))
    e.current_par = 4
    e.current_course = "Pebble Beach"
    tee = Hud(player_text="Alex E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Jamie", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    assert e.round is not None and not e.round.is_league
    assert next(tmp_path.glob("transcript-*.txt")).read_text().strip()   # an opener was spoken


def test_league_file_is_optional():
    from commentator.league import League

    lg = League.load(None)
    assert lg.players == [] and lg.match_player("Anyone") is None and lg.prompt_text() == "(none)"
    assert Config().league_file is None
    with pytest.raises(FileNotFoundError):
        League.load("data/no-such-league.json")   # a typo'd path is an error, not a silent no-league


def test_golf_news_parses_rss_and_cleans_html():
    from commentator.news import GolfNews

    rss = """<?xml version="1.0"?><rss version="2.0"><channel><title>ESPN Golf</title>
    <item><title>Scheffler wins the Masters</title>
      <description><![CDATA[<p>A  wire-to-wire win.</p>]]></description></item>
    <item><title>Rory misses the cut</title><description>A rough two days.</description></item>
    </channel></rss>"""
    items = GolfNews(["x"])._parse(rss, "espn.com")
    assert [h.title for h in items] == ["Scheffler wins the Masters", "Rory misses the cut"]
    assert items[0].summary == "A wire-to-wire win."  # tags stripped, whitespace collapsed
    assert "espn.com" in items[0].as_fact() and "Masters" in items[0].as_fact()


class _NewsLLM:
    """Answers the news call with a held, two-line aside."""

    def __init__(self, reply: str = "Fair enough, but a field like that needs a proper villain, Nigel.",
                 opening: str = "I read that Scheffler won by five, and nobody got close."):
        self.prompts: list[str] = []
        self.reply, self.opening = reply, opening
        self.provider, self.model = "fake", "fake"

    async def complete_json(self, system, user, schema, images=None):
        from commentator.llm.base import LLMResult
        self.prompts.append(user)
        lines = [{"speaker": "pbp", "text": self.opening},
                 {"speaker": "color", "text": self.reply}]
        return LLMResult(text=json.dumps({"lines": lines, "trigger": "big_drive",
                                          "tie_in": "Speaking of big hitters, Scheffler won by five."}),
                         input_tokens=100, output_tokens=20)


def _news_engine(tmp_path, llm):
    from commentator.news import GolfNews, Headline

    e = _engine(tmp_path)
    e.news_llm = llm
    e.news = GolfNews(["x"])
    e.news.headlines = [Headline("Scheffler wins by five", "Scottie Scheffler won by five shots on Sunday.",
                                 "espn.com")]
    return e


async def test_news_asides_are_written_and_voiced_at_round_start(tmp_path):
    from types import SimpleNamespace

    llm = _NewsLLM()
    e = _news_engine(tmp_path, llm)
    r = SimpleNamespace(holes=9, seq=1, ended=False, is_league=False, is_tournament=False)
    e.round = r
    await e._prepare_news(r)
    assert "Scheffler won by five shots" in llm.prompts[0]   # the real story, fed in verbatim
    [bit] = e._news_bits
    assert bit.trigger == "big_drive" and bit.tie.text.startswith("Speaking of big hitters")
    assert len(bit.lines) == 2 and len(bit.audio) == 2


async def test_an_empty_reply_is_retried_then_the_aside_dropped(tmp_path):
    from types import SimpleNamespace

    llm = _NewsLLM(reply="Absolutely, Nigel.")
    e = _news_engine(tmp_path, llm)
    r = SimpleNamespace(holes=9, seq=1, ended=False, is_league=False, is_tournament=False)
    e.round = r
    await e._prepare_news(r)
    assert len(llm.prompts) == 2 and e._news_bits == []


async def test_a_news_line_too_long_to_air_whole_is_retried_not_cut_to_its_teaser(tmp_path):
    from types import SimpleNamespace

    # 10-21: cut back to its last full sentence under the word cap, Nigel's line aired as just
    # "Interesting bit of news this morning, Duke." with the story gone.
    llm = _NewsLLM(opening="Interesting bit of news this morning, Duke. Scottie Scheffler won by five shots on "
                           "Sunday at Augusta and nobody else in that field got anywhere close.")
    e = _news_engine(tmp_path, llm)
    e.cfg.commentary.aside_max_words = 18
    r = SimpleNamespace(holes=9, seq=1, ended=False, is_league=False, is_tournament=False)
    e.round = r
    await e._prepare_news(r)
    assert len(llm.prompts) == 2 and "at most 18 words" in llm.prompts[1] and e._news_bits == []


async def test_a_news_aside_gets_more_words_than_a_live_line(tmp_path):
    from types import SimpleNamespace

    # 23 words: over the 18-word live cap, which retried and dropped most news asides.
    llm = _NewsLLM(opening="Scottie Scheffler won by five shots on Sunday, Duke, and nobody else got close. "
                           "Interesting bit of news this morning, I must say.")
    e = _news_engine(tmp_path, llm)
    e.cfg.commentary.max_words_per_line = 18
    r = SimpleNamespace(holes=9, seq=1, ended=False, is_league=False, is_tournament=False)
    e.round = r
    await e._prepare_news(r)
    assert len(llm.prompts) == 1 and "up to 30 words" in llm.prompts[0]
    assert e._news_bits and e._news_bits[0].lines[0].text.endswith("I must say.")


async def test_a_news_story_isnt_told_again_to_anyone_who_heard_it(tmp_path):
    from types import SimpleNamespace

    def _round(*players):
        return SimpleNamespace(holes=9, seq=1, ended=False, is_league=False, is_tournament=False,
                               sides=[SimpleNamespace(players=[p]) for p in players])

    e = _news_engine(tmp_path, llm := _NewsLLM())
    e.cfg.news.banter_rate = 1.0
    e.speech.is_idle = lambda: True
    e.round = r = _round("Tony", "Sarah")
    await e._prepare_news(r)
    r.seq, e._shot_seq = 6, 1
    assert await e._news_after_shot({"seq": 1, "tags": [], "routine": True})
    assert e.store.news_heard(["Sarah"]) == {"Scheffler wins by five"}

    e.round = r = _round("Tony", "Mike")             # Tony heard it, so nobody in this round gets it
    await e._prepare_news(r)
    assert e._news_bits == []
    e.round = r = _round("Mike", "Dave")             # nobody here has heard it
    llm.opening, llm.reply = "Scheffler won on Sunday, by five shots.", "Nobody else got near him, Nigel."
    await e._prepare_news(r)
    assert [b.title for b in e._news_bits] == ["Scheffler wins by five"]
    r.seq, e._news_aired = 6, []                       # a new round starts with no asides aired
    r.sides.append(SimpleNamespace(players=["Sarah"]))   # named mid-round, and she's heard it
    assert not await e._news_after_shot({"seq": 1, "tags": [], "routine": True})
    assert e._news_bits == []


def test_a_held_aside_waits_for_its_shot_and_asides_are_spaced(tmp_path):
    from types import SimpleNamespace

    from commentator.engine import PreparedNews
    from commentator.models import Line

    e = _engine(tmp_path)
    e.rng = random.Random(0)
    e.cfg.news.banter_rate = 1.0
    held = PreparedNews("long", "big_drive", [Line("pbp", "a"), Line("color", "b")], [None, None],
                        Line("pbp", "tie"), None)
    plain = PreparedNews("plain", None, [Line("pbp", "c"), Line("color", "d")], [None, None])
    e._news_bits = [held, plain]
    e.round = SimpleNamespace(holes=9, seq=3, ended=False)
    routine = {"tags": [], "routine": True}
    assert e._news_pick({"tags": ["monster_carry"], "routine": False}) == (held, True)
    assert e._news_pick(routine) == (plain, False)
    assert e._news_pick({"tags": ["in_rough"], "routine": False}) is None   # neither routine nor its shot
    e._news_bits = [held]
    assert e._news_pick(routine) is None             # held for its shot early in the round...
    e.round.seq = 6
    assert e._news_pick(routine) == (held, False)    # ...and takes any quiet moment late on
    e._news_aired = [5]
    assert e._news_pick({"tags": ["monster_carry"], "routine": False}) is None   # too soon after the last
    e._news_aired, e.round.seq = [], 1
    assert e._news_pick({"tags": ["monster_carry"], "routine": False}) is None   # never the first hole
    e.round.seq = 8
    assert e._news_pick({"tags": ["monster_carry"], "routine": False}) is None   # nor the last two


def test_teaser_stories_are_skipped():
    from commentator.news import Headline

    teaser = Headline("How the U.S. won the Presidents Cup", "What were the keys to the comeback? Who stepped "
                      "up when needed? And what does it mean for the U.S. heading into the Ryder Cup in Ireland?", "espn.com")
    listicle = Headline("Top takeaways", "Here are some of the main takeaways from LIV Golf's bankruptcy "
                        "filings, including its plans for player compensation.", "espn.com")
    real = Headline("Zalatoris to have surgery", "Will Zalatoris said he will undergo spinal fusion surgery "
                    "next month and will miss all of 2027.", "espn.com")
    assert not teaser.substantive() and not listicle.substantive() and real.substantive()


def test_block_repeats_toggle(tmp_path):
    from commentator.models import Line

    e = _engine(tmp_path)
    e.state.record_lines([Line("pbp", "What a week it has been out on tour lately.")])
    dup = [Line("color", "What a week it has been out on tour lately.")]
    # On (default): the repeated phrasing is rejected.
    assert e.cfg.commentary.block_repeats
    good, problems = e._grounded(list(dup), "", mode="result")
    assert not good and problems
    # Off: the same line is allowed through.
    e.cfg.commentary.block_repeats = False
    good, problems = e._grounded(list(dup), "", mode="result")
    assert good and not problems


def test_spelled_out_numbers_in_the_notes_are_allowed():
    notes = "storylines: Shed Heads are five points off the lead."
    assert check_line("They're five points back.", "", notes).ok
    assert not check_line("They're six points back.", "", notes).ok


def _workbook(path, year, teams, standings, results, table):
    import datetime

    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Schedule"
    ws.append(["Week", "Course", "Format", "Holes", "Men's Tee", "End Date", "CTP"])
    ws.append([1, "Bethpage Black", "Scramble", "Front 9", "Red", datetime.datetime(year, 12, 6), "3, 8"])
    ws.append([2, "Riviera", "Alternate", "18 Holes", "Green", datetime.datetime(year, 12, 6), "14,16"])
    ws.append([None, "All weeks play with:"])
    ws.append([None, "Pins: Thursday\nGimme/Auto Putt: 4'", "Wind: No Wind"])
    t = wb.create_sheet("Teams")
    t.append(["Team Name", "Player Name", "Email"])
    for number, players in teams.items():
        for p in players:
            t.append([number, p, "someone@example.com"])
    r = wb.create_sheet("Results")
    r.append(["Week", "Player", "CTP", "Week Winner"])
    for row in results:
        r.append(row)
    s = wb.create_sheet("Standings")
    s.append(["Team"] + [f"Week {i}" for i in range(1, 13)] + ["Adjusted Final"])
    for label, cum in standings.items():
        s.append([label] + cum + [None] * (12 - len(cum)) + [None])
    s.append(["CTP - $20pp"])
    s.append(["Weekly Place", "Points awarded"])
    for i, pts in enumerate(table, 1):
        s.append([["1st", "2nd", "3rd", "4th"][i - 1], pts])
    wb.save(path)


def test_import_league_builds_league_and_history(tmp_path):
    pytest.importorskip("openpyxl")
    import json

    from commentator.history import History
    from commentator.league_import import place_for, run_import

    assert place_for(55, [60, 50, 40]) == (1, True) and place_for(40, [60, 50, 40]) == (3, False)
    teams = {"Team 1": ["Alex Rivera", "Jamie Avery"], "Team 2": ["Robin Delgado", "Robin Avery"]}
    _workbook(tmp_path / "2025.xlsx", 2025, teams, {"Alex/Jamie": [60, 105], "Robin D/Robin A": [45, 105]},
              [[1, "Alex", None, 35], [1, "Jamie", 20, 35], [2, "Robin", 20, None]], [60, 45])
    _workbook(tmp_path / "2026.xlsx", 2026, {"Team 1": ["Alex Rivera", "Jamie Avery"], "Team 2": ["Dana Rivera", "Casey Avery"]},
              {"Alex/Jamie": [], "Dana/Casey": []}, [], [70, 60])
    league_out, hist_out = tmp_path / "league.json", tmp_path / "history.json"
    league_out.write_text(json.dumps({"teams": [{"number": "Team 1", "players": [
        {"name": "Alex Rivera", "handicap": 14.2, "gspro_name": "AlexR", "notes": "built the booth"}]}],
        "storylines": ["kept"]}))
    league, hist = run_import(str(tmp_path / "2026.xlsx"), [str(tmp_path / "2025.xlsx")], str(league_out), str(hist_out))
    alex = league["teams"][0]["players"][0]
    assert (alex["handicap"], alex["gspro_name"], alex["notes"]) == (14.2, "AlexR", "built the booth")
    assert league["storylines"] == ["kept"] and league["ctp_prize"] == 20
    assert league["teams"][0]["name"] == "Alex and Jamie" and "Alex/Jamie" in league["teams"][0]["aliases"]
    assert "email" not in json.dumps(league).lower() and "example.com" not in hist_out.read_text()
    assert league["schedule"][1]["hole_count"] == 18 and league["schedule"][0]["ctp_holes"] == [3, 8]
    assert "Gimme/Auto Putt: 4'" in league["gspro_settings"]

    past = next(s for s in hist["seasons"] if s["year"] == 2025)
    alex_jamie = next(t for t in past["teams"] if t["label"] == "Alex/Jamie")
    assert [w["place"] for w in alex_jamie["weeks"]] == [1, 2] and alex_jamie["rank"] == 1 and alex_jamie["rank_tied"]
    # "Robin" is ambiguous in 2025, so that row's CTP isn't credited to either Robin.
    assert [a["player"] for a in past["awards"] if a["kind"] == "ctp"] == ["Jamie Avery"]

    h = History.load(hist_out)
    facts = " ".join(h.team_facts("Alex and Jamie", ["Alex Rivera", "Jamie Avery"], "scramble", "Bethpage Black"))
    assert "won the league in 2025, so they're the defending champions" in facts
    assert "1st at Bethpage Black in 2025" in facts and "Jamie Avery has won 1 closest-to-the-pin prize" in facts
    new = " ".join(h.team_facts("Dana and Casey", ["Dana Rivera", "Casey Avery"]))
    assert "new pairing" in new and "Dana Rivera is new to the league" in new
    assert h.standings_facts("Alex and Jamie", ["Alex Rivera", "Jamie Avery"]) == [
        "No 2026 league weeks have been recorded yet."]


def test_schedule_week_comes_from_the_course():
    league = League({"teams": [], "schedule": [
        {"week": 4, "course": "Sheep Ranch", "end_date": "2027-01-03"},
        {"week": 5, "course": "Pine Valley", "end_date": "2027-01-24"},
        {"week": 12, "course": "Sand Valley", "end_date": "2027-03-28"},
        {"week": 3, "course": "The Ancient Course", "gspro_course": "St Andrews Old", "end_date": "2027-01-03"},
    ]})
    assert league.schedule_entry("2026-12-01", "Sand Valley Golf Resort")["week"] == 12
    assert league.schedule_entry("2026-12-01", "Pine Valley GC")["week"] == 5
    assert league.schedule_entry("2026-12-01", "PINE VALLEV")["week"] == 5          # an OCR slip
    assert league.schedule_entry("2026-12-01", "ALPINE VALLEY") is None             # a different course
    assert league.schedule_entry("2026-12-01", "St Andrews Old")["week"] == 3
    assert league.schedule_entry("2026-12-01", "Wynn Golf Club") is None


def test_ctp_hole_is_flagged_and_tee_shot_finish_recorded(tmp_path):
    e = _engine(tmp_path)
    e.round = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course=None, scheduled_format="best ball",
                    start_hole=1, schedule={"ctp_holes": [3]})
    e.round.seq = 3
    assert "closest-to-the-pin" in e._ctp_facts(1)[0]
    facts = e._ctp_facts(2, Hud(lie="green", to_pin="14 feet 2 inches"), "Mike")
    assert "14 feet 2 inches" in facts[0]
    e._ctp_facts(2, Hud(lie="green", to_pin="31 feet"), "Sarah")
    assert "Closest to the pin today on hole 3: Mike, 14 feet 2 inches" in " ".join(e.round.closing_facts([], {}))
    e.round.seq = 2
    assert e._ctp_facts(1) == []


async def _log_round(tmp_path, holes=9):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e.cfg.commentary.closer = False
    e.cfg.commentary.opener = False
    e.cfg.commentary.round_holes = holes
    e.current_course = "Somewhere Else"   # off the league schedule: the configured hole count applies
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400 yards")))
    return e, e.round


def _queued(e):
    out = []
    while not e._events.empty():
        out.append(e._events.get_nowait())
    return out


async def test_a_tee_shot_struck_just_before_the_round_starts_is_its_opening_shot(tmp_path):
    from commentator.models import RoundStartEvent, Shot, ShotEvent

    # A round quit and restarted: the first drive goes before the setup read that starts the round.
    e = _engine(tmp_path)
    e.cfg.commentary.closer = e.cfg.commentary.opener = False
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards", lie="tee")
    drive = ShotEvent(shot=Shot(club="DR", carry=250.0), hud_hint=tee, impact_hud_hint=tee)
    e.state.current_hole = "par 4, 400 yards"   # the banner's number not read yet
    e._capture_impact(drive)
    await e.handle_round_start(RoundStartEvent(hud=tee))
    e.state.current_hole = "Hole 1, par 4, 400 yards"   # the round numbered its opening hole
    await e.handle_shot(drive)
    rec = e.state.shots[-1]
    assert (rec.round_id, rec.hole_seq, rec.shot_number) == (e.round.id, 1, 1)
    assert rec.hole == "Hole 1, par 4, 400 yards"


async def test_an_opening_tee_shot_with_no_setup_read_before_it_is_the_rounds_by_gspros_log(tmp_path):
    from commentator.models import RoundStartEvent, Shot, ShotEvent
    from commentator.sources.gspro_log import LogEvent, parse_events

    # Straight on from the last round: the first drive goes before any setup read of the new course.
    async def drive(previous_score):
        (tmp_path / str(previous_score)).mkdir()
        e = _engine(tmp_path / str(previous_score))
        e.cfg.commentary.closer = e.cfg.commentary.opener = False
        for ev in parse_events("Loading course Longbow GC\n"):
            e.gspro.apply(ev)
        e.gspro.apply(LogEvent("shot_fired"))
        blank = Hud()
        shot = ShotEvent(shot=Shot(club="9I", carry=90.0), hud_hint=blank, impact_hud_hint=blank)
        e.state.current_hole = "Hole 7, par 3, 129 yards"
        e._capture_impact(shot)
        for ev in parse_events(f"ActivePlayer: 0  currentHole: 6  strokes: 1  Previous Score: {previous_score}\n"):
            e.gspro.apply(ev)
        tee = Hud(player_text="MikeD E Shot 1 129 YDS", shot_number=1, score_to_par="E", to_pin="129 yards", lie="tee")
        await e.handle_round_start(RoundStartEvent(hud=tee))
        await e.handle_shot(shot)
        return e.state.shots[-1].round_id, e.round.id

    rid, round_id = await drive(0)
    assert rid == round_id
    assert (await drive(1))[0] is None   # a later stroke on the hole isn't its opening shot


async def test_a_rounds_shots_keep_its_course_when_a_hole_box_read_cuts_it_short(tmp_path):
    from commentator.models import Shot, ShotEvent

    e = _engine(tmp_path)
    e.cfg.commentary.closer = e.cfg.commentary.opener = False
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards", lie="tee")
    e.state.current_hole, e.current_course = "Hole 2, par 4, 400 yards", "Cochecho Country C"

    async def drive():
        await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=250.0), hud_hint=tee))
        return e.store.db.execute("SELECT course FROM shots ORDER BY id DESC").fetchone()[0]

    assert await drive() == "Cochecho Country C"   # no round: the screen's read is all there is
    e.round = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Cochecho Country Club",
                    scheduled_format=None)
    assert await drive() == "Cochecho Country Club"
    # So do its holes' tees and pins, logged as it completes on a hole whose read was cut short.
    e.gspro.layouts += 1
    e.gspro.layout_holes = [{"par": 4, "played": True, "tee": (0.0, 2.0, 0.0), "pin": (10.0, 1.0, 300.0),
                             "waypoint": None}]
    e._check_log_round()
    assert [x[0] for x in e.store.db.execute("SELECT course FROM hole_layouts")] == ["Cochecho Country Club"]
    # After it ended: still its course for a cut-short read of it, but another course's round (its
    # start missed) keeps that course.
    e.round.ended = True
    for n, read in enumerate(("Cochecho Country", "Bethpage Black"), 1):
        e.current_course = read
        e.gspro.layouts += 1
        e.gspro.layout_holes = [dict(e.gspro.layout_holes[0], pin=(10.0 + n, 1.0, 300.0))]
        e._check_log_round()
    assert [x[0] for x in e.store.db.execute("SELECT course FROM hole_layouts ORDER BY id")] == [
        "Cochecho Country Club", "Cochecho Country Club", "Bethpage Black"]


async def test_range_keeps_the_booth_off(tmp_path):
    from commentator.models import Shot, ShotEvent

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e.gspro.mode = "range"
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    assert not e._is_round_start(tee)
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=150.0)))
    assert e.store.db.execute("SELECT COUNT(*) FROM shots").fetchone()[0] == 0
    assert e.state.shots == [] and e._shot_seq == 0   # never reached the reaction pipeline
    # Off the range (back to the menus, then a course), a fresh tee opens a round again.
    e.gspro.mode = "course"
    assert e._is_round_start(tee)


async def test_a_skill_test_keeps_the_booth_off(tmp_path):
    from commentator.models import Shot, ShotEvent

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    # A custom round on a real course, after a Go to Range from a course (its own range): still a drill.
    e.gspro.mode, e.gspro.skill_test, e.gspro.custom_round, e.gspro.own_range = "course", True, True, True
    tee = Hud(player_text="Bob E Shot 1 90 YDS", shot_number=1, score_to_par="E", to_pin="90 yards")
    assert not e._is_round_start(tee) and e._on_range_by_log()
    await e.handle_shot(ShotEvent(shot=Shot(club="LW", carry=88.0)))
    assert e.store.db.execute("SELECT COUNT(*) FROM shots").fetchone()[0] == 0
    assert e.state.shots == [] and e._shot_seq == 0
    e.gspro.leave_skill_test()
    assert e._is_round_start(tee)
    # One the feed held back, struck in it but come after its End Round, is the drill's all the same.
    await e.handle_shot(ShotEvent(shot=Shot(club="LW", carry=91.0), skill_test=True))
    assert e.store.db.execute("SELECT COUNT(*) FROM shots").fetchone()[0] == 0 and e._shot_seq == 0


async def test_practice_mode_keeps_the_booth_off(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from commentator.models import Shot, ShotEvent

    e = _engine(tmp_path)
    toolbar = "自 T 口 ROUND QUICK EDIT CTP"   # GSPro's practice toolbar where the player box goes
    e._note_practice("DRIVING RANGE DISTANCE QUICK CTP", None)   # the range's own toolbar isn't practice
    assert not e._practice
    # The first swing, before a HUD poll saw the toolbar: the impact read finds it, and nothing is kept.
    e.screen = SimpleNamespace(last_read_seconds=0.0)
    e.cfg.screen.ocr = False
    shot = ShotEvent(shot=Shot(club="DR", carry=60.0))
    shot.impact_read = asyncio.get_running_loop().create_future()
    shot.impact_read.set_result((Hud(player_text=toolbar), None))
    await e.handle_shot(shot)
    assert e._practice
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=20.0)))
    assert e.store.db.execute("SELECT COUNT(*) FROM shots").fetchone()[0] == 0
    assert e.state.shots == [] and e._shot_seq == 1   # the second never got a number at all
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    assert not e._is_round_start(tee)
    e._note_practice("", None)   # the menus on the way out: still the last word
    assert e._practice
    # A swing (none read at impact yet, as the connector's come) whose own read shows a round's player
    # box ends practice and is played.
    e.cfg.screen.ocr = True

    async def blank(*a, **k):
        return Hud()
    e.screen.read_hud_async = blank
    reads = []

    async def read(tag):
        reads.append(tag)
        return tee, None
    e._read_impact_hud = read
    await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=250.0)))
    assert reads == ["[practice check]"]   # read once, and that read kept for the shot
    assert not e._practice and e._shot_seq == 2 and e._is_round_start(tee)


async def test_a_tee_shot_struck_while_the_log_says_its_courses_range_is_kept(tmp_path, monkeypatch):
    import asyncio
    import time

    from commentator.models import Shot, ShotEvent
    from commentator.sources.gspro_log import LogEvent, parse_events

    # Tee Off from a course's own range logs nothing, so a quick drive comes in as a range shot. GSPro's
    # score line for it (the range logs none) makes it the course's.
    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e._follower = type("Follower", (), {"primed": True})()
    for ev in parse_events("GSPro Version: 3.1.6.20\nSelected Course: yorkgc_gsp\nLoading course Practice\n"):
        e.gspro.apply(ev)

    async def range_swing(score_line: bool):
        e.gspro.apply(LogEvent("shot_fired"))
        task = asyncio.create_task(e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=250.0))))
        await asyncio.sleep(0.3)
        if score_line:
            for ev in parse_events("ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n"):
                e.gspro.apply(ev)
        else:
            e.gspro.end_round()   # a real range shot, then off the range
        await asyncio.wait_for(task, 10)

    await range_swing(score_line=False)
    assert e._shot_seq == 0
    e.state.current_hole, e.current_par = "Hole 2, par 3, 196 yards", 3   # the last round's, before the range
    # The last round over and still held (its sign-off a minute ago): the drive begins a new one.
    e.round = Round(league=e.league, gspro_players=["Josh"], course="York Golf Club", scheduled_format=None)
    e.round.ended, e._round_ended_at, e._shots_at_round_end = True, time.monotonic(), e.gspro.fires
    for ev in parse_events("Selected Course: yorkgc_gsp\nLoading course Practice\n"):
        e.gspro.apply(ev)
    # A swing GSPro never played (no fire as it was struck) can't claim the real drive's fire after it.
    patch_engine(monkeypatch, "UNPLAYED_SHOT_WAIT_SECONDS", 0.2)
    e.gspro._fire_at = {n: t - 10 for n, t in e.gspro._fire_at.items()}   # the range shot was a while ago
    phantom = asyncio.create_task(e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=3.0))))
    await asyncio.sleep(0.4)
    await range_swing(score_line=True)
    await asyncio.wait_for(phantom, 10)
    assert e.gspro.mode == "course" and e._shot_seq == 1 and len(e.state.shots) == 1
    assert e.state.shots[0].shot.carry == 250.0
    assert e.state.shots[0].hole == "Hole 1"   # the course's opening tee, not the last round's hole 2
    # Its shot 2 on screen can't open a round (not shot 1), so the booth joins the round at that setup.
    second = Hud(player_text="Josh E Shot 2 75 YDS", shot_number=2, score_to_par="E", to_pin="75 yards")
    assert not e._after_round(second) and e._should_join(second)
    assert e._should_join(second)   # still, should that setup be dropped before it joined
    from commentator.models import RoundStartEvent
    await e.handle_round_start(RoundStartEvent(hud=second, joined=True))
    joined = e.round
    assert not joined.ended and not e._should_join(second)
    drive = e.state.shots[0]
    assert (drive.round_id, drive.hole_seq) == (joined.id, 1)   # recorded before the join, and the round's
    await e.handle_round_start(RoundStartEvent(hud=second, joined=True))   # a second setup's, queued
    assert e.round is joined
    # GSPro 3.59 sends the shot after the ball stops: its score line has the log on the course before the
    # booth sees the shot, and that line alone is the new round's word.
    joined.ended, e._round_ended_at = True, time.monotonic()
    for ev in parse_events("Selected Course: yorkgc_gsp\nLoading course Practice\n"):
        e.gspro.apply(ev)
    e.gspro.apply(LogEvent("shot_fired"))
    for ev in parse_events("ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n"):
        e.gspro.apply(ev)
    assert e.gspro.mode == "course" and not e._after_round(second) and e._should_join(second)


def test_a_round_started_after_a_drive_off_its_courses_range_takes_the_drive(tmp_path):
    from commentator.sources.gspro_log import LogEvent, parse_events

    # Two players: the first drove off the course's own range before the booth saw the tee, and the
    # second's opening tee starts the round normally. The drive, recorded with no round, is its.
    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    for ev in parse_events("Selected Course: yorkgc_gsp\nLoading course Practice\n"):
        e.gspro.apply(ev)
    e.gspro.apply(LogEvent("shot_fired"))
    for ev in parse_events("ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n"):
        e.gspro.apply(ev)
    fire = e.gspro.range_exit_fire
    # Struck before the log left the range: it carries the last round's closing hole.
    drive = ShotRecord("Mike", Shot(carry=250.0), "Hole 9, par 5, 540 yards", Hud(), [], par=5)
    drive.shot_id = e.store.db.execute(
        "INSERT INTO shots (session_id, ts, player, course, hole, is_putt, is_league, attributed)"
        " VALUES (?, 0, 'Mike', 'Wynn', 'Hole 9, par 5, 540 yards', 0, 0, 1)",
        (e.store.session_id,)).lastrowid   # as recorded with no round: practice
    e._fire_rows[fire] = (drive.shot_id, drive, None, None)
    e._row_source[fire] = "screen"
    practice = ShotRecord("Mike", Shot(carry=150.0), "Hole 9, par 5, 540 yards", Hud(), [], shot_number=3)
    args = ("lm", 250.0, "Wynn", 12.0)   # the course the HUD read before the round started
    e._carry_trail["Mike"] = [[1, practice, 4.0, 300.0, args, (False, 0)], [2, drive, 4.0, 400.0, args, (False, 0)]]
    e._carry_trail["Gone"] = [[0, ShotRecord("Gone", Shot(carry=150.0), "Hole 2", Hud(), []), 4.0, 300.0, None, (False, 0)]]
    r = Round(league=e.league, gspro_players=["Mike", "Josh"], course="York Golf Club", scheduled_format=None)
    r.par[1], r.slot_names = 4, ["Mike", "Josh"]
    assert r.is_league
    e._start_round(r)
    assert (drive.round_id, drive.hole_seq) == (r.id, 1) and fire in e._owners_due
    assert [x[1] for x in e._carry_trail["Mike"]] == [drive] and "Gone" not in e._carry_trail
    checked = []   # its carry check waits for its second stroke, and is the round's course's
    e.carry.check = lambda *a: checked.append(a[3])
    drive.carry_game = 250.0
    second = ShotRecord("Mike", Shot(carry=150.0), drive.hole, Hud(), [], round_id=r.id, hole_seq=1, shot_number=2)
    drive.shot_number = 1
    e._trail_carry("Mike", (3, second, 10.0, 150.0, None, (False, 0)))
    assert checked == ["York Golf Club"]
    assert (drive.hole, drive.par) == ("Hole 1, par 4", 4) and r.shot_floor == drive.shot_id - 1
    assert tuple(e.store.db.execute("SELECT is_league, hole, course FROM shots WHERE id = ?",
                                    (drive.shot_id,)).fetchone()) == (1, "Hole 1, par 4", "York Golf Club")
    # It stopped inside the gimme: GSPro scored the hole in two. Named before it had a slot, its
    # result is read like any of the round's.
    e.gspro.hole_scores[(0, 0)] = 2
    e._apply_log_corrections()
    assert e._fire_rows[fire][2:] == (0, 0) and drive.outcome == "conceded"
    # The second player's drive, struck as the round started and recorded once its ball was followed.
    e.gspro.apply(LogEvent("shot_fired"))
    # Struck before any banner was read: no hole yet, it gets the logged one.
    late = ShotRecord("Josh", Shot(carry=240.0), None, Hud(), [])
    e._fire_rows[fire + 1] = (None, late, None, None)
    e.gspro._fire_info[fire + 1] = {"player": 1, "hole": 0}
    e._adopt_late_shot(fire + 1)
    assert (late.round_id, late.hole, late.par) == (r.id, "Hole 1, par 4", 4)
    # One the round had already taken when it was recorded, still on the last round's hole.
    e.gspro.apply(LogEvent("shot_fired"))
    taken = ShotRecord("Josh", Shot(carry=230.0), "Hole 9, par 5, 540 yards", Hud(), [], round_id=r.id, par=5)
    e._fire_rows[fire + 2] = (None, taken, None, None)
    e.gspro._fire_info[fire + 2] = {"player": 1, "hole": 0}
    e._adopt_late_shot(fire + 2)
    assert (taken.hole, taken.par) == ("Hole 1, par 4", 4)
    # One GSPro's round file has filed on the next hole while its banner was still to come: it stays there.
    e.gspro.apply(LogEvent("shot_fired"))
    filed = ShotRecord("Mike", Shot(carry=250.0), "Hole 2, par 4", Hud(), [], round_id=r.id, hole_seq=2, par=4)
    filed.shot_id = e.store.db.execute(
        "INSERT INTO shots (session_id, ts, player, course, hole, is_putt, is_league, attributed)"
        " VALUES (?, 0, 'Mike', 'York Golf Club', 'Hole 2, par 4', 0, 1, 1)", (e.store.session_id,)).lastrowid
    e._fire_rows[fire + 3] = (filed.shot_id, filed, None, None)
    e._file_pins["gspro-shot"] = filed.shot_id
    e._adopt_late_shot(fire + 3)
    assert (filed.hole_seq, filed.hole, filed.par) == (2, "Hole 2, par 4", 4)
    assert e.store.db.execute("SELECT hole FROM shots WHERE id = ?", (filed.shot_id,)).fetchone()[0] == "Hole 2, par 4"


async def test_a_swing_gspro_never_played_is_ignored(tmp_path, monkeypatch):
    from commentator.models import Shot, ShotEvent
    from commentator.sources.gspro_log import LogEvent

    # A practice swing while the course loads: GSPconnect sends it, but GSPro's log never fires it.
    patch_engine(monkeypatch, "UNPLAYED_SHOT_WAIT_SECONDS", 0.3)
    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e._follower = type("Follower", (), {"primed": True})()
    e.gspro.version, e.gspro.mode = "3.1.6.20", "course"
    swing = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=150.0), hud_hint=swing))
    assert e.state.shots == [] and e._shot_seq == 0
    assert e.store.db.execute("SELECT COUNT(*) FROM shots").fetchone()[0] == 0
    # One GSPro did play goes through.
    e.gspro.apply(LogEvent("shot_fired"))
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=150.0), hud_hint=swing))
    assert e._shot_seq == 1 and len(e.state.shots) == 1


async def test_a_swing_gspro_never_played_mid_round_is_not_recorded(tmp_path, monkeypatch):
    from commentator.models import Shot, ShotEvent
    from commentator.sources.gspro_log import LogEvent

    # GSPconnect hung mid-round and sent a drive GSPro never played: it aired as a 2-yard drive and
    # went into the stats. In a round the check waits until the ball's followed, then drops it.
    patch_engine(monkeypatch, "UNPLAYED_SHOT_WAIT_SECONDS", 0.3)
    e, r = await _log_round(tmp_path)
    e._follower = type("Follower", (), {"primed": True})()
    e.gspro.version, e.gspro.mode = "3.1.6.20", "course"
    drive = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=229.0), hud_hint=drive))
    assert e.state.shots == []
    assert e.store.db.execute("SELECT COUNT(*) FROM shots").fetchone()[0] == 0
    e.gspro.apply(LogEvent("shot_fired"))
    await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=229.0), hud_hint=drive))
    assert len(e.state.shots) == 1
    # A played shot that queued behind a hole-change call: its fire is older than the handler's start,
    # so it's found from when the booth took the shot off the feed.
    import time
    fired_at = time.monotonic() - 4
    e.gspro.apply(LogEvent("shot_fired"))
    e.gspro._fire_at[e.gspro.fires] = fired_at
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=150.0), hud_hint=drive,
                                  received_at=fired_at + 0.5, received_fires=e.gspro.fires))
    assert len(e.state.shots) == 2
    # A phantom whose window closed before the next real swing fired: that fire isn't its.
    phantom_at, fires = fired_at - 2, e.gspro.fires   # tied to the last fire, however long that shot took
    e.gspro.apply(LogEvent("shot_fired"))
    await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=2.0), hud_hint=drive,
                                  received_at=phantom_at, received_fires=fires))
    assert len(e.state.shots) == 2

async def test_an_eighteen_counted_as_nine_plays_on_until_gspro_completes_it(tmp_path):
    from commentator.models import ScorecardEvent

    e, r = await _log_round(tmp_path, holes=9)
    assert r.holes == 9
    front = {"MikeD": {h: 4 for h in range(1, 10)}}
    await e.handle_scorecard(ScorecardEvent(card=Scorecard(holes=list(range(1, 19)), scores=front)))
    assert not r.ended and r.holes == 18   # GSPro hasn't said the round is complete
    full = {"MikeD": {h: 4 for h in range(1, 19)}}
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores=full))
    e.gspro.round_completes, e.gspro.active_holes = 1, 18
    e._check_log_round()
    assert r.log_complete and [ev.reason for ev in _queued(e)] == ["final scorecard"]


async def test_gspro_layout_shortens_an_overcounted_round(tmp_path):
    e, r = await _log_round(tmp_path, holes=18)
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {h: 4 for h in range(1, 10)}}))
    e.gspro.round_completes, e.gspro.active_holes = 1, 9
    e._check_log_round()
    assert r.holes == 9 and [ev.reason for ev in _queued(e)] == ["final scorecard"]


async def test_quitting_a_round_early_ends_it_quietly_and_a_new_tee_opens(tmp_path):
    e, r = await _log_round(tmp_path)
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {1: 4, 2: 5}}))
    r.seq = 3
    e.gspro.round_ends = 1   # "End Round Button Click" before "Round Is Complete"
    e._check_log_round()
    (ev,) = _queued(e)
    assert ev.abandoned
    await e.handle_round_end(ev)
    assert r.ended
    # The two holes played are kept for per-hole stats, marked incomplete; too short to count as a round.
    row = e.store.db.execute("SELECT complete, holes_played, net_to_par FROM rounds").fetchone()
    assert (row["complete"], row["holes_played"], row["net_to_par"]) == (0, 2, None)
    e.store.session_id += 1
    assert e.store.season_rounds("MikeD")["rounds"] == 0
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    assert e._is_round_start(tee)


async def test_a_round_gspro_syncs_to_sgt_is_a_tournament_round_from_its_first_shot(tmp_path):
    from commentator.models import Shot, ShotEvent

    e, r = await _log_round(tmp_path)
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards", lie="tee")
    await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=250.0), hud_hint=tee, impact_hud_hint=tee))
    assert not r.is_tournament and e.system is e._system_practice
    e.gspro.sgt = True   # GSPro's first SGT sync, logged just after the opening stroke
    second = Hud(player_text="MikeD E Shot 2 150 YDS", shot_number=2, score_to_par="E", to_pin="150 yards", lie="fairway")
    await e.handle_shot(ShotEvent(shot=Shot(club="8I", carry=150.0), hud_hint=second, impact_hud_hint=second))
    assert r.is_tournament and e.system is e._system_tournament
    assert [x[0] for x in e.store.db.execute("SELECT is_tournament FROM shots ORDER BY id")] == [1, 1]
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {1: 4, 2: 5}}))
    r.seq = 3
    e.gspro.end_round()   # End Round: the sync flag is kept as the ended round's
    e._check_log_round()
    (ev,) = _queued(e)
    await e.handle_round_end(ev)
    assert e.store.db.execute("SELECT is_league, is_tournament FROM rounds").fetchone()[:] == (0, 1)


async def test_a_tournaments_opening_shot_before_its_round_starts_leaves_the_last_rounds_shots_alone(tmp_path):
    from commentator.models import Shot, ShotEvent

    e, r = await _log_round(tmp_path)
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards", lie="tee")
    await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=250.0), hud_hint=tee, impact_hud_hint=tee))
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {1: 4, 2: 5}}))
    r.seq = 3
    e.gspro.end_round()
    e._check_log_round()
    (ev,) = _queued(e)
    await e.handle_round_end(ev)
    e.gspro.sgt = True   # the next course is an SGT round; its opening drive lands before its round starts
    await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=240.0), hud_hint=tee, impact_hud_hint=tee))
    assert not r.is_tournament
    assert [x[0] for x in e.store.db.execute("SELECT is_tournament FROM shots ORDER BY id")] == [0, 0]


async def test_a_round_whose_sync_is_only_seen_once_its_over_is_still_a_tournament_round(tmp_path):
    e, r = await _log_round(tmp_path)
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), scores={"MikeD": {1: 4, 2: 5}}))
    r.seq = 3
    e.gspro.sgt = True
    e.gspro.end_round()
    e._check_log_round()
    (ev,) = _queued(e)
    await e.handle_round_end(ev)
    assert r.is_tournament
    assert e.store.db.execute("SELECT is_tournament FROM rounds").fetchone()[0] == 1


async def test_a_front_nine_of_an_eighteen_counts_as_a_round(tmp_path):
    e, r = await _log_round(tmp_path, holes=18)
    pars = {h: 4 for h in range(1, 19)}
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), par=pars, scores={"MikeD": {h: 5 for h in range(1, 10)}}))
    r.sides[0].strokes = 0   # a scratch player: net is gross
    r.seq = 10   # on the 10th tee, nothing scored there yet
    e.gspro.round_ends = 1
    e._check_log_round()
    (ev,) = _queued(e)
    await e.handle_round_end(ev)
    row = e.store.db.execute("SELECT complete, holes, holes_played, gross, net_to_par FROM rounds").fetchone()
    assert tuple(row) == (0, 18, 9, 45, 9)
    e.store.session_id += 1
    season = e.store.season_rounds(r.sides[0].key)
    assert season["rounds"] == 1 and season["avg_net_to_par"] == 9


def test_season_net_is_per_nine_holes(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1

    def put(holes, net, played=None, complete=True):
        n = played or holes
        st = SideStats(holes_scored=n, gross=4 * n + net, par=4 * n, scores={h: 4 for h in range(1, n + 1)})
        s.record_round(course="Pebble", fmt="stroke", side="Mike", team=None, holes=holes, stats=st, strokes=0,
                       net_to_par=net, hole_number=lambda k: k, hole_pars={h: 4 for h in range(1, n + 1)},
                       complete=complete)

    put(18, 4)                                   # an 18 at +4 is +2 a nine
    put(9, 0)
    put(18, 6, played=12, complete=False)        # quit after 12: +6 over 12 is +4.5 a nine
    put(9, -3, played=2, complete=False)         # quit after 2: not a round
    s.session_id = 2
    season = s.season_rounds("Mike")
    assert season["rounds"] == 3
    assert season["avg_net_to_par"] == pytest.approx((2 + 0 + 4.5) / 3) and season["best_net_to_par"] == 0


def test_first_nine_is_the_nine_played_not_a_prorated_eleven():
    from commentator.round import Side, SideStats

    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball", holes=18)
    r.par = {q: 4 for q in range(1, 19)}
    # Level through nine, then two bogeys. Two over eleven prorates to 1.6 a nine - a score nobody
    # shot - where the nine actually finished was level.
    scores = {**{q: 4 for q in range(1, 10)}, 10: 5, 11: 5}
    st = SideStats(holes_scored=11, gross=sum(scores.values()), par=44, scores=scores)
    assert r.first_nine(st) == (0, None)
    # Only strokes falling inside the nine come off it; the one on hole 10 doesn't.
    assert r.first_nine(st, {1: 1, 10: 1}) == (0, -1)
    # Short of nine there is no nine to report, and neither is there without every par.
    short = SideStats(holes_scored=8, gross=32, par=32, scores={q: 4 for q in range(1, 9)})
    assert r.first_nine(short) is None
    del r.par[3]
    assert r.first_nine(st) is None


def test_hole_strokes_are_only_offered_when_a_net_score_is_knowable():
    from commentator.round import Side

    def side(strokes, hole_strokes=None):
        return Side(key="k", label="Mike", players=["Mike"], gspro=["MikeD"], strokes=strokes,
                    hole_strokes=hole_strokes or {})

    assert Round.hole_strokes_for(side(None)) is None        # no handicap at all
    assert Round.hole_strokes_for(side(3)) is None           # strokes owed, but not allocated
    assert Round.hole_strokes_for(side(0)) == {}             # scratch: net is gross
    assert Round.hole_strokes_for(side(2, {1: 1, 5: 1})) == {1: 1, 5: 1}


def test_a_round_quit_part_way_is_ranked_by_the_nine_it_finished(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1
    n = 12
    st = SideStats(holes_scored=n, gross=4 * n + 6, par=4 * n, scores={h: 4 for h in range(1, n + 1)})
    # Six over twelve holes, but the first nine was only two over.
    s.record_round(course="Pebble", fmt="stroke", side="Mike", team=None, holes=18, stats=st, strokes=0,
                   net_to_par=6, hole_number=lambda k: k, hole_pars={h: 4 for h in range(1, n + 1)},
                   complete=False, first_nine=(2, 2))
    s.session_id = 2
    season = s.season_rounds("Mike")
    # Not 6 * 9 / 12 = 4.5, which is a score nobody shot.
    assert season["best_net_to_par"] == 2 and season["best_gross_to_par"] == 2


def test_a_round_stores_gspros_physics_settings(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1
    st = SideStats(holes_scored=1, gross=4, par=4, scores={1: 4})
    rid = s.record_round(course="Pebble", fmt="stroke", side="Mike", team=None, holes=1, stats=st, strokes=0,
                         net_to_par=0, hole_number=lambda k: k, hole_pars={1: 4},
                         physics={"green_firmness": 2, "fairway_firmness": 0, "launch_monitor": "UNEEKOR EYEXO2"})
    row = s.db.execute("SELECT green_firmness, fairway_firmness, course_type, launch_monitor FROM rounds WHERE id = ?",
                       (rid,)).fetchone()
    assert tuple(row) == (2, 0, None, "UNEEKOR EYEXO2")


def test_a_finished_round_keeps_the_prorated_rate_over_its_own_nine(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1
    st = SideStats(holes_scored=18, gross=76, par=72, scores={h: 4 for h in range(1, 19)})
    # A finished 18 is a whole number of nines: halving it is a fair rate, so the stored nine from a
    # part-played round must not be written here even if one is offered.
    s.record_round(course="Pebble", fmt="stroke", side="Mike", team=None, holes=18, stats=st, strokes=0,
                   net_to_par=4, hole_number=lambda k: k, hole_pars={h: 4 for h in range(1, 19)},
                   complete=True, first_nine=(0, 0))
    s.session_id = 2
    assert s.season_rounds("Mike")["best_net_to_par"] == 2


def test_a_one_hole_game_is_not_a_round_scored_per_nine(tmp_path):
    from commentator import season_analytics, stats_web
    from commentator.round import SideStats
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    eighteen = SideStats(holes_scored=18, gross=74, par=72, scores={h: 5 if h < 3 else 4 for h in range(1, 19)})
    birdie = SideStats(holes_scored=1, gross=2, par=3, scores={1: 2})
    for st, holes, pars in ((eighteen, 18, {h: 4 for h in range(1, 19)}), (birdie, 1, {1: 3})):
        s.record_round(course="Paynes Valley", fmt="stroke", side="Corey", team=None, holes=holes, stats=st,
                       strokes=0, net_to_par=None, hole_number=lambda k: k, hole_pars=pars, is_league=False)
        s.record_player_round(player="Corey", course="Paynes Valley", fmt="stroke", stats=st,
                              hole_number=lambda k: k, hole_pars=pars, is_league=False)
    s.session_id += 1
    s.db.execute("INSERT INTO sessions (id, started_at, date) VALUES (?, 0, '2099-01-01')", (s.session_id,))
    # A birdie on a one-hole 19th, scored per nine, would be a -9 best.
    season = s.season_rounds("Corey")
    assert (season["rounds"], season["best_gross_to_par"]) == (1, 1)
    corey = next(p for p in stats_web.players(s.db) if p["name"] == "Corey")
    assert (corey["rounds"], corey["best_to_par_9"]) == (1, 1)
    assert season_analytics.courses(s.db)[0]["best"]["to_par_9"] == 1


def test_a_round_read_off_the_scorecard_in_capitals_is_filed_under_the_courses_name(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    path = str(tmp_path / "s.db")
    s = Store(path)
    s.db.execute("INSERT INTO shots (session_id, ts, course, is_putt, raw) VALUES (?, 0, 'Paynes Valley 19th', 0, '{}')",
                 (s.session_id,))
    st = SideStats(holes_scored=1, gross=3, par=3, scores={1: 3})
    s.record_round(course="PAYNES VALLEY 19TH", fmt="stroke", side="Josh", team=None, holes=1, stats=st,
                   strokes=0, net_to_par=None, hole_number=lambda k: k)
    s.record_player_round(player="Josh", course="PAYNES VALLEY 19TH", fmt="stroke", stats=st, hole_number=lambda k: k)
    assert s.db.execute("SELECT course FROM rounds").fetchone()[0] == "Paynes Valley 19th"
    # One stored in capitals before is renamed when the season is opened.
    s.db.execute("UPDATE rounds SET course = 'PAYNES VALLEY 19TH'")
    s.db.execute("UPDATE player_rounds SET course = 'PAYNES VALLEY 19TH'")
    s.db.commit()
    again = Store(path, new_session=False)
    assert {r[0] for r in again.db.execute("SELECT course FROM rounds UNION SELECT course FROM player_rounds")} \
        == {"Paynes Valley 19th"}


def test_a_nine_with_a_net_score_is_counted_as_well_as_averaged(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    # A part-played round can know its first nine's net without knowing the whole round's: a later
    # hole's par went unread. Counting net rounds off the raw column while averaging off the stored
    # nine made the average come from rounds the count said weren't there.
    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1
    st = SideStats(holes_scored=11, gross=4 * 11 + 5, par=4 * 11, scores={h: 4 for h in range(1, 12)})
    s.record_round(course="Pebble", fmt="stroke", side="Mike", team=None, holes=18, stats=st, strokes=0,
                   net_to_par=None, hole_number=lambda k: k, hole_pars={h: 4 for h in range(1, 12)},
                   complete=False, first_nine=(2, 3))
    s.session_id = 2
    season = s.season_rounds("Mike")
    assert season["net_rounds"] == 1 and season["best_net_to_par"] == 3
    assert s.team_course_history("Mike", "Pebble")["rounds"] == 1


def test_season_line_counts_only_rounds_of_this_rounds_kind(tmp_path):
    from commentator.round import SideStats, _season_facts
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1

    def put(gross, net, league, pars=9):
        st = SideStats(holes_scored=9, gross=gross, par=4 * pars, scores={h: 4 for h in range(1, 10)})
        s.record_round(course="Pebble", fmt="stroke", side="Josh", team=None, holes=9, stats=st, strokes=None,
                       net_to_par=net, hole_number=lambda k: k, hole_pars={h: 4 for h in range(1, pars + 1)},
                       is_league=league)

    put(35, -2, league=False)    # the one practice round a handicap happened to be loaded for
    put(39, None, league=False)
    put(37, None, league=False)
    put(36, None, league=False, pars=8)   # one par unread: 36 on a "par 32" isn't 4 over
    s.session_id = 2
    league = s.season_rounds("Josh", "league")
    assert _season_facts("Josh", league, 9, league=True) == ["Josh has no earlier league rounds recorded this season."]
    practice = _season_facts("Josh", s.season_rounds("Josh", "practice"), 9, league=False)
    assert practice[0] == "Josh's earlier practice rounds this season: 4."
    assert practice[1] == ("Josh's average gross score to par in the 3 with every par known: 1 over par; "
                           "best: 1 under par over nine holes.")
    assert "net" not in " ".join(practice)
    # The average is a rate and scales to the round's length; the best is one real round, so an
    # 18-hole setup must not double a 1-under nine into "two under".
    long = _season_facts("Josh", s.season_rounds("Josh", "practice"), 18, league=False)
    assert long[1] == ("Josh's average gross score to par in the 3 with every par known (scaled to 18 holes): "
                       "2 over par; best: 1 under par over nine holes.")


def _log_engine(tmp_path):
    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e.cfg.commentary.opener = False
    return e


def test_no_round_starts_from_a_tee_left_on_screen_after_end_round(tmp_path):
    e = _log_engine(tmp_path)
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    e.gspro.mode = "menu"
    assert not e._is_round_start(tee)
    e.gspro.mode = "course"   # Play pressed: "Selected Course" logged
    assert e._is_round_start(tee)


@pytest.fixture
async def tee_watcher(tmp_path):
    import asyncio

    from commentator.models import RoundEndEvent, RoundStartEvent

    e = _log_engine(tmp_path)
    e.cfg.screen.hud_poll_seconds = e.cfg.commentary.preshot_settle_seconds = 0
    e.cfg.screen.send_images = e.cfg.health.enabled = e.cfg.backup.enabled = False
    e._snap_hole = lambda hud: None
    frames, idle = asyncio.Queue(), asyncio.Event()

    class Screen:
        last_read_seconds = last_capture_seconds = 0.0

        async def read_hud_async(self, parts):
            if "player_box" not in parts:
                return Hud(lie="tee")
            if frames.empty():
                idle.set()
            return await frames.get()

    async def show(*huds):
        idle.clear()
        for hud in huds:
            frames.put_nowait(hud)
        await asyncio.wait_for(idle.wait(), 2)   # watcher has processed every frame
        events = []
        while not e._events.empty():
            event = e._events.get_nowait()
            events.append(event)
            if isinstance(event, RoundStartEvent):
                await e.handle_round_start(event)
            elif isinstance(event, RoundEndEvent):
                await e.handle_round_end(event)
        return events

    e.screen = Screen()
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards", par=4)
    watcher = asyncio.create_task(e._watch_hud())
    try:
        yield e, tee, show
    finally:
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher


async def test_end_round_on_the_opening_tee_then_play_the_same_tee_again(tee_watcher):
    e, tee, show = tee_watcher
    e.gspro.enter_course("wynn_gsp", "Wynn")
    await show(tee, tee)
    first = e.round
    assert first and not first.ended
    e.gspro.end_round()
    await show(tee, tee, Hud())   # stale tee in the menus, then a blank loading screen
    assert e.round is first and first.ended
    e.gspro.enter_course("wynn_gsp", "Wynn")
    await show(tee, tee)
    assert not e.round.ended and e.round.uuid != first.uuid


async def test_priming_the_log_after_the_tee_settles_does_not_repeat_the_preshot(tee_watcher, tmp_path):
    from commentator.models import PreShotEvent
    from commentator.sources.gspro_log import GsproLogFollower

    e, tee, show = tee_watcher
    path = tmp_path / "Player.log"
    path.write_text("Selected Course: wynn_gsp\nLoading course Wynn\n")
    e._follower = GsproLogFollower(str(path), e.gspro)
    before = await show(tee, tee)
    assert sum(isinstance(ev, PreShotEvent) for ev in before) == 1
    e._follower._prime()
    after = await show(tee, tee)
    assert not any(isinstance(ev, PreShotEvent) for ev in after)


async def test_blank_then_stale_opening_tee_does_not_restart_an_ended_round(tee_watcher):
    from commentator.sources.gspro_log import LogEvent

    e, tee, show = tee_watcher
    e.gspro.enter_course("wynn_gsp", "Wynn")
    await show(tee, tee)
    first = e.round
    e.gspro.end_round()
    await show(Hud())
    assert first.ended
    await show(tee, tee, tee, tee)   # long enough to infer a course and settle again
    assert e.round is first
    e.gspro.apply(LogEvent("course_display", display="Wynn"))   # a logged load, even without a selection
    await show(tee, tee)
    assert not e.round.ended and e.round.uuid != first.uuid


@pytest.mark.parametrize("yards", [400, 410], ids=["same-tee", "different-tee"])
async def test_tee_on_a_new_course_entry_waits_for_the_closing_round(tee_watcher, yards):
    import asyncio
    from dataclasses import replace

    from commentator.models import PreShotEvent, RoundStartEvent
    from commentator.sources.gspro_log import LogEvent

    e, tee, show = tee_watcher
    e.gspro.apply(LogEvent("course", course="wynn_gsp"))
    await show(tee, tee)
    first = e.round
    next_tee = replace(tee, player_text=f"MikeD E Shot 1 {yards} YDS", to_pin=f"{yards} yards")
    shot = asyncio.get_running_loop().create_future()
    e._shot_tasks.add(shot)
    e.gspro.end_round()
    e._check_log_round()
    closing = asyncio.create_task(e.handle_round_end(e._events.get_nowait()))
    try:
        await asyncio.sleep(0)   # End Round is waiting for the in-flight shot
        assert first.closing and not first.ended
        e.gspro.apply(LogEvent("course", course="wynn_gsp"))
        during = await show(next_tee, next_tee)
        assert not any(isinstance(ev, (RoundStartEvent, PreShotEvent)) for ev in during)
        assert e.round is first and not first.ended
    finally:
        shot.set_result(None)
        await closing
    assert first.ended
    after = await show(next_tee, next_tee, next_tee, next_tee)
    assert [(type(ev), ev.hud.to_pin) for ev in after if isinstance(ev, (RoundStartEvent, PreShotEvent))] == [
        (RoundStartEvent, next_tee.to_pin), (PreShotEvent, next_tee.to_pin)]
    assert not e.round.ended and e.round.uuid != first.uuid


async def test_course_entry_after_a_failed_close_retries_the_tee_at_the_deadline(tee_watcher, monkeypatch):
    from dataclasses import replace
    from unittest.mock import Mock

    from commentator.models import PreShotEvent

    e, tee, show = tee_watcher
    e.gspro.enter_course("wynn_gsp", "Wynn")
    await show(tee, tee)
    first = e.round
    monkeypatch.setattr(e, "_log_name_summary", Mock(side_effect=RuntimeError("summary failed")))
    e.gspro.end_round()
    with pytest.raises(RuntimeError, match="summary failed"):
        await show(Hud())
    assert e._round_end_queued and not first.ended and not first.closing

    e.gspro.enter_course("wynn_gsp", "Wynn")
    fresh = replace(tee, player_text="MikeD E Shot 1 410 YDS", to_pin="410 yards")
    await show(fresh, fresh)
    assert e.round is first

    # The same tee after a quiet gap qualifies as a restart even though the old round never closed.
    e.cfg.commentary.round_restart_idle_seconds = e.cfg.commentary.wrap_wait_seconds
    monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() + e.cfg.commentary.wrap_wait_seconds + 2)
    after = await show(fresh, fresh)
    assert any(isinstance(ev, PreShotEvent) and ev.hud.to_pin == fresh.to_pin for ev in after)
    assert not e.round.ended and e.round.uuid != first.uuid


def test_booth_started_mid_round_joins_it_without_an_opener(tmp_path):
    e = _log_engine(tmp_path)
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    e.gspro.mode, e.gspro.shots_since_course, e.gspro.first_hole, e.gspro.current_hole = "course", 30, 9, 12
    assert not e._is_round_start(tee)   # a level tee mid-round isn't a new round
    assert e._should_join(tee) and not e._should_join(tee)   # tried once


async def test_a_round_whose_start_was_missed_is_joined_once_a_scorecard_shows_it(tmp_path):
    import time

    from commentator.hud import Scorecard
    from commentator.models import RoundStartEvent, ScorecardEvent
    from commentator.sources.gspro_log import LogEvent, parse_events

    # Bethpage 11-12: the last round (Old Head) over and still held, then a new course and no opening tee
    # ever read. The holes on the scorecard are the only sign a round is on.
    e = _log_engine(tmp_path)
    for ev in parse_events("Selected Course: oldhead_gsp\n"):
        e.gspro.apply(ev)
    e.round = Round(league=e.league, gspro_players=["Josh"], course="Old Head Golf Links", scheduled_format=None)
    e.round.ended, e._round_ended_at = True, time.monotonic() - 3600
    e._shots_at_round_end, e._courses_at_round_end = e.gspro.fires, e.gspro.course_entries
    card = ScorecardEvent(card=Scorecard(holes=list(range(1, 19)), scores={"PAUL": {1: 8}, "TRAVIS": {1: 8}}))
    second = Hud(player_text="Travis E Shot 2 202 YDS", shot_number=2, score_to_par="E", to_pin="202 yards")

    def play(hole: int):
        e.gspro.apply(LogEvent("shot_fired"))
        for ev in parse_events(f"ActivePlayer: 0  currentHole: {hole}  strokes: 1  Previous Score: 0\n"):
            e.gspro.apply(ev)

    play(9)   # the last round played on, on its own course, past where the booth ended it: not a new one
    await e.handle_scorecard(card)
    assert not e._should_join(second)
    for ev in parse_events("Selected Course: bethpage_gsp\n"):
        e.gspro.apply(ev)
    play(0)
    assert not e._should_join(second)   # no card yet: nothing says a round is on
    await e.handle_scorecard(card)
    # The next tee before its first shot: GSPro's log still says hole 1, as on an opening tee.
    tee = Hud(player_text="Paul +4 Shot 1 344 YDS", shot_number=1, score_to_par="+4", to_pin="344 yards")
    assert e._teed_off_before_setup() and e._should_join(tee)
    assert e._should_join(second)   # still, should that setup be dropped before it joined
    await e.handle_round_start(RoundStartEvent(hud=second, joined=True))
    joined = e.round
    assert joined.course != "Old Head Golf Links" and not joined.ended and joined.start_hole == 1
    assert not e._should_join(second)
    # A card seen before a round that started normally doesn't join another once that one ends.
    e._card_join, joined.ended = True, True
    e._start_round(joined)
    joined.ended = True
    assert not e._should_join(second)


def test_a_tee_shot_struck_before_the_first_setup_read_still_starts_the_round(tmp_path):
    # Dan, Sheep Ranch: he swung 2 s after the hole showed, before the booth's first setup read; then
    # Derek's tee read shot 1, and the log's one shot on the course had the booth join "mid-round".
    from commentator.hud import OtherPlayer
    e = _log_engine(tmp_path)
    tee = Hud(player_text="Derek E Shot 1 523.6 YDS", shot_number=1, score_to_par="E", to_pin="523.6 yards",
              others=[OtherPlayer("Dan", "315.7 yards", "E")])
    g = e.gspro
    g.mode, g.shots_since_course, g.live_shots_since_course, g.first_hole, g.current_hole = "course", 1, 1, 0, 0
    assert not e._should_join(tee) and e._is_round_start(tee)
    g.current_hole = None   # GSPro hadn't logged the hole yet
    assert e._is_round_start(tee)
    g.shots_since_course = g.live_shots_since_course = 2   # more tee shots than the group's other players
    assert not e._is_round_start(tee)
    g.shots_since_course = g.live_shots_since_course = 1
    g.current_hole = 1   # on the next hole: a round under way
    assert not e._is_round_start(tee) and e._should_join(tee)
    e._join_tried, g.current_hole, g.live_shots_since_course = False, 0, 0   # the shot was in the log at startup
    assert not e._is_round_start(tee) and e._should_join(tee)


def test_a_round_started_after_a_quick_first_swing_takes_the_tee_shot(tmp_path):
    # Jason, Bethpage: his opening drive came 14 s before the booth's first setup read started the
    # round, recorded with none open (practice, on its own); the round never had his first stroke.
    e = _log_engine(tmp_path)
    g = e.gspro
    g.mode, g.first_hole, g.current_hole = "course", 0, 0
    g.shots_since_course = g.live_shots_since_course = g.fires = 1
    drive = ShotRecord("Jason", Shot(carry=250.0), "Hole 1, par 4", Hud(), [], shot_number=1)
    drive.shot_id = e.store.record_shot(player="Jason", hole="Hole 1, par 4", shot=Shot(club="Dr", timestamp=0),
                                        before=Hud(), after=Hud(), tags=[], carry_game_yards=None,
                                        total_yards=None, offline_yards=None, course="Bethpage Black")
    practice = e.store.db.execute("SELECT record_uuid FROM shots WHERE id = ?", (drive.shot_id,)).fetchone()[0]
    gimme = e.store.record_gimme(drive.shot_id, 0.5)   # it stopped inside the circle: its putt, conceded
    e._fire_rows[1] = (drive.shot_id, drive, None, None)
    r = Round(league=e.league, gspro_players=["Jason", "Andy"], course="Bethpage Black", scheduled_format=None)
    r.slot_names = ["Jason", "Andy"]
    r.is_league = True
    e._start_round(r)
    assert (drive.round_id, drive.hole_seq) == (r.id, 1) and r.shot_floor == drive.shot_id - 1
    got = [tuple(x) for x in e.store.db.execute("SELECT record_uuid, is_league FROM shots ORDER BY id")]
    assert [x[0] for x in got] == [r.uuid, r.uuid] and got[0][1] == got[1][1] == int(r.is_league)
    assert not e.store.db.execute("SELECT 1 FROM round_records WHERE uuid = ?", (practice,)).fetchone()


def test_a_quick_first_swing_is_not_taken_by_a_round_joined_later_or_elsewhere(tmp_path):
    e = _log_engine(tmp_path)
    g = e.gspro
    g.mode, g.first_hole, g.current_hole, g.fires = "course", 0, 2, 9
    g.shots_since_course = g.live_shots_since_course = 1   # on hole 3 already: a round under way, joined
    drive = ShotRecord("Jason", Shot(carry=250.0), "Hole 3, par 4", Hud(), [], shot_number=1)
    e._fire_rows[9] = (None, drive, None, None)
    r = Round(league=e.league, gspro_players=["Jason"], course="Bethpage Black", scheduled_format=None)
    e._start_round(r)
    assert drive.round_id is None and e._opening_fire is None
    # On the opening hole, but GSPro's log has it as his second stroke there: not the opener.
    e2 = _log_engine(tmp_path / "2")
    g = e2.gspro
    g.mode, g.first_hole, g.current_hole, g.fires = "course", 0, 0, 1
    g.shots_since_course = g.live_shots_since_course = 1
    g._fire_info[1] = {"player": None, "hole": 0, "score": 2}
    second = ShotRecord("Jason", Shot(carry=150.0), "Hole 1, par 4", Hud(), [])
    e2._fire_rows[1] = (None, second, None, None)
    e2._start_round(Round(league=e2.league, gspro_players=["Jason"], course="Bethpage Black", scheduled_format=None))
    assert second.round_id is None
    # Andy's drive taken, then a swing after it GSPro had as a stroke 2: neither (the round's record
    # would take every shot from the first one taken).
    e3 = _log_engine(tmp_path / "3")
    g = e3.gspro
    g.mode, g.first_hole, g.current_hole, g.fires = "course", 0, 0, 2
    g.shots_since_course = g.live_shots_since_course = 2
    g._fire_info[2] = {"player": None, "hole": 0, "score": 2}
    tee, again = (ShotRecord("Andy", Shot(carry=c), "Hole 1, par 4", Hud(), []) for c in (250.0, 90.0))
    e3._fire_rows[1], e3._fire_rows[2] = (None, tee, None, None), (None, again, None, None)
    e3._start_round(Round(league=e3.league, gspro_players=["Andy", "Jason"], course="X", scheduled_format=None))
    assert tee.round_id is None and again.round_id is None
    # One on hole 3 by its score line, its fire's hole gone from the log's memory: not the opener.
    e4 = _log_engine(tmp_path / "4")
    g = e4.gspro
    g.mode, g.first_hole, g.current_hole, g.fires = "course", 0, 0, 1
    g.shots_since_course = g.live_shots_since_course = 1
    elsewhere = ShotRecord("Andy", Shot(carry=250.0), "Hole 3, par 4", Hud(), [], log_hole=3)
    e4._fire_rows[1] = (None, elsewhere, None, None)
    e4._start_round(Round(league=e4.league, gspro_players=["Andy"], course="X", scheduled_format=None))
    assert elsewhere.round_id is None
    # A range swing recorded after the drive, out of order: the round's record would take it too.
    e5 = _log_engine(tmp_path / "5")
    g = e5.gspro
    g.mode, g.first_hole, g.current_hole, g.fires = "course", 0, 0, 1
    g.shots_since_course = g.live_shots_since_course = 1

    def stored(course):
        return e5.store.record_shot(player="Andy", hole="Hole 1, par 4", shot=Shot(club="Dr", timestamp=0),
                                    before=Hud(), after=Hud(), tags=[], carry_game_yards=None, total_yards=None,
                                    offline_yards=None, course=course)
    tee = ShotRecord("Andy", Shot(carry=250.0), "Hole 1, par 4", Hud(), [], shot_number=1)
    tee.shot_id = stored("X")
    stored("Range")
    e5._fire_rows[1] = (tee.shot_id, tee, None, None)
    e5._start_round(r := Round(league=e5.league, gspro_players=["Andy"], course="X", scheduled_format=None))
    assert tee.round_id is None
    assert e5.store.db.execute("SELECT record_uuid FROM shots WHERE id = ?", (tee.shot_id,)).fetchone()[0] != r.uuid


def test_a_quick_first_swing_recorded_after_its_round_started_is_its_opener(tmp_path):
    e = _log_engine(tmp_path)
    g = e.gspro
    g.mode, g.first_hole, g.current_hole, g.fires = "course", 0, 0, 1
    g.shots_since_course = g.live_shots_since_course = 1
    r = Round(league=e.league, gspro_players=["Jason", "Andy"], course="Bethpage Black", scheduled_format=None)
    e._start_round(r)
    # No stroke number read, and by the time it's recorded the log has moved on and so has the round.
    drive = ShotRecord("Jason", Shot(carry=250.0), "Hole 1, par 4", Hud(), [], log_hole=1, lie_before="fairway")
    g._fire_info[1] = {"player": None, "score": 1}
    e._fire_rows[1] = (None, drive, None, None)
    r.seq = 2
    e._adopt_late_shot(1)
    assert (drive.round_id, drive.hole_seq, drive.shot_number, drive.lie_before) == (r.id, 1, 1, "tee")
    later = ShotRecord("Jason", Shot(carry=250.0), "Hole 1, par 4", Hud(), [], shot_number=2)
    e._fire_rows[2] = (None, later, None, None)
    e._adopt_late_shot(2)   # a fire after the round started: the shot handler's
    assert later.round_id is None


async def test_joining_takes_the_start_and_current_hole_from_the_log(tmp_path):
    from commentator.models import RoundStartEvent

    e = _log_engine(tmp_path)
    e.current_course = "Somewhere Else"
    g = e.gspro
    g.mode, g.shots_since_course, g.first_hole, g.current_hole = "course", 30, 9, 12   # began on 10, now on 13
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD +1 Shot 2 150 YDS", shot_number=2),
                                               joined=True))
    r = e.round
    assert r and r.start_hole == 10 and not r.start_hole_assumed and r.seq == 4 and e.hole_number == 13


async def test_joining_on_a_green_takes_the_players_name_without_his_stroke_and_score(tmp_path):
    from commentator.hud import OtherPlayer
    from commentator.models import RoundStartEvent

    e = _log_engine(tmp_path)
    g = e.gspro
    g.mode, g.shots_since_course, g.first_hole, g.current_hole = "course", 30, 0, 3
    hud = Hud(player_text="Dan 4th (E) Shot 4 11 FT", shot_number=4, score_to_par="E", to_pin="11 feet",
              others=[OtherPlayer("Drew", "18 feet", "+1"), OtherPlayer("Derek", "20 feet", "E")])
    await e.handle_round_start(RoundStartEvent(hud=hud, joined=True))
    assert e.round.slot_names == ["Dan", "Drew", "Derek"] and "Dan" in e.round.roster


async def test_joining_on_the_next_tee_before_its_first_shot_takes_the_huds_hole(tmp_path):
    """GSPro 3.59 logs nothing on a new tee until its first shot: a booth started there learns from
    the log that the hole just finished is the current one, while the HUD shows the next."""
    from pathlib import Path

    from commentator.models import RoundStartEvent
    from commentator.sources.gspro_log import GsproLogFollower, parse_events

    shot = " * ------- Shot Fired! ------- *"

    def before_first_shot_on(text, hole0):
        return text[:text.rindex(shot, 0, text.index(f"currentHole: {hole0} "))]

    text = Path("tests/fixtures/logs/3.59.11-two-players-quit/output_log.txt").read_text(encoding="utf-8")

    async def join(log_text, hud):
        e = _log_engine(tmp_path / str(len(log_text)))
        (tmp_path / "Player.log").write_text(log_text, encoding="utf-8")
        f = GsproLogFollower(str(tmp_path / "Player.log"))
        f._prime()   # how a booth coming up mid-round learns where GSPro is
        e.gspro = f.state
        await e.handle_round_start(RoundStartEvent(hud=hud, joined=True))
        return e

    # Both players holed out on 1; the HUD is on the hole 2 tee.
    e = await join(before_first_shot_on(text, 1), Hud(player_text="Josh E 196.0yd", hole_number=2))
    assert e.round.seq == 2 and e.hole_number == 2
    # A scramble scores a hole under one partner: the second round in this log is on hole 4's tee.
    pine = Path("tests/data/gspro_log_hole_scores.txt").read_text(encoding="utf-8")
    e = await join(before_first_shot_on(pine, 4), Hud(player_text="Josh E 400.0yd", hole_number=5))
    assert e.hole_number == 5
    # A picked-up hole isn't scored until its player's next state line: on 18's tee after a pick-up on 17.
    riv = Path("tests/fixtures/logs/3.1.6.20-3450x2160-riviera/output_log.txt").read_text(encoding="utf-8")
    e = await join(before_first_shot_on(riv, 17), Hud(player_text="Josh E 400.0yd", hole_number=18))
    assert e.hole_number == 18
    # Mid-hole, a HUD misread of the next hole doesn't move it: hole 1 isn't finished there yet.
    mid = text.rindex(shot, 0, text.index("Previous Score: 3"))
    e = await join(text[:mid], Hud(player_text="Josh E 30.0yd", hole_number=2))
    assert e.round.seq == 1 and e.hole_number == 1


async def test_range_with_a_round_open_ends_it_quietly(tmp_path):
    e, r = await _log_round(tmp_path)
    e.gspro.mode = "range"
    e._check_log_round()
    (ev,) = _queued(e)
    assert ev.abandoned and ev.reason == "GSPro went to the range" and not ev.restart
    # GSPro restarted and went on to the range before the booth looked: a restart all the same.
    e, r = await _log_round(tmp_path / "restart")
    e.gspro.end_round(restart=True)
    e.gspro.mode = "range"
    e._check_log_round()
    (ev,) = _queued(e)
    assert ev.abandoned and ev.restart


async def test_skipping_hole_one_means_a_back_nine_until_the_log_names_the_start(tmp_path):
    e2, r = await _log_round(tmp_path, holes=18)
    e2.gspro.starts_late = True
    e2._apply_log_holes(r)
    assert r.start_hole == 10 and r.start_hole_assumed and r.holes == 9
    e2.gspro.first_hole = 11   # first score line: hole 12 (custom holes 12-18)
    e2._apply_log_holes(r)
    assert r.start_hole == 12 and not r.start_hole_assumed and r.holes == 7


async def test_a_round_on_hole_one_keeps_its_count_and_confirms_the_start(tmp_path):
    e, r = await _log_round(tmp_path, holes=9)
    e.gspro.first_hole = 0
    e._apply_log_holes(r)
    assert r.start_hole == 1 and not r.start_hole_assumed and r.holes == 9


async def test_league_round_starts_from_the_schedule_and_the_log_corrects_it(tmp_path):
    from commentator.models import RoundStartEvent

    e = _log_engine(tmp_path)
    e.current_par = 4
    e.current_course = "Pebble Beach"   # scheduled: 9 holes from hole 1
    tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("Sarah", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    r = e.round
    assert r.is_league and (r.start_hole, r.holes, r.start_hole_assumed) == (1, 9, False)
    # GSPro skipped hole 1: assume the back nine until the first score line.
    e.gspro.starts_late = True
    e._apply_log_holes(r)
    assert (r.start_hole, r.holes, r.start_hole_assumed) == (10, 9, True)
    e.gspro.first_hole = 9
    e._apply_log_holes(r)
    assert (r.start_hole, r.holes, r.start_hole_assumed) == (10, 9, False)

    # Scheduled for the back nine but they teed off on 1: the log's first score line wins.
    r2 = e._build_round(["MikeD", "Sarah"], "Pebble Beach", {"hole_count": 9, "start_hole": 10}, True)
    e.gspro.starts_late, e.gspro.first_hole = False, 0
    e._apply_log_holes(r2)
    assert (r2.start_hole, r2.holes, r2.start_hole_assumed) == (1, 9, False)


def test_opener_introduces_players_by_full_name():
    from commentator.prompts import opener_prompt

    league = League({"teams": [{"name": "Aces", "players": [
        {"name": "Toby Hale", "aliases": ["Toby"]}, {"name": "Wes Brooks", "aliases": ["Wes"]}]}]})
    r = Round(league=league, gspro_players=["Toby", "Wes"], course="Wynn", scheduled_format=None, holes=9)
    facts = r.opening_facts({}, None, None)
    assert any(f.startswith("Playing: Toby Hale") for f in facts)
    assert any(f.startswith("Playing: Wes Brooks") for f in facts)
    prompt, _ = opener_prompt(facts=facts, recent_lines=[])
    assert "first and last name" in prompt


def test_ctp_prizes_are_counted_from_the_money_not_the_rows():
    from commentator.history import History

    seasons = [
        {"year": 2024, "payouts": [], "teams": [], "awards": [   # no payout line: $10 a pin, the smallest
            {"week": 1, "player": "Owen Pratt", "kind": "ctp", "amount": 10.0},
            {"week": 2, "player": "Owen Pratt", "kind": "ctp", "amount": 20.0},
            {"week": 4, "player": "David Hayes", "kind": "ctp", "amount": 0.0}]},
        {"year": 2025, "payouts": ["CTP - $20pp"], "teams": [], "awards": [
            {"week": 4, "player": "Owen Pratt", "kind": "ctp", "amount": 40.0},
            {"week": 5, "player": "Owen Pratt", "kind": "ctp", "amount": 20.0},
            {"week": 5, "player": "Owen Pratt", "kind": "week_win", "amount": 35.0}]},
    ]
    facts = History({"current_year": 2026, "seasons": seasons}).team_facts("Owen/David", ["Owen Pratt", "David Hayes"])
    assert "Owen Pratt has won 6 closest-to-the-pin prizes in league play (3 in 2024 and 3 in 2025)." in facts
    assert not any(f.startswith("David Hayes has won") for f in facts)


_BOX_ON, _BOX_OFF = Tone(221, 255, 0.82), Tone(73, 70, 0.0)   # measured on the sim PC's HOLES tab


def _holes_tab(course, front, back):
    return {"setup_course": f"Play {course}", "tones": {
        "setup_players_tab": _TAB_OFF, "setup_holes_tab": _TAB_ON,
        "setup_front9_box": _BOX_ON if front else _BOX_OFF, "setup_back9_box": _BOX_ON if back else _BOX_OFF}}


async def _setup_then_load(tmp_path, frames):
    from commentator.league import League

    e = _engine_with(tmp_path, League({}))
    course = "Beaver Creek"
    reads = [_players_tab(course, {1: "Alex", 2: "Jamie"})] + frames + [{"load_course": course}]
    p = await _run_setup_watch(e, reads, until=lambda p: p is not None and p.aired)
    assert p is not None and p.aired
    return e, p.round


async def test_setup_never_on_the_holes_tab_is_eighteen_holes(tmp_path):
    e, r = await _setup_then_load(tmp_path, [])
    assert (r.start_hole, r.holes, r.start_hole_assumed) == (1, 18, False)


async def test_a_setup_with_no_tab_ever_seen_selected_keeps_its_frame(tmp_path, monkeypatch, caplog):
    # 11-17: GSPro's picture 17 px down its window, so every tab's underline was missed.
    e = _engine(tmp_path)
    kept = []
    monkeypatch.setattr(e, "_keep_fixture_frame", lambda kind, frame=None: kept.append(kind))
    course = "Beaver Creek"
    unlit = _players_tab(course, {1: "Alex", 2: "Jamie"}, tab=_TAB_OFF)
    reads = [unlit] * 3 + [{"load_course": course}] * 3
    await _run_setup_watch(e, reads, until=lambda p: e.screen.i > len(reads), polls=1000)
    assert "setup_unlit" in kept and "no setup tab ever read as selected" in caplog.text
    kept.clear()
    caplog.clear()
    e2 = _engine(tmp_path / "lit")
    monkeypatch.setattr(e2, "_keep_fixture_frame", lambda kind, frame=None: kept.append(kind))
    reads = [_players_tab(course, {1: "Alex", 2: "Jamie"})] * 3 + [{"load_course": course}] * 3
    await _run_setup_watch(e2, reads, until=lambda p: e2.screen.i > len(reads), polls=1000)
    assert "setup_unlit" not in kept and "no setup tab ever read" not in caplog.text


async def test_setup_front_nine_only(tmp_path):
    e, r = await _setup_then_load(tmp_path, [_holes_tab("Beaver Creek", True, False)] * 2)
    assert (r.start_hole, r.holes) == (1, 9)


async def test_setup_back_nine_only(tmp_path):
    e, r = await _setup_then_load(tmp_path, [_holes_tab("Beaver Creek", False, True)] * 2)
    assert (r.start_hole, r.holes) == (10, 9)


async def test_setup_unchecking_a_nine_after_the_opener_was_composed_recomposes_it(tmp_path):
    course = "Beaver Creek"
    players = _players_tab(course, {1: "Alex", 2: "Jamie"})
    # The opener is composed for 18 on the PLAYERS tab, then the back nine is unchecked and Play pressed.
    e, r = await _setup_then_load(tmp_path, [players] * 5 + [_holes_tab(course, True, False)] * 5)
    assert (r.start_hole, r.holes) == (1, 9)


async def test_a_quick_holes_tab_visit_between_polls_is_caught_by_the_sampler(tmp_path):
    import time
    from PIL import Image

    # Premonition, 10-21: the back nine unchecked and Play pressed within a few seconds, all while the
    # watch was busy reading the PLAYERS tab, so it never saw HOLES and called the round 18 holes.
    course = "Beaver Creek"
    players, nines = _players_tab(course, {1: "Alex", 2: "Jamie"}), _holes_tab(course, True, False)
    loading = {"load_course": course}

    class Busy(_PixelSetupScreen):
        # PLAYERS until the watch reads it; the HOLES tab for as long as that read is busy (until the
        # sampler has caught the nines, however slow the machine); then the course loads.
        def __init__(self):
            super().__init__([])
            self.frame, self.busy = players, True

        def setup_frame(self):
            return self.frame

        def region(self, name):
            return name

        def grab(self, region):
            return Image.new("L", (4, 4), int(self.region_tones([region], self.setup_frame())[region].mean))

        def read_region_lines_cached(self, names, image, cache):
            if self.busy and image is players:
                self.busy, self.frame = False, nines
                deadline = time.monotonic() + 30
                while e._holes_snap is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.frame = loading
            return super().read_region_lines_cached(names, image, cache)

    from commentator.league import League

    e = _engine_with(tmp_path, League({}))
    p = await _run_setup_watch(e, None, until=lambda p: p is not None and p.aired, polls=3000, screen=Busy())
    assert p is not None and p.aired
    assert (p.round.start_hole, p.round.holes, p.round.holes_confirmed) == (1, 9, True)


async def test_a_holes_sample_from_an_earlier_setup_is_not_used(tmp_path):
    import time

    e, r = await _setup_then_load(tmp_path, [])
    assert r.holes == 18 and not r.holes_confirmed   # never on the HOLES tab: GSPro's default, unconfirmed
    e._pending_opening = None
    e._holes_snap = (time.monotonic() - 5, (10, 9))   # caught before this setup screen came up
    library = {"load_course": "COURSE LIBRARY"}
    p = await _run_setup_watch(e, [library, _players_tab("Beaver Creek", {1: "Alex", 2: "Jamie"}),
                                   {"load_course": "Beaver Creek"}],
                               until=lambda p: p is not None and p.aired)
    assert p is not None and (p.round.start_hole, p.round.holes) == (1, 18)


async def test_a_holes_sample_from_the_course_before_is_not_used(tmp_path):
    import time

    # Straight from course A's setup (HOLES sampled between polls) to course B's: that sample could be
    # A's, so B keeps GSPro's unconfirmed default.
    a = _players_tab("Augusta National", {1: "Alex", 2: "Jamie"})
    b = _players_tab("Beaver Creek", {1: "Alex", 2: "Jamie"})
    e = _engine(tmp_path)

    class Switch(_PixelSetupScreen):
        last = 0.0

        def setup_frame(self):
            frame = super().setup_frame()
            if frame is b and e._holes_snap is None:
                e._holes_snap = (self.last + 0.001, (10, 9))
            self.last = time.monotonic()
            return frame

    p = await _run_setup_watch(e, None, until=lambda p: p is not None and p.aired,
                               screen=Switch([a, a, b, b, {"load_course": "Beaver Creek"}]))
    assert p is not None and (p.round.start_hole, p.round.holes, p.round.holes_confirmed) == (1, 18, False)


def test_an_unconfirmed_hole_count_is_not_announced(tmp_path):
    e = _engine(tmp_path)
    e._setup_holes = (1, 18)   # the setup screen's default; its HOLES tab was never read
    r = e._build_round(["MikeD"], "Somewhere", {}, is_league=False)
    facts = " ".join(r.opening_facts({}, None, None))
    assert "Holes in this round" not in facts and "don't say a number of holes" in facts
    e._setup_holes_read = True
    r = e._build_round(["MikeD"], "Somewhere", {}, is_league=False)
    assert "Holes in this round: 18." in r.opening_facts({}, None, None)


def test_a_practice_round_with_half_a_team_says_who_isnt_here(tmp_path):
    e = _engine(tmp_path)
    solo = e._league_facts(e._build_round(["MikeD"], "Somewhere", {}, is_league=False))
    assert solo[0].startswith("Only Mike of Aces is playing this round; Sarah is not here.")
    both = e._league_facts(e._build_round(["MikeD", "Sarah"], "Somewhere", {}, is_league=False))
    assert not any(f.startswith("Only ") for f in both)


def test_a_round_with_no_league_players_drops_the_league_framing(tmp_path):
    e = _engine(tmp_path)
    guest = e._build_round(["David"], "Somewhere", {}, is_league=False)
    e._start_round(guest)
    _, opener = e._opener_io(guest)
    assert "plays in" in opener and "This is a practice round, not a league match" not in opener
    assert any("plays in" in f for f in e._roster_facts())
    member = e._build_round(["MikeD"], "Somewhere", {}, is_league=False)
    assert not e._no_members(member) and "This is a practice round" in e._opener_io(member)[1]


def test_a_league_opener_makes_the_league_race_its_storyline_and_practice_does_not(tmp_path):
    e = _engine(tmp_path)
    league, _ = e._opener_io(e._build_round(["MikeD", "Sarah"], "Somewhere", {}, is_league=True))
    practice, _ = e._opener_io(e._build_round(["MikeD", "Sarah"], "Somewhere", {}, is_league=False))
    assert "league race the storyline" in league and "pick one storyline" not in league
    assert "pick one storyline" in practice and "league race" not in practice


def test_the_opener_gives_a_back_nine_start_its_own_par(tmp_path):
    from commentator.course_card import CourseCard

    e = _engine(tmp_path)
    r = e._build_round(["MikeD"], "Somewhere", {}, is_league=False)
    r.start_hole, r.start_hole_assumed, r.holes = 10, False, 9
    r.apply_course_card(CourseCard(name="Somewhere", par={h: 4 for h in range(1, 19)} | {1: 5, 10: 3},
                                   index={}))
    assert "First hole: hole 10, par 3." in e._opener_io(r)[1]


def test_the_opener_and_trivia_get_the_courses_gspro_listing(tmp_path):
    from commentator.course_card import CourseCard
    from commentator.prompts import trivia_prompt

    e = _engine(tmp_path)
    r = e._build_round(["MikeD", "Sarah"], "Somewhere", {}, is_league=False)
    r.format = "scramble"
    bare_prompt, bare = e._opener_io(r)
    assert "GSPro listing" not in bare and "brief touch of colour" not in bare_prompt
    r.apply_course_card(CourseCard(name="Somewhere", par={h: 4 for h in range(1, 19)}, index={},
                                   description="Somewhere was laid out in 1922 along a river. " * 30,
                                   styles=["parkland", "historic"]))
    prompt, facts = e._opener_io(r)
    # The round's own facts all stay, and lead; the course's are colour, after them.
    lines, n = facts.splitlines(), len(bare.splitlines())   # (the last of the round's is the clock's)
    assert lines[:n - 1] == bare.splitlines()[:-1] and lines[n - 1].startswith("It's ")
    assert lines[n].startswith("About the course, from its GSPro listing")
    assert "This round's format" in facts and "Playing: " in facts
    assert facts.index("Playing: ") < facts.index("GSPro listing") < facts.index("GSPro tags")
    assert "never its subject" in prompt
    about = next(line for line in facts.splitlines() if "GSPro listing" in line)
    assert about.endswith(r.course_card.description) and len(about) > 1300   # whole, not trimmed
    r.course_card.description = "Somewhere was laid out in 1922 along a river. " * 100   # an outlier
    about = next(line for line in e._opener_io(r)[1].splitlines() if "GSPro listing" in line)
    assert 3900 < len(about) - about.index("Somewhere") <= 4000 and about.endswith("river.")
    r.course_card.description = "Somewhere was laid out in 1922 along a river. " * 30
    assert "GSPro tags the course: parkland, historic." in facts
    from commentator.facts import course_listing_facts
    _, trivia = trivia_prompt(course="Somewhere", title="Somewhere Club", article="An article.",
                              listing=course_listing_facts(r.course_card))
    assert "laid out in 1922" in trivia and "parkland" in trivia
    r.course_card.name_unsure = True   # read off a name another course has too
    assert "GSPro listing" not in e._opener_io(r)[1]


def test_a_round_takes_the_setup_holes_and_the_next_one_reads_its_own(tmp_path):
    e = _engine(tmp_path)
    e._setup_holes = (10, 9)
    r = e._build_round(["MikeD"], "Somewhere", {"hole_count": 18, "start_hole": 1}, is_league=False)
    assert (r.start_hole, r.holes) == (10, 9)   # the setup screen beats the schedule's guess
    e._start_round(r)
    assert e._setup_holes is None
    r2 = e._build_round(["MikeD"], "Somewhere", {"hole_count": 18, "start_hole": 1}, is_league=False)
    assert (r2.start_hole, r2.holes) == (1, 18)


def test_putts_are_strokes_from_the_green_with_any_club():
    # Par 4, as the PGA Tour counts putts: a wedge chipped off the green is a putt, a putt from the
    # fringe isn't. Putts = the wedge + the putt on the green + the conceded tap-in (card 6).
    r = Round(league=LEAGUE, gspro_players=["Mike"], course="X", scheduled_format=None, holes=1)
    r.par = {1: 4}
    r.card_scores = {"Mike": {1: 6}}
    r.scorecard_seen = True
    shots = [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "green"),
             rec("Mike", 1, 4, 3, "green", "fringe", "SW"), rec("Mike", 1, 4, 4, "fringe", "green", "PT"),
             rec("Mike", 1, 4, 5, "green", "green", "PT")]
    for s in shots:
        s.round_id = r.id
    st = r.player_stats("Mike", shots)
    assert st.putts == 3 and st.putt_holes == 1 and st.three_putts == 1
    assert r.side_stats(r.sides[0], shots).putts == 3


def test_putter_mode_overrides_the_launch_guess():
    chip = Shot(ball_speed=12, vla=None, club=None)
    assert chip.is_putt                       # the speed-and-launch guess
    chip.putter = False                       # GSPro: putter not selected
    assert not chip.is_putt
    fringe = Shot(ball_speed=25, vla=8, club="SW", putter=True)
    assert fringe.is_putt


def test_a_tee_shot_conceded_inside_the_gimme_is_a_one_putt_hole():
    r = Round(league=LEAGUE, gspro_players=["Mike"], course="X", scheduled_format=None, holes=1)
    r.par = {1: 3}
    r.card_scores = {"Mike": {1: 2}}
    r.scorecard_seen = True
    shots = [rec("Mike", 1, 3, 1, "tee", "green", "7I")]
    for s in shots:
        s.round_id = r.id
    st = r.player_stats("Mike", shots)
    assert st.putts == 1 and st.putt_holes == 1


def test_a_chip_in_is_a_zero_putt_hole():
    r = Round(league=LEAGUE, gspro_players=["Mike"], course="X", scheduled_format=None, holes=2)
    r.par = {1: 4, 2: 4}
    r.card_scores = {"Mike": {1: 3, 2: 4}}
    r.scorecard_seen = True
    shots = [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "rough", "8I"),
             rec("Mike", 1, 4, 3, "rough", "green", "SW"),   # chipped in
             rec("Mike", 2, 4, 1, "tee", "fairway", "DR"), rec("Mike", 2, 4, 2, "fairway", "green", "8I"),
             rec("Mike", 2, 4, 3, "green", "green", "PT"), rec("Mike", 2, 4, 4, "green", "green", "PT")]
    for s in shots:
        s.round_id = r.id
    st = r.player_stats("Mike", shots)
    assert st.putts == 2 and st.putt_holes == 2
    side = r.side_stats(r.sides[0], shots)
    assert side.putts == 2 and side.putt_holes == 2


def _solo(card, pars, holes=1):
    r = Round(league=LEAGUE, gspro_players=["Mike"], course="X", scheduled_format=None, holes=holes)
    r.par = pars
    r.card_scores = {"Mike": card}
    r.scorecard_seen = True
    return r


def _own(r, shots):
    for s in shots:
        s.round_id = r.id
    return shots


def test_a_mulligan_is_left_out_of_the_round_stats():
    # Par 4: a drive into the trees taken back, the re-hit in the fairway, on, two putts (card 4).
    r = _solo({1: 4}, {1: 4})
    bad = rec("Mike", 1, 4, 1, "tee", "rough", "DR")
    bad.mulligan = True
    shots = _own(r, [bad, rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "green"),
                     rec("Mike", 1, 4, 3, "green", "green", "PT"), rec("Mike", 1, 4, 4, "green", "green", "PT")])
    for st in (r.player_stats("Mike", shots), r.side_stats(r.sides[0], shots)):
        assert st.fir == (1, 1) and st.gir == (1, 1) and st.putts == 2 and st.penalties == 0


def test_a_pick_up_is_not_putts_or_penalties():
    # Cabot Cliffs 11, par 4: four strokes into the trees, then picked up. GSPro scores it 8.
    r = _solo({1: 8}, {1: 4})
    shots = _own(r, [rec("Mike", 1, 4, n, "tee" if n == 1 else "rough", "rough", "DR" if n == 1 else "7I")
                     for n in (1, 2, 3, 4)])
    shots[-1].hud = Hud(lie="green")
    r.picked_up.add(("Mike", 1))
    st = r.player_stats("Mike", shots)
    assert st.gross == 8 and st.putts == 0 and st.putt_holes == 0 and st.penalties == 0
    assert any("picked up" in f for f in r._side_facts(r.sides[0], r.side_stats(r.sides[0], shots), None))


def test_a_greenside_bunker_just_past_thirty_yards_is_a_sand_save_chance():
    r = _solo({1: 4}, {1: 4})
    sand = rec("Mike", 1, 4, 3, "sand", "green", "SW")
    sand.hud = Hud(lie="green", to_pin="30.2 yards")
    shots = _own(r, [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "sand"),
                     sand, rec("Mike", 1, 4, 4, "green", "green", "PT")])
    assert r.player_stats("Mike", shots).sand == (1, 1)
    sand.hud = Hud(lie="green", to_pin="120 yards")      # a fairway bunker isn't a sand save
    assert r.player_stats("Mike", shots).sand == (0, 0)


def test_the_longest_drive_is_the_total_distance():
    r = _solo({1: 4}, {1: 4})
    drive = rec("Mike", 1, 4, 1, "tee", "fairway", "DR")
    drive.hud = Hud(lie="fairway", tiles={"carry (game)": "262 yds", "total length": "291 yds"})
    st = r.side_stats(r.sides[0], _own(r, [drive]))
    assert st.longest_drive == 291
    assert any("longest drive went 291 yards" in f for f in r._side_facts(r.sides[0], st, None))


async def test_a_putt_is_logged_as_the_putter_whatever_the_club_box_read(tmp_path):
    import time

    from commentator.sources.gspro_log import parse_events

    e = _engine(tmp_path)
    base, impact = e.gspro.fires, time.monotonic()
    for ev in parse_events("* ------- Shot Fired! ------- *\nLaunchExt - Putting Mode\n"):
        e.gspro.apply(ev)
    shot = Shot(club="DR", ball_speed=3.9)   # a late HUD read caught the next tee's driver
    await e._read_putter(shot, base, impact, wait=0.0)
    assert shot.club == "PT" and shot.is_putt


async def test_no_recap_on_a_hole_change_after_the_round_or_onto_another_course(tmp_path):
    from commentator.models import HoleChangeEvent

    e = _engine(tmp_path)
    e.cfg.commentary.segments_on_hole_change = True
    e.state.current_hole, e.current_course = "Hole 9 Par 4", "Sheep Ranch"
    r = Round(league=LEAGUE, gspro_players=["Mike"], course="Sheep Ranch", scheduled_format=None, holes=9)
    r.ended = True
    e.round = r
    before = len(e.live_llm.prompts)
    await e.handle_hole_change(HoleChangeEvent(previous="Hole 9 Par 4", current="Hole 1 Par 4", course="Sheep Ranch"))
    e.round = None
    await e.handle_hole_change(HoleChangeEvent(previous="Hole 1 Par 4", current="Hole 1 Par 5", course="Torrey South"))
    assert len(e.live_llm.prompts) == before


def test_practice_closer_judges_form_against_the_handicap_without_net():
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Wynn", scheduled_format=None, holes=3, is_league=False)
    r.apply_scorecard(Scorecard(holes=list(range(1, 19)), par={1: 4, 2: 3, 3: 5}, index={1: 5, 2: 9, 3: 1},
                                scores={"MIKED": {1: 4, 2: 5, 3: 5}, "SCORECARD": {}}))
    facts = "\n".join(r.closing_facts([], {}))
    # A 12 index predicts +2 over 3 holes; Mike shot +2.
    assert "plays off a 12 handicap index, which predicts about 2 over par over 3 holes; 2 over par is right around" in facts
    assert "net 1" not in facts and "handicap strokes that's" not in facts


def test_meta_talk_and_bare_acknowledgements():
    from commentator.grounding import bare_acknowledgement, meta_talk
    assert meta_talk("We'll move on without inventing a story.")
    assert meta_talk("There's no shot-by-shot record to dissect.")
    assert meta_talk("That's not in the facts, Duke.")
    assert not meta_talk("A real flusher, right at the flag.")
    assert bare_acknowledgement("I did, Duke.") and bare_acknowledgement("Yes.")
    assert not bare_acknowledgement("I did, and he's never going to live down that hook.")


def test_note_keywords_need_the_note_not_just_a_word():
    from commentator.grounding import note_keywords, uses_note
    keys = note_keywords("Built this booth. An occasional light ribbing is fine, but don't lean on it.",
                         {"josh"})
    assert keys == {"built", "booth"}
    assert uses_note("Josh, the man who built this booth, steps up.", keys)
    assert not uses_note("Here in the booth, we liked that one.", keys)   # one word isn't the note
    assert note_keywords("Pat Miller's grandmother; they play together.", {"pat", "miller"}) == {"grandmother"}
    assert not uses_note("Best ball in the league tonight.", note_keywords("Best putter in the league", set()))


def _noted_league():
    return League({
        "league_name": "Test League",
        "teams": [
            {"name": "Aces", "players": [{"name": "Josh", "notes": "Built this booth."},
                                         {"name": "Sam"}]},
            {"name": "Duffers", "players": [{"name": "Tony"}, {"name": "Priya"}]},
        ],
    })


def test_a_note_is_capped_per_round(tmp_path):
    from commentator.models import Line
    e = _engine_with(tmp_path, _noted_league())
    e._start_round(Round(league=e.league, gspro_players=["Josh"], course="X", scheduled_format=None))
    line = Line("pbp", "Josh, who built this booth, steps up.")
    for _ in range(Engine.NOTE_USES_PER_ROUND):
        assert e._grounded([line], "Josh steps up.", mode="round")[0]
        e._write_transcript([line], kind="banter")
    good, problems = e._grounded([Line("color", "The booth builder himself, Josh.")], "Josh.", mode="round")
    assert not good and any("used enough" in p for p in problems)
    assert any("leave alone" in f and "Josh" in f for f in e._format_facts())
    # A new round resets the count.
    e._start_round(Round(league=e.league, gspro_players=["Josh"], course="X", scheduled_format=None))
    assert e._grounded([line], "Josh steps up.", mode="round")[0]


def test_a_line_holds_a_commentator_only_to_a_call_made_out_loud(tmp_path):
    # From a real round: "a chance to finish with a clean statement" became "You've called this a clean
    # finish", and the closer built on it.
    from commentator.models import Line
    e = _engine_with(tmp_path, _noted_league())
    e._start_round(Round(league=e.league, gspro_players=["Josh"], course="X", scheduled_format=None))
    e._write_transcript([Line("pbp", "Now the eighteenth, and a chance to finish with a clean statement.")])
    cited = Line("color", "You\u2019ve called this a clean finish. That prediction's getting nervous.")
    good, problems = e._grounded([cited], "", mode="result")
    assert not good and any("prediction nobody made" in p for p in problems)
    assert not e._grounded([Line("pbp", "My prediction looks shaky now.")], "", mode="result")[0]
    assert not e._grounded([Line("pbp", "That prediction's getting nervous.")], "", mode="result")[0]
    e._write_transcript([Line("pbp", "I think that was a pull.")])   # a description, not a call
    assert not e._grounded([cited], "", mode="result")[0]
    reply = [Line("pbp", "I predict he'll miss this left."), Line("color", "Your prediction is brave.")]
    assert e._grounded(reply, "", mode="result")[0] == reply   # a call earlier in the same response
    assert e._grounded([Line("color", "My prediction: he holes this one.")], "", mode="result")[0]   # a new one
    assert e._grounded([Line("color", "You called that a fresh chance. Scenic route.")], "", mode="result")[0]   # quoting
    assert not any("calls the booth made" in f for f in e._format_facts())
    assert any("Nobody in the booth made a call" in f for f in e._call_facts(whole_round=True))

    e._write_transcript([Line("pbp", "Four feet, right to left. I think this slides by.")])
    assert e._grounded([Line("color", "You called it slipping by, and it dropped.")], "", mode="result")[0]
    assert e._grounded([Line("pbp", "As I predicted, it held its line.")], "", mode="result")[0]
    assert not e._grounded([Line("color", "As I predicted, it held its line.")], "", mode="result")[0]   # not his call
    assert any('the only ones to hold anyone to' in f and "I think this slides by" in f for f in e._format_facts())

    # From a real round: color backed a simple tee shot himself, then told pbp "You called for simple".
    e._calls.clear()
    e._write_transcript([Line("color", "After three holes of adventure, I'm backing him to keep this one simple.")])
    good, problems = e._grounded([Line("color", "You called for simple, and he kept it simple.")], "", mode="result")
    assert not good and any("a call the speaker made himself" in p for p in problems)
    assert e._grounded([Line("color", "You said the pin was tucked away.")], "", mode="result")[0]   # not his call
    e._write_transcript([Line("color", "After five pars, I fancy he'll keep the card level.")])
    assert not e._grounded([Line("color", "You said keep the card level.")], "", mode="result")[0]
    assert e._grounded([Line("pbp", "Your call was fairway, Duke.")], "", mode="result")[0]   # his call, rightly
    assert e._grounded([Line("color", "I called for simple, and he kept it simple.")], "", mode="result")[0]
    e._write_transcript([Line("pbp", "I fancy he'll miss this one left.")])   # both called: can't tell which
    assert e._grounded([Line("color", "You called for simple, and he kept it simple.")], "", mode="result")[0]

    # Two holes on, it's no longer this hole's or the last's, but the closer may still hold them to it.
    e.round.seq += 2
    assert not e._grounded([cited], "", mode="result")[0]
    assert e._grounded([Line("color", "Your prediction on that putt aged badly.")], "", mode="round")[0]
    # A new round starts with no calls.
    e._start_round(Round(league=e.league, gspro_players=["Josh"], course="X", scheduled_format=None))
    assert not e._grounded([Line("color", "Your prediction on that putt aged badly.")], "", mode="round")[0]


def test_a_call_dropped_unheard_is_forgotten(tmp_path):
    # Riviera, 2026-12-02: "I'm calling it in" was queued, dropped at the next swing, and later quoted
    # back ("You called Derek's putt in"). Only what airs is the booth's to remember.
    from commentator.models import Line, queue_line, settle_line
    e = _engine_with(tmp_path, _noted_league())
    e._start_round(Round(league=e.league, gspro_players=["Josh"], course="X", scheduled_format=None))
    unheard = Line("pbp", "Five feet for par on the last. I'm calling it in.")
    heard = Line("pbp", "Quick and downhill from there, so I fancy this sliding by.")
    cited = Line("color", "As you predicted, it dropped.")
    for line in (unheard, heard):
        queue_line(line)
    e.state.record_lines([unheard])
    e._write_transcript([unheard], "preshot")
    assert len(e._calls) == 1   # queued: a reaction written meanwhile may still lean on it
    assert e._grounded([cited], "", mode="result")[0]
    settle_line(unheard, False)
    assert not e._calls and unheard not in e.state.recent_lines
    assert not e._grounded([cited], "", mode="result")[0]
    e.state.record_lines([heard])
    e._write_transcript([heard], "preshot")
    settle_line(heard, True)
    assert [c.text for c in e._calls] == [heard.text] and heard in e.state.recent_lines
    from commentator.grounding import ngrams
    assert ngrams(heard.text, 6) <= e._season_phrases and not ngrams(unheard.text, 6) & e._season_phrases


def test_a_dropped_line_gives_back_its_place_and_its_grade(tmp_path):
    from commentator.models import Line, queue_line, settle_line
    from commentator.state import SessionState
    s = SessionState(recent_lines_max=1)
    a, b = Line("pbp", "a"), Line("pbp", "b")
    for line in (a, b):
        s.record_lines([line])
    s.forget(a)   # pushed out already: it mustn't come back later
    s.forget(b)
    assert list(s.recent_lines) == []
    heard = Line("pbp", "heard")
    s.record_lines([heard])
    s.record_lines([b])
    s.forget(b)   # the line it pushed out returns
    assert list(s.recent_lines) == [heard]

    e = _engine_with(tmp_path, _noted_league())
    graded = lambda: e.store.db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]  # noqa: E731
    playing, cut = Line("color", "I say it slides by."), Line("color", "I say it drops.")
    for line in (playing, cut):
        queue_line(line)
        e._grade_prediction(("color", False, "1", line), made=False)   # the putt finished first
    assert graded() == 0
    settle_line(playing, True)
    settle_line(cut, False)
    assert graded() == 1


def test_a_reaction_written_at_setup_leans_on_the_putt_call_only_once_heard(tmp_path):
    # Riviera, 2026-12-02: "I'm calling it in" was dropped, then "You called Derek's putt in" aired.
    from commentator.engine.preshot import _said_call
    from commentator.flight_pick import FlightPlan
    from commentator.models import Line, queue_line, settle_line
    e = _engine_with(tmp_path, _noted_league())
    e._start_round(Round(league=e.league, gspro_players=["Josh"], course="X", scheduled_format=None))
    call = Line("color", "Eight feet for par. I'm calling it in.")
    queue_line(call)
    plan = FlightPlan(player=None, to_pin=None, is_putt=True, predicted=True, call_line=call)
    plan.reactions["holed_reply"] = "Told you."
    assert e._reaction_uncalled(plan, "holed", "In it goes!")   # still playing: the reaction would cut it
    settle_line(call, True)
    assert e._reaction_uncalled(plan, "holed", "In it goes!") is None
    call = Line("color", "Eight feet for par. I'm calling it in.")
    queue_line(call)
    plan.call_line = call
    settle_line(call, False)
    assert e._reaction_uncalled(plan, "holed", "You called Derek's putt in, and in it went.")
    assert e._reaction_uncalled(plan, "holed", "In it goes!")   # the reply leans on it
    assert e._reaction_uncalled(plan, "missed", "Slides by on the low side.") is None
    assert e._reaction_uncalled(plan, "holed", "You said he'd sink it, and he did.")

    say = lambda text: [Line("color", text)]  # noqa: E731
    assert _said_call(say("I say it slides by."), "color", make=False)   # makes_call misses this one
    assert not _said_call(say("I say it slides by."), "color", make=True)   # not the call he was given
    assert not _said_call(say("Derek needs this one to drop for par."), "color", make=True)
    assert not _said_call(say("I'm calling it in."), "pbp", make=True)
    assert not _said_call(say("I think it won't drop."), "color", make=True)   # nor a miss, said that way
    assert not _said_call(say("If he makes this, it's birdie."), "color", make=True)   # the stakes, not a call
    assert _said_call(say("It’ll drop."), "color", make=True)
    assert _said_call(say("Je parie qu'il va rentrer."), "color", make=True, english=False)


def test_a_call_is_tied_to_the_stroke_it_was_about_and_settled_by_it(tmp_path):
    # Riviera, 2026-11-14: 16's "I'm calling it in" was held to 17's putt, and "a birdie look next"
    # was called delivered after a par. Each call now carries its stroke and how that came out.
    from commentator.models import Line
    e = _engine_with(tmp_path, _noted_league())
    e._start_round(Round(league=e.league, gspro_players=["Josh", "Sam"], course="X", scheduled_format=None))
    e._write_transcript([Line("pbp", "Five feet. I'm calling it in.")], "preshot", about=("Josh", len(e.state.shots), e._shot_seq))
    assert any("I'm calling it in" in f and "not hit yet, still undecided" in f for f in e._format_facts())
    e.state.shots += [rec("Sam", 1, 4, 3, "green", "green", "PT"), rec("Josh", 1, 4, 3, "green", "green", "PT")]
    assert any("Josh's putt for birdie: struck, result not known yet" in f for f in e._format_facts())
    e.state.shots[-1].outcome = "missed"
    e.state.shots.append(rec("Josh", 1, 4, 4, "green", "green", "PT"))   # his next putt isn't the call's
    facts = " ".join(e._format_facts())
    assert "Josh's putt for birdie: missed. Settled" in facts and "never hold it to a later shot" in facts
    # A reaction's call is about that player's next stroke, after the one the handler (impact 7) played,
    # even when another stroke is recorded in between.
    e._write_transcript([Line("color", "I'm calling a birdie look next.")], "reaction", impact_seq=7, after=True)
    josh_tee, sam_tee, josh_2nd = (rec("Josh", 2, 4, 1, "tee", "fairway", "DR"), rec("Sam", 2, 4, 1, "tee", "rough", "DR"),
                                   rec("Josh", 2, 4, 2, "fairway", "rough"))
    josh_tee.impact_seq, josh_2nd.impact_seq, josh_3rd = 7, 8, rec("Josh", 2, 4, 3, "rough", "green")
    josh_3rd.impact_seq = 9
    e.state.shots += [sam_tee, josh_3rd, josh_tee]   # handlers can record out of impact order
    assert "Josh's 7-iron (stroke 3)" in " ".join(e._call_facts(whole_round=True))   # all that's in so far
    e.state.shots.append(josh_2nd)
    assert "Josh's 7-iron (stroke 2): finished in the rough" in " ".join(e._call_facts(whole_round=True))


def test_an_alternate_shot_call_is_settled_by_the_partners_next_stroke(tmp_path):
    from commentator.models import Line
    e = _engine_with(tmp_path, LEAGUE)
    e._start_round(Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course=None, scheduled_format="alternate shot"))
    assert e.round.format == "alternate"
    e._write_transcript([Line("color", "I'm calling this next putt in.")], "reaction", impact_seq=3, after=True)
    mike, sarah, mike_again = (rec("MikeD", 1, 4, 3, "green", "green", "PT"), rec("Sarah", 1, 4, 4, "green", "green", "PT"),
                               rec("MikeD", 1, 4, 5, "green", "green", "PT"))
    mike.impact_seq, sarah.impact_seq, mike_again.impact_seq = 3, 4, 5
    mike.outcome = sarah.outcome = "missed"
    e.state.shots += [mike, sarah, mike_again]
    facts = " ".join(e._call_facts(whole_round=True))
    assert "Sarah's putt for par: missed" in facts and "bogey" not in facts


def test_shot_facts_give_who_leads_in_a_practice_round(tmp_path):
    # Riviera, 2026-11-14: given only each player's own score, the booth had the leader "one behind".
    from commentator.grounding import check_line
    e = _engine_with(tmp_path, LEAGUE)
    e._start_round(Round(league=e.league, gspro_players=["MikeD", "Sarah"], course="X", scheduled_format=None,
                         holes=5, is_league=False))
    e.round.set_log_scores("MikeD", {1: 4, 2: 5})
    e.round.set_log_scores("Sarah", {1: 4, 2: 4})
    e.round.seq = 3
    facts = "\n".join(e._format_facts())
    assert "On the card after 2 holes: Sarah leads by 1 shot; Mike is 1 back." in facts
    assert "On the card after 2 holes" in " ".join(e._wrap_tally_facts())
    assert check_line("Mike's five leaves him one back of Sarah.", facts, "").ok
    assert not check_line("Sarah's four leaves her one behind.", facts, "").ok


def test_roster_facts_name_an_absent_partner(tmp_path):
    e = _engine_with(tmp_path, _noted_league())
    # Josh practising alone: Sam is not.
    e._start_round(Round(league=e.league, gspro_players=["Josh"], course="X", scheduled_format=None,
                         is_league=False))
    facts = " ".join(e._roster_facts())
    assert "Not playing this round: Sam" in facts and "Leave them out" in facts
    assert "Tony" not in facts   # only partners of someone playing
    assert e._who("Josh") == ("Josh", None)   # no "(Josh and Sam)" team label on every call
    e._start_round(Round(league=e.league, gspro_players=["Josh", "Sam"], course="X", scheduled_format=None))
    assert not any("Not playing" in f for f in e._roster_facts())
    assert e._who("Josh")[1] is not None


def test_a_lone_league_player_in_a_practice_scramble_is_a_side_of_one(tmp_path):
    # Josh played alone in a practice scramble against a family team: his side was his league team, so
    # the booth had partner Sam ("two-time defending champions") playing all night, and the other
    # team's ball pick went into Josh's calls.
    e = _engine_with(tmp_path, _noted_league())
    r = Round(league=e.league, gspro_players=["Tony", "Priya", "Josh"], course="X", scheduled_format="scramble",
              is_league=False, slot_names=["Tony", "Priya", "Josh"])
    e._start_round(r)
    josh = r.side_for("Josh")
    assert josh.players == ["Josh"] and josh.label == "Josh"
    assert r.side_for("Tony").players == ["Tony", "Priya"] and r.side_for("Tony").label == "Duffers"
    assert "Not playing this round: Sam" in " ".join(e._roster_facts())
    assert e._who("Josh") == ("Josh", None)
    e.gspro.pick, e.gspro._pick_stroke, e.gspro.current_hole = (1, 0), 1, 0   # Priya's ball picked
    assert "playing alone" in e._pick_facts(1, player="Josh")[0]
    assert not any("Priya" in f for f in e._format_facts(1, player="Josh"))
    assert "Priya's ball" in e._pick_facts(1, player="Tony")[0]
    # Alternate shot on one partner's profile isn't alternate shot: Josh is still alone.
    alt = Round(league=e.league, gspro_players=["Josh"], course="X", scheduled_format="alternate", is_league=False)
    e._start_round(alt)
    assert alt.format is None and alt.side_for("Josh").players == ["Josh"] and e._absent_partners()


def test_a_practice_scramble_keeps_the_league_teams_out_until_gspro_pairs_the_players(tmp_path):
    # Josh played a practice scramble with Tony: until GSPro paired them, the sides were the league
    # teams, and calls on Sam aired "Josh and Sam remain even par" all night.
    e = _engine_with(tmp_path, _noted_league())
    r = Round(league=e.league, gspro_players=["Josh", "Sam", "Tony", "Priya"], course="X",
              scheduled_format="scramble", is_league=False, slot_names=["Josh", "Sam", "Tony", "Priya"])
    e._start_round(r)
    assert e._who("Sam") == ("Sam", None)
    facts = r.opening_facts({}, None, None)
    assert any("teams aren't known yet" in f for f in facts)
    assert "Playing: Aces." not in facts and "Playing: Sam." in facts
    r.play_scramble([["Josh", "Tony"], ["Sam", "Priya"]])
    assert e._who("Sam") == ("Sam", "Sam & Priya")
    assert not any("teams aren't known yet" in f for f in r.opening_facts({}, None, None))


def test_a_one_person_scramble_team_is_recorded_as_an_individual_round(tmp_path):
    import json
    e = _engine_with(tmp_path, _noted_league())
    r = Round(league=e.league, gspro_players=["Tony", "Priya", "Josh"], course="X", scheduled_format="scramble",
              is_league=False, slot_names=["Tony", "Priya", "Josh"], holes=2)
    e._start_round(r)
    for g in ("Tony", "Priya", "Josh"):
        r.set_log_scores(g, {1: 4, 2: 3})
    assert r.side_format(r.side_for("Josh")) is None and r.player_format("Tony") == "scramble"
    e._record_round_stats(r, "test")
    rows = {row["side"]: row for row in e.store.db.execute("SELECT side, format, players FROM rounds")}
    assert rows["Josh"]["format"] is None and json.loads(rows["Josh"]["players"]) == ["Josh"]
    assert rows["Duffers"]["format"] == "scramble" and json.loads(rows["Duffers"]["players"]) == ["Tony", "Priya"]


def test_a_player_alone_in_alternate_shot_keeps_individual_stats_and_a_rename_keeps_colour_teams(tmp_path):
    from types import SimpleNamespace
    e = _engine_with(tmp_path, _noted_league())
    r = Round(league=e.league, gspro_players=["Tony", "Priya", "Josh"], course="X", scheduled_format="stroke",
              is_league=False,
              slot_names=["Tony", "Priya", "Josh"], holes=2)
    r.colour_teams = [["Tony", "Priya"], ["Josh"]]
    r.play_alternate(r.colour_teams)
    e._start_round(r)
    for g in ("Tony", "Priya", "Josh"):
        r.set_log_scores(g, {1: 4, 2: 3})
    e.state.shots.extend(ShotRecord(p, Shot(carry=200.0), "Hole 1", Hud(), [], round_id=r.id, par=4)
                         for p in ("Tony", "Priya", "Josh"))
    recorded = []
    e.store.record_player_round = lambda **kw: recorded.append(kw["player"])
    r.player_stats = lambda name, shots: SimpleNamespace(holes_scored=2)
    r.first_nine = lambda *a: None
    e._record_round_stats(r, "test")
    assert recorded == ["Josh"]
    # Pairs across the league teams: the calls name the colour partners, not the league's.
    r2 = Round(league=e.league, gspro_players=["Tony", "Priya", "Josh"], course="X", scheduled_format="stroke",
               is_league=False, slot_names=["Tony", "Priya", "Josh"], holes=2)
    r2.colour_teams = [["Tony", "Josh"], ["Priya"]]
    r2.play_alternate(r2.colour_teams)
    e.round = r2
    assert e._who("Priya") == ("Priya", None) and e._who("Tony")[1] == r2.side_for("Tony").label != "Duffers"
    e.round = r
    e.cfg.source.gspro_log_truth = True   # the lone player's own log lines are theirs; the pair's shared ball isn't attributed
    assert e._gspro_idx("Josh") == 2 and e._gspro_idx("Tony") is None
    # A corrected spelling follows into the colour teams, so a later scramble pick can't revive the old name.
    assert r.rename_player("Josh", "Joshua")
    assert r.colour_teams == [["Tony", "Priya"], ["Joshua"]]
    assert r.remove_player("Priya") and r.colour_teams == [["Tony"], ["Joshua"]]

def test_club_delivery_never_on_back_to_back_reactions(tmp_path):
    e = _engine_with(tmp_path, _noted_league())

    class Zero:
        def random(self):
            return 0.0
    e.rng = Zero()
    e._delivery_last = False
    assert e._delivery_turn(True)
    e._delivery_last = True
    assert not e._delivery_turn(True) and not e._delivery_turn(False)


def test_the_wrap_says_which_holes_found_the_water():
    r, card, shots = _three_hole_round()
    r.apply_scorecard(card)
    shots[10].tags.append("in_water")     # hole 3's wet 3-wood
    mike = r.side_for("Mike")
    assert r.side_stats(mike, shots).water_holes == [3]
    facts = "\n".join(r.closing_facts(shots, {}))
    assert "found the water on hole 3" in facts


def test_a_hole_recap_names_what_every_putt_is_for():
    from commentator.state import SessionState

    st = SessionState()
    st.shots = [rec("Mike", 1, 4, 1, "tee", "fairway", "DR"), rec("Mike", 1, 4, 2, "fairway", "green"),
                rec("Mike", 1, 4, 3, "green", "green", "PT"), rec("Mike", 1, 4, 4, "green", None, "PT")]
    for s in st.shots:
        s.hole = "hole 1"
    recap = st.hole_recap("hole 1")
    assert recap[2].startswith("Mike: stroke 3, putt for birdie") and recap[3] == "Mike: stroke 4, putt for par"


def test_a_hole_recap_counts_the_conceded_tap_in_as_a_putt():
    from commentator.state import SessionState

    st = SessionState()
    # Drive, wedge, a missed 24-footer, then a 12-footer left inside the gimme: three putts on the card.
    st.shots = [rec("Mike", 1, 4, 1, "tee", "rough", "DR"), rec("Mike", 1, 4, 2, "rough", "green"),
                rec("Mike", 1, 4, 3, "green", "green", "PT"), rec("Mike", 1, 4, 4, "green", "green", "PT")]
    for s in st.shots:
        s.hole = "hole 1"
    st.shots[2].outcome, st.shots[3].outcome = "missed", "conceded"
    recap = st.hole_recap("hole 1")
    assert recap[2].endswith(", missed")
    assert recap[3] == "Mike: stroke 4, putt for par, stopped inside the gimme circle"
    assert recap[4] == "Mike: conceded tap-in (counts as a putt)" and len(recap) == 5
    st.shots[3].outcome = "holed"
    assert st.hole_recap("hole 1")[3].endswith(", holed") and len(st.hole_recap("hole 1")) == 4


def test_classify_round_calls_a_second_round_on_a_posted_week_practice(tmp_path, monkeypatch):
    e = _engine(tmp_path)
    monkeypatch.setattr(e.store, "league_round_courses", lambda team: [])
    entry, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")
    assert practice is None and entry["week"] == 4
    # The Aces already posted Pebble Beach this season: the same pair back on it is practice.
    monkeypatch.setattr(e.store, "league_round_courses", lambda team: ["Wynn", "Pebble Beach"])
    _, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")
    assert practice and "already played week 4" in practice


def test_store_counts_one_league_round_per_round_not_per_side(tmp_path):
    from types import SimpleNamespace

    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    stats = SimpleNamespace(gross=40, par=36, fir=(0, 0), gir=(0, 0), scramble=(0, 0), sand=(0, 0), putts=0,
                            putt_holes=0, penalties=0, longest_drive=None, scores={}, source="card", holes_scored=9)
    for side in ("Mike", "Sarah"):
        s.record_round(course="Wynn", fmt="best ball", side=side, team="Aces", holes=9, stats=stats, strokes=0,
                       net_to_par=0, hole_number=lambda k: k)
    s.record_round(course="Wynn", fmt="best ball", side="Mike", team="Aces", holes=9, stats=stats, strokes=0,
                   net_to_par=0, hole_number=lambda k: k, is_league=False)
    assert s.league_round_courses("Aces") == ["Wynn"]
    assert s.league_round_courses("Duffers") == []


def test_classify_round_calls_the_wrong_nines_practice(tmp_path):
    e = _engine(tmp_path)
    entry = next(w for w in e.league.data["schedule"] if w.get("week") == 4)
    entry.update(start_hole=10, hole_count=9, holes="Back 9")
    e._setup_holes = (1, 18)     # the setup screen's default: the HOLES tab was never opened
    _, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")
    assert practice == "set up for all 18, but week 4 is Back 9"
    e._setup_holes = (1, 9)
    _, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")
    assert practice == "set up for the front 9, but week 4 is Back 9"
    e._setup_holes = (10, 9)
    entry_, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")
    assert practice is None and entry_["week"] == 4
    e._setup_holes = None        # no setup screen seen (booth started at the tee): the schedule stands
    assert e._classify_round(["MikeD", "Sarah"], "Pebble Beach")[1] is None


def test_classify_round_trusts_the_schedule_when_no_setup_tab_could_be_read(tmp_path, monkeypatch):
    # 11-17: GSPro letterboxed in its window, so no tab ever read as selected and the HOLES tab's back
    # nine went unread; the assumed 18 made Kyle and Mike's week 2 best ball a practice round.
    e = _engine(tmp_path)
    entry = next(w for w in e.league.data["schedule"] if w.get("week") == 4)
    entry.update(start_hole=10, hole_count=9, holes="Back 9")
    e._read_setup_holes({}, fresh=True, at=100.0)
    assert e._setup_holes == (1, 18) and not e._setup_holes_read
    entry_, practice = e._classify_round(["MikeD", "Sarah"], "Pebble Beach")
    assert practice is None and entry_["week"] == 4
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", entry_, True)
    assert (r.start_hole, r.holes) == (10, 9)
    e._setup_tab_lit_at = 101.0   # a tab was seen: HOLES would have been, so the 18 is the setup's
    assert e._classify_round(["MikeD", "Sarah"], "Pebble Beach")[1] == "set up for all 18, but week 4 is Back 9"
    e._setup_tab_lit_at = float("-inf")
    monkeypatch.setattr(type(e), "_log_rounds", property(lambda self: True))
    e.gspro.first_hole = 9        # GSPro's log has the round starting on hole 10
    assert e._unread_holes() == (10, 9)
    e.gspro.first_hole = 0
    assert e._unread_holes() is None


def _match_tab(course, mode):
    return {"setup_course": f"Play {course}", "setup_game_mode": mode,
            "tones": {"setup_players_tab": _TAB_OFF, "setup_match_tab": _TAB_ON}}


async def test_setup_scramble_game_mode_makes_a_two_player_round_one_team(tmp_path):
    e, r = await _setup_then_load(tmp_path, [_match_tab("Beaver Creek", "SCRAMBLE")] * 2)
    assert r.format == "scramble" and [s.gspro for s in r.sides] == [["Alex", "Jamie"]]


async def test_setup_alternate_shot_game_mode_makes_a_two_player_round_one_ball(tmp_path):
    e, r = await _setup_then_load(tmp_path, [_match_tab("Beaver Creek", "ALTERNATE SHOT (STROKE)")] * 2)
    assert r.format == "alternate" and [s.gspro for s in r.sides] == [["Alex", "Jamie"]] and r.no_scramble
    assert not r.anonymous_players()   # GSPro names whoever's hitting
    assert "isn't known" not in " ".join(r.format_facts())


async def test_setup_any_other_game_mode_leaves_the_format_alone(tmp_path):
    e, r = await _setup_then_load(tmp_path, [_match_tab("Beaver Creek", "STROKE PLAY")] * 2)
    assert r.format is None and len(r.sides) == 2


async def test_setup_shamble_stops_the_log_calling_it_a_scramble(tmp_path):
    e, r = await _setup_then_load(tmp_path, [_match_tab("Beaver Creek", "SHAMBLE")] * 2)
    e._start_round(r)
    e.gspro.teammates.add(frozenset((0, 1)))
    e._apply_log_corrections()
    assert r.no_scramble and r.format is None


def test_without_a_league_the_shot_goes_to_the_rounds_gspro_name(tmp_path):
    from commentator.league import League
    e = _engine(tmp_path)
    e.league = League.load(None)
    assert e._player("Alex E Shot 1 350 yds", None) is None          # no round yet
    e._start_round(e._build_round(["Alex", "Sam"], "Somewhere", {"hole_count": 9}, is_league=False))
    assert e._player("Alex E Shot 1 350 yds", None) == "Alex"
    assert e._player("SAM +1 Shot 2 120 yds", None) == "Sam"
    # After the tee GSPro adds the stroke ordinal and a bracketed score: "David 2nd (E) Shot 2".
    assert e._player("Alex 2nd (E) Shot 2 158.3 YDS", None) == "Alex"
    assert e._player("Sam 3rd (+5) Shot 3 4 FT 7", None) == "Sam"


async def test_a_round_ends_after_its_last_shot_is_recorded(tmp_path):
    import asyncio

    from commentator.models import RoundEndEvent
    e = _engine(tmp_path)
    e._start_round(e._build_round(["MikeD"], "Somewhere", {"hole_count": 9}, is_league=False))
    seen = []

    async def last_shot():
        await asyncio.sleep(0.2)
        seen.append(e.round.ended)
    e._shot_tasks.add(asyncio.create_task(last_shot()))
    await e.handle_round_end(RoundEndEvent(reason="final scorecard", abandoned=True))
    assert seen == [False] and e.round.ended


async def test_a_quit_after_a_full_nine_signs_off_on_the_holes_played(tmp_path):
    from commentator.models import RoundEndEvent
    e = _engine(tmp_path)
    r = e._build_round(["MikeD"], "Somewhere", {"hole_count": 18}, is_league=False)
    e._start_round(r)
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("MikeD", {q: 4 for q in range(1, 10)})
    r.seq = 10                      # walked to the tenth tee, then quit
    signed = []

    async def fake_sign_off(rr, stats):
        signed.append(max(st.holes_scored for st in stats.values()))
    e._sign_off = fake_sign_off
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert signed == [9]


@pytest.mark.parametrize("restart", [False, True])
async def test_a_wrong_holes_practice_quit_after_the_weeks_nine_is_the_league_round(tmp_path, restart):
    # League week 1, 2026-11-07: set up for 18 (the week is the front 9), so practice; quit after 9.
    from commentator.models import RoundEndEvent
    e = _engine(tmp_path)
    entry = next(w for w in e.league.data["schedule"] if w.get("week") == 4)
    entry.update(start_hole=1, hole_count=9, holes="Front 9")
    e._setup_holes = (1, 18)
    names = ["MikeD", "Sarah"]
    _, practice = e._classify_round(names, "Pebble Beach")
    r = e._build_round(names, "Pebble Beach", {}, is_league=False)
    e._note_holes_only(r, names, "Pebble Beach", practice)
    e._start_round(r)
    sid = e.store.db.execute("INSERT INTO shots (ts, session_id, player, is_putt, is_league, fmt) "
                             "VALUES (0, ?, 'MikeD', 0, 0, NULL)", (e.store.session_id,)).lastrowid
    e.state.record_shot(ShotRecord(player="MikeD", shot=Shot(club="Dr"), hud=Hud(), hole="Hole 1", tags=[],
                                   round_id=r.id, hole_seq=1, shot_number=1, shot_id=sid))
    r.start_hole, r.start_hole_assumed = 1, False
    r.par = {q: 4 for q in range(1, 19)}
    for g in names:
        r.set_log_scores(g, {q: 4 for q in range(1, 10)})
    r.seq = 10
    signed = []

    async def fake_sign_off(rr, stats):
        signed.append(rr.is_league)
    e._sign_off = fake_sign_off
    if restart:   # GSPro crashed on the 10th tee instead: not the team's quit, so it stays practice
        await e.handle_round_end(RoundEndEvent(reason="GSPro restarted", abandoned=True, restart=True))
        assert not r.is_league
        assert e.store.db.execute("SELECT MAX(is_league) FROM rounds").fetchone()[0] in (0, None)
        return
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert r.is_league and r.holes == 9 and r.schedule["week"] == 4 and signed == [True]
    rows = e.store.db.execute("SELECT is_league, complete, holes, team IS NOT NULL FROM rounds").fetchall()
    assert rows and all(tuple(x) == (1, 1, 9, 1) for x in rows)
    assert e.store.db.execute("SELECT MIN(is_league) FROM shots WHERE id > ?", (r.shot_floor,)).fetchone()[0] == 1
    # Its record, begun as it started, ends with it; its rows carry it.
    assert tuple(e.store.db.execute("SELECT kind, state FROM round_records WHERE uuid = ?", (r.uuid,)).fetchone()) \
        == ("round", "finished")
    assert {x[0] for x in e.store.db.execute("SELECT player_rounds.round_uuid FROM player_rounds UNION"
                                             " SELECT round_uuid FROM rounds")} == {r.uuid}
    assert tuple(e.store.db.execute("SELECT fmt, attributed FROM shots WHERE id = ?", (sid,)).fetchone()) == ("best_ball", 1)
    # No course card: the strokes still land on holes, so the team has a net.
    assert all(s.hole_strokes for s in r.sides if s.strokes)


def test_gspro_alternate_shot_survives_a_practice_becoming_the_league_round(tmp_path):
    e = _engine(tmp_path)
    entry = next(w for w in e.league.data["schedule"] if w.get("week") == 4)   # a best ball week
    r = e._build_round(["MikeD", "Sarah"], "Pebble Beach", {}, is_league=False)
    assert r.play_alternate([["MikeD", "Sarah"]])
    r.make_league(entry, 9)
    assert r.format == "alternate" and [s.gspro for s in r.sides] == [["MikeD", "Sarah"]]


@pytest.mark.parametrize("mike", [list(range(1, 11)),                  # Mike holed out on 10 too
                                  [1, 2, 3, 4, 6, 7, 8, 9]])           # no score on 5: not finished
async def test_a_wrong_holes_practice_not_stopped_at_the_weeks_nine_stays_practice(tmp_path, mike):
    from commentator.models import RoundEndEvent
    e = _engine(tmp_path)
    entry = next(w for w in e.league.data["schedule"] if w.get("week") == 4)
    entry.update(start_hole=1, hole_count=9, holes="Front 9")
    e._setup_holes = (1, 18)
    names = ["MikeD", "Sarah"]
    _, practice = e._classify_round(names, "Pebble Beach")
    r = e._build_round(names, "Pebble Beach", {}, is_league=False)
    e._note_holes_only(r, names, "Pebble Beach", practice)
    e._start_round(r)
    r.start_hole, r.start_hole_assumed = 1, False
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("MikeD", {q: 4 for q in mike})
    r.set_log_scores("Sarah", {q: 4 for q in mike if q < 10})
    r.seq = 10

    async def fake_sign_off(rr, stats):
        pass
    e._sign_off = fake_sign_off
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert not r.is_league


async def test_a_wrong_holes_practice_quit_short_of_the_weeks_holes_stays_practice(tmp_path):
    from commentator.models import RoundEndEvent
    e = _engine(tmp_path)
    entry = next(w for w in e.league.data["schedule"] if w.get("week") == 4)
    entry.update(start_hole=1, hole_count=9, holes="Front 9")
    e._setup_holes = (1, 18)
    names = ["MikeD", "Sarah"]
    _, practice = e._classify_round(names, "Pebble Beach")
    r = e._build_round(names, "Pebble Beach", {}, is_league=False)
    e._note_holes_only(r, names, "Pebble Beach", practice)
    assert r.league_if_holes is not None
    e._start_round(r)
    r.start_hole, r.start_hole_assumed = 1, False
    r.par = {q: 4 for q in range(1, 19)}
    for g in names:
        r.set_log_scores(g, {q: 4 for q in range(1, 12)})   # played on past the week's nine
    r.seq = 12
    e._sign_off = lambda rr, stats: __import__("asyncio").sleep(0)
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert not r.is_league


def test_a_quit_keeps_the_last_hole_when_a_phantom_side_never_scored(tmp_path):
    # GSPro 4.0: an OCR'd "; Tee" became a second player with no scores, and the finished hole 2
    # was dropped because that side had no score on it.
    e = _engine(tmp_path)
    r = e._build_round(["Josh", "; Tee"], "Paynes Valley", {"hole_count": 18}, is_league=False)
    e._start_round(r)
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("Josh", {1: 4, 2: 7})
    r.seq = 2
    e._record_round_stats(r, "quit early in GSPro", complete=False)
    assert r.stats_through == 2
    r.set_log_scores("Josh", {1: 4})   # the hole really was still being played
    e._record_round_stats(r, "quit early in GSPro", complete=False)
    assert r.stats_through == 1


def test_a_player_who_joined_late_is_stored_part_played_in_a_finished_round(tmp_path):
    e = _engine(tmp_path)
    r = e._build_round(["Paul", "Cody"], "Paynes Valley", {"hole_count": 18}, is_league=False)
    e._start_round(r)
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("Paul", {q: 4 for q in range(1, 19)})
    r.set_log_scores("Cody", {q: 5 for q in range(12, 19)})   # joined on the 12th
    r.seq = 18
    e._record_round_stats(r, "round complete")
    rows = dict(e.store.db.execute("SELECT side, complete FROM rounds").fetchall())
    assert rows == {"Paul": 1, "Cody": 0}
    assert e.store.season_rounds("Cody")["rounds"] == 0   # seven holes aren't a season round


async def test_a_quit_before_a_full_nine_still_gets_no_closer(tmp_path):
    from commentator.models import RoundEndEvent
    e = _engine(tmp_path)
    r = e._build_round(["MikeD"], "Somewhere", {"hole_count": 18}, is_league=False)
    e._start_round(r)
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("MikeD", {q: 4 for q in range(1, 9)})
    r.seq = 9
    signed = []

    async def fake_sign_off(rr, stats):
        signed.append(rr)
    e._sign_off = fake_sign_off
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert signed == []


async def test_quitting_stops_aside_work_still_being_paid_for(tmp_path):
    # Asides can't play once the round is over, so a story still being written and voiced is money
    # spent on nothing: its retries and its voice call are requests made after the quit.
    import asyncio

    from commentator.models import RoundEndEvent

    e = _engine(tmp_path)
    r = e._build_round(["MikeD"], "Somewhere", {"hole_count": 18}, is_league=False)
    e._start_round(r)
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("MikeD", {q: 4 for q in range(1, 5)})
    r.seq = 5

    async def forever():
        await asyncio.sleep(3600)
    e._aside_task(forever(), "aside-prep")
    e._aside_task(forever(), "trivia-prep")
    tasks = list(e._aside_tasks)
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert all(t.cancelled() or t.cancelling() for t in tasks)


def test_closing_facts_say_a_cut_short_round_has_no_finished_score():
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Pebble Beach", scheduled_format=None)
    r.holes, r.start_hole, r.start_hole_assumed = 18, 1, False
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("MikeD", {q: 4 for q in range(1, 10)})
    r.stats_through = 9
    facts = " ".join(r.closing_facts([], {}))
    assert "ended early, after 9 of 18 holes" in facts and "don't call it a completed round" in facts
    r.stats_through = None                                   # a finished round says nothing of the sort
    assert "ended early" not in " ".join(r.closing_facts([], {}))


def test_a_reaction_links_to_its_own_shot(tmp_path):
    from commentator.models import Line
    e = _engine(tmp_path)
    e._shot_id = 99   # the next shot's handler has moved on
    e._write_transcript([Line(e.speakers[0], "Found the fairway.")], "shot", shot_id=7)
    assert [r[0] for r in e.store.db.execute("SELECT shot_id FROM lines")] == [7]


def test_log_scores_beat_the_scorecard_read_which_fills_the_gaps(caplog):
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Pebble Beach", scheduled_format=None)
    r.holes, r.start_hole, r.start_hole_assumed = 3, 1, False
    r.par = {1: 4, 2: 4, 3: 4}
    r.set_log_scores("MikeD", {1: 6, 9: 6})              # hole 9 is outside the round: ignored
    assert not r.complete()
    r.apply_scorecard(Scorecard(holes=[1, 2, 3], scores={"MikeD": {1: 5, 2: 4}}))
    assert "the scorecard read 5 on hole 1" in caplog.text
    side = r.sides[0]
    assert [r.card_score(side, s) for s in (1, 2, 3)] == [6, 4, None]
    r.set_log_scores("MikeD", {1: 6, 3: 4})
    assert r.complete()
    st = r.side_stats(side, [])
    assert st.gross == 14 and st.source == "log"


def test_a_hole_with_no_card_score_counts_the_conceded_tap_in():
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Pebble Beach", scheduled_format=None)
    r.holes, r.par = 1, {1: 4}
    a = rec("Mike", 1, 4, 1, "tee", None, club="DR", round_id=r.id)
    b = rec("Mike", 1, 4, 2, None, None, round_id=r.id)
    c = rec("Mike", 1, 4, 3, None, None, club="PT", round_id=r.id)
    c.outcome = "conceded"                              # the lies weren't read (a lefty's flipped HUD)
    assert r.side_stats(r.sides[0], [a, b, c]).scores == {1: 4}
    c.outcome = "holed"
    assert r.side_stats(r.sides[0], [a, b, c]).scores == {1: 3}
    c.outcome = None                                    # no outcome and no green lie: unknown
    assert r.side_stats(r.sides[0], [a, b, c]).scores == {}


async def test_log_scores_end_a_complete_round_without_waiting_for_end_round(tmp_path):
    from commentator.models import RoundStartEvent

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e.current_par = 4
    e.current_course = "Pebble Beach"
    tee = Hud(player_text="Sarah E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("MikeD", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    r = e.round
    r.slot_guess = False                                  # the tee's order is GSPro's (screen reads placed them)
    r.set_holes(2)
    g = e.gspro
    g.first_hole = 0
    g.hole_scores = {(0, 0): 5, (1, 0): 4, (0, 1): 3}
    while not e._events.empty():
        e._events.get_nowait()
    e._check_log_round()
    assert r.log_scores == {"Sarah": {1: 5, 2: 3}, "MikeD": {1: 4}}
    g.hole_scores.pop((0, 1))                             # a mulligan of the holed putt reopens it
    e._check_log_round()
    assert r.log_scores["Sarah"] == {1: 5}
    g.hole_scores[(0, 1)], g.hole_scores[(1, 1)] = 4, 6
    g.round_completes += 1                                # "Round Is Complete": no End Round yet
    e._check_log_round()
    assert r.log_complete and r.complete()
    assert [q.reason for q in _queued(e) if hasattr(q, "reason")] == ["final scorecard"]   # after the hole's score
    # The finished round's last green, read as a setup before the sign-off, isn't a shot to call.
    assert e._after_round(Hud(shot_number=3)) and not e._after_round(Hud(shot_number=1))
    # Ended, and long past the quiet window: still quiet until GSPro logs a new shot.
    r.ended, e._round_ended_at, e._shots_at_round_end = True, -1e9, g.fires
    assert e._after_round(Hud(shot_number=4, to_pin="4349 feet 9 inches"))
    g.fires += 1
    assert not e._after_round(Hud(shot_number=4))
    # Quit in GSPro (End Round): even an opening tee still on screen is the quit round's, not a shot to call.
    g.mode = "menu"
    assert e._after_round(Hud(shot_number=1))
    g.mode = "course"                                     # a course picked again: its opening tee is live
    assert not e._after_round(Hud(shot_number=1))


async def test_an_ended_rounds_log_scores_survive_the_end_round_reset(tmp_path):
    from commentator.models import RoundStartEvent
    from commentator.sources.gspro_log import LogEvent

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e.current_par = 4
    e.current_course = "Pebble Beach"
    tee = Hud(player_text="Sarah E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards",
              others=[OtherPlayer("MikeD", "400 yards", "E")])
    await e.handle_round_start(RoundStartEvent(hud=tee))
    e.round.slot_guess = False                            # the tee's order is GSPro's (screen reads placed them)
    g = e.gspro
    g.first_hole = 0
    e._check_log_round()
    g.hole_scores = {(0, 0): 5}
    g.apply(LogEvent("end_round"))                        # applied before the booth looked
    assert g.hole_scores == {}
    e._check_log_round()
    e._check_log_round()                                  # polled again while the round end is handled
    assert e.round.log_scores == {"Sarah": {1: 5}}


def test_a_scramble_takes_the_logged_team_score_and_a_reopened_hole_forgets_its_card_read():
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Pebble Beach", scheduled_format="scramble")
    r.holes, r.start_hole, r.start_hole_assumed = 2, 1, False
    side = r.side_for("Mike")
    assert r.format == "scramble" and set(side.gspro) == {"MikeD", "Sarah"}
    r.apply_scorecard(Scorecard(holes=[1, 2], scores={"MikeD": {1: 6, 2: 4}, "Sarah": {1: 5, 2: 4}}))
    r.set_log_scores("MikeD", {1: 6, 2: 4})               # only the finisher's index is logged
    assert r.card_score(side, 1) == 6                     # not the partner's lower card read
    assert r.player_stats("Sarah", []).scores == {1: 6, 2: 4}   # each partner scores the team's
    r.set_log_scores("MikeD", {1: 6})                     # hole 2's holed putt taken back
    assert r.card_score(side, 2) is None and not r.complete()   # the partner's card row went with it


def _last_hole_pair(tmp_path):
    e = _engine(tmp_path)
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="best ball")
    r.holes, r.start_hole, r.start_hole_assumed, r.seq = 2, 1, False, 2
    r.par = {1: 4, 2: 3}
    e.round = r
    return e, r


async def test_the_closer_keeps_lines_longer_than_a_live_call_gets(tmp_path):
    import json

    e, r = _last_hole_pair(tmp_path)
    r.set_log_scores("MikeD", {1: 5, 2: 3})
    r.set_log_scores("Sarah", {1: 4, 2: 4})
    rich = ("That was a proper evening of golf in the shed with friends trading shots and stories "
            "and nobody wanting it to end before the last putt dropped")
    assert 18 < len(rich.split()) <= e.cfg.commentary.closer_max_words
    prompts = []

    async def complete(kind, llm, user, images, system=None, schema=None):
        prompts.append(user)
        return json.dumps({"lines": [{"speaker": e.speakers[0], "text": rich}]})

    e._complete = complete
    aired = []
    e._air_lines = lambda kind, lines, shot_id=None: aired.extend(lines)
    await e._sign_off(r, {s.key: r.side_stats(s, []) for s in r.sides})
    assert [line.text for line in aired] == [rich] and len(prompts) == 1      # one call, at the end
    assert f"up to {e.cfg.commentary.closer_max_words} words" in prompts[0]


async def test_a_second_round_of_the_day_is_no_season_best_when_the_first_beat_it(tmp_path):
    # Matt shot +19 at one course, then +28 at another the same afternoon: the closer called the +28
    # his season best against par, measuring it only against rounds from before today.
    import json

    from commentator.round import SideStats

    e = _engine(tmp_path)

    def put(to_par):
        st = SideStats(holes_scored=9, gross=36 + to_par, par=36, scores={h: 4 for h in range(1, 10)})
        e.store.record_round(course="Pebble", fmt="stroke", side="Mike", team=None, holes=9, stats=st,
                             strokes=0, net_to_par=to_par, hole_number=lambda k: k,
                             hole_pars={h: 4 for h in range(1, 10)}, is_league=False)

    today = e.store.session_id
    e.store.session_id = e.store.db.execute(
        "INSERT INTO sessions (started_at, date) VALUES (0, '2026-01-01')").lastrowid
    put(6)                                  # last month
    e.store.session_id = today
    put(1)                                  # earlier today
    # A teammate on their own ball, recorded after Mike: Mike's row must still be left out.
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="York", scheduled_format=None, holes=9,
              is_league=False)
    r.apply_scorecard(Scorecard(holes=list(range(1, 10)), par={k: 4 for k in range(1, 10)},
                                index={k: k for k in range(1, 10)},
                                scores={"MIKED": {k: 4 for k in range(1, 9)} | {9: 8},
                                        "SARAH": {k: 5 for k in range(1, 10)}, "SCORECARD": {}}))
    e.round = r
    stats = e._record_round_stats(r, "test")
    prompts = []

    async def complete(kind, llm, user, images, system=None, schema=None):
        prompts.append(user)
        return json.dumps({"lines": []})

    e._complete = complete
    await e._sign_off(r, stats)
    assert "best practice round" not in prompts[0]
    assert "average in 2 earlier practice rounds: 4 over par" in prompts[0]   # (+6 and +1), not this +4 too


def test_a_scramble_pick_inside_the_gimme_circle_records_the_teams_conceded_putt(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.state import ShotRecord

    e = _engine(tmp_path)
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="scramble")
    e.round = r

    def putt(who):
        sid = e.store.record_shot(player=who, hole="Hole 2, par 4", shot=Shot(club="PT"),
                                  before=Hud(lie="green", shot_number=4), after=Hud(lie="green"), tags=[],
                                  carry_game_yards=None, total_yards=None, offline_yards=None, course="Wynn",
                                  to_pin_yards=4.0, gimme_yards=1.2, fmt="scramble", attributed=True,
                                  outcome="missed", is_league=False)
        return sid, ShotRecord(who, Shot(club="PT"), "Hole 2, par 4", Hud(), [], round_id=r.id,
                               hole_seq=2, shot_number=4, shot_id=sid, outcome="missed")

    (a, ra), (b, rb) = putt("MikeD"), putt("Sarah")
    e._fire_rows = {10: (a, ra, 0, 1), 11: (b, rb, 1, 1)}
    e.gspro.pick_gimmes.append((0, 1))           # GSPro picked MikeD's (first) putt, inside the circle
    e._apply_log_corrections()
    e._apply_log_corrections()                     # idempotent
    rows = e.store.db.execute("SELECT player, shot_number, outcome FROM shots ORDER BY id").fetchall()
    assert [tuple(x) for x in rows] == [("MikeD", 4, "conceded"), ("Sarah", 4, "missed"), ("MikeD", 5, "gimme")]
    e._record_result(a, "missed", "[late watch]", putt=True, rec=ra)   # a late watch can't undo it
    assert ra.outcome == "conceded"


def test_a_scramble_pick_of_a_shot_with_no_name_yet_is_conceded_once_its_named(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.state import ShotRecord

    e = _engine(tmp_path)
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format="scramble")
    e.round = r
    sid = e.store.record_shot(player=None, hole="Hole 2, par 4", shot=Shot(club="PT"),
                              before=Hud(lie="green", shot_number=4), after=Hud(lie="green"), tags=[],
                              carry_game_yards=None, total_yards=None, offline_yards=None, course="Wynn",
                              to_pin_yards=4.0, gimme_yards=1.2, fmt="scramble", attributed=False,
                              outcome="missed", is_league=False)
    rec = ShotRecord("unknown", Shot(club="PT"), "Hole 2, par 4", Hud(), [], round_id=r.id,
                     hole_seq=2, shot_number=4, shot_id=sid, outcome="missed")
    e._fire_rows = {10: (sid, rec, None, None)}
    e._unnamed.add(10)
    e.gspro._fire_info[10] = {"player": 0, "hole": 1}
    e.gspro.pick_gimmes.append((0, 1))           # GSPro picked it, inside the circle, before it had a name
    e._apply_log_corrections()
    assert e.store.db.execute("SELECT COUNT(*) FROM shots WHERE outcome = 'gimme'").fetchone()[0] == 0
    e._void_watch.add(sid)                         # it had been given to the wrong player first
    e._assign_row(10, 0, "MikeD", "GSPro's log (test)")
    e._apply_log_corrections()
    rows = e.store.db.execute("SELECT player, shot_number, outcome FROM shots ORDER BY id").fetchall()
    assert [tuple(x) for x in rows] == [("MikeD", 4, "conceded"), ("MikeD", 5, "gimme")]


def test_a_shot_gspros_round_file_named_is_graded_once_the_log_agrees(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.state import ShotRecord

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="Wynn", scheduled_format=None)
    r.slot_names = ["MikeD", "Sarah"]
    e.round = r
    rec = ShotRecord("Mike", Shot(club="PT"), "Hole 2, par 4", Hud(), [], round_id=r.id,
                     hole_seq=2, shot_number=4, shot_id=7)
    e._fire_rows = {10: (7, rec, None, None)}
    e._file_named[7] = (("Hole 1", 1, 1, 4), None)   # recorded blind, named since from GSPro's round file
    e.gspro._fire_info[10] = {"player": 1, "hole": 1}
    e._own_shot(10, 1)                         # its shooter's score line, after the file named it
    e._name_unnamed()                          # the log has the other player: not settled
    assert 10 in e._unnamed and 10 not in e._outcomes_due
    e.gspro._fire_info[10] = {"player": 0, "hole": 1}
    e._name_unnamed()
    assert 10 not in e._unnamed and 10 in e._outcomes_due and e._fire_rows[10][2:] == (0, 1)


def test_best_ball_team_gross_beside_each_partners_own_score(tmp_path):
    r = Round(league=LEAGUE, gspro_players=["MikeD", "SarahK"], course="X", scheduled_format="best_ball",
              holes=3, is_league=False)
    r.par = {1: 4, 2: 3, 3: 5}
    r.set_log_scores("MikeD", {1: 3, 2: 5})     # birdie, double
    r.set_log_scores("SarahK", {1: 5, 2: 3})    # bogey, par
    team, holes, own = r.team_gross("Aces")
    assert (team, holes) == (-1, 2)             # better ball: 3 then 3, against par 7
    assert {s.label: v for s, v in own} == {"Mike": 1, "Sarah": 1}

    eng = _engine(tmp_path)
    eng.round = r
    r.seq = 3
    r.set_log_scores("SarahK", {1: 5, 2: 3, 3: 4})   # Sarah's birdie already in on the hole in play
    facts = "\n".join(eng._team_score_facts("Mike"))
    assert "Team Aces best-ball score through 2 completed holes: -1" in facts
    assert "Mike on their own is +1; Sarah on their own is +1" in facts
    assert "never give the team number as one player's score" in facts
    assert "Sarah has already finished this hole in 4 (a birdie), so the team has 4 here unless Mike beats it." in facts


def test_team_gross_only_for_best_ball():
    r = Round(league=LEAGUE, gspro_players=["MikeD", "SarahK"], course="X", scheduled_format="scramble",
              holes=3, is_league=False)
    assert r.team_gross("Aces") is None
    solo = Round(league=LEAGUE, gspro_players=["MikeD"], course="X", scheduled_format="best_ball", holes=3)
    assert solo.team_gross("Aces") is None


def test_a_scrambles_score_is_the_teams_not_the_putters(tmp_path):
    # "Derek has this par putt; hole it and he stays at plus two": Dan and Derek's shared scramble score.
    eng = _engine(tmp_path)
    eng.round = Round(league=LEAGUE, gspro_players=["MikeD", "SarahK"], course="X", scheduled_format="scramble",
                      holes=3, is_league=False)
    facts = "\n".join(eng._team_score_facts("Mike"))
    assert "share one score" in facts and "never \"Mike stays at\"" in facts


def test_short_missed_putt_is_called_a_miss_not_good_touch():
    from commentator.engine import _short_miss_fact
    from commentator.hud import Hud

    fact = _short_miss_fact(Hud(to_pin="4 feet 1 inches", shot_number=4), par=4)
    assert "about 4 feet, and it MISSED: it was for par, so the hole goes down as a bogey" in fact
    assert "a miss that cost a stroke, not a good lag" in fact
    assert _short_miss_fact(Hud(to_pin="31 feet 11 inches", shot_number=3), par=4) is None   # a lag


def test_setup_corrects_a_ball_called_on_the_green_that_rolled_off(tmp_path):
    from commentator.hud import Hud

    eng = _engine(tmp_path)
    eng.state.current_hole = "hole 1"
    called = rec("Josh", 1, 4, 2, "rough", "green")
    called.shot_id = 796
    eng.state.record_shot(called)
    setup = Hud(lie="rough", shot_number=3)
    facts = eng._finish_correction_facts(setup, "Josh")
    assert facts and "finished in the rough" in facts[0] and "If the booth said green" in facts[0]
    assert setup._lie_correction
    assert eng._finish_correction_facts(Hud(lie="rough", shot_number=3), "Josh") == []   # once only
    # Same family (OCR's rough vs deep rough), a penalty between, or a new hole: nothing to correct.
    other = rec("Dan", 1, 4, 2, "fairway", "rough")
    other.shot_id = 797
    eng.state.record_shot(other)
    assert eng._finish_correction_facts(Hud(lie="deep rough", shot_number=3), "Dan") == []
    assert eng._finish_correction_facts(Hud(lie="green", shot_number=4), "Dan") == []
    eng.state.current_hole = "hole 2"
    assert eng._finish_correction_facts(Hud(lie="green", shot_number=3), "Dan") == []
    # A scramble: the next shot can be from the partner's picked ball, so a different lie proves nothing.
    eng.state.current_hole = "hole 1"
    eng.round = Round(league=LEAGUE, gspro_players=["MikeD"], course="X", scheduled_format=None, holes=9,
                      is_league=False)
    eng.round.format = "scramble"
    picked = rec("Dan", 1, 4, 2, "fairway", "rough")
    picked.shot_id = 798
    eng.state.record_shot(picked)
    assert eng._finish_correction_facts(Hud(lie="fairway", shot_number=3), "Dan") == []


def test_round_sheet_waits_three_holes_then_gives_the_booth_the_numbers(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Line

    eng = _engine(tmp_path)
    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="X", scheduled_format=None, holes=9, is_league=False)
    r.par = {q: 4 for q in range(1, 10)}
    eng.round, eng.current_par = r, 4

    def hole(seq, approach_from, putts):   # an approach to the green, then putts (feet, outcome)
        a = rec("Mike", seq, 4, 2, "fairway", "green", round_id=r.id)
        a.to_pin_before = f"{approach_from} yards"
        eng.state.record_shot(a)
        for i, (feet, outcome) in enumerate(putts):
            p = rec("Mike", seq, 4, 3 + i, "green", "green", "PT", round_id=r.id)
            p.to_pin_before, p.outcome = f"{feet} feet", outcome
            eng.state.record_shot(p)

    hole(1, 150, [(4, "conceded")])
    hole(2, 140, [(9, "conceded")])
    putt = Hud(lie="green", to_pin="12 feet", shot_number=3)
    r.set_log_scores("MikeD", {1: 4, 2: 4})
    assert eng._round_form_facts("Mike", True, putt) == []          # two holes: too early
    hole(3, 130, [(18, "missed"), (2, "holed")])
    r.set_log_scores("MikeD", {1: 4, 2: 4, 3: 4})
    r.seq = 4
    (sheet,) = eng._round_form_facts("Mike", True, putt)
    assert sheet.startswith("Round so far for Mike")
    assert "Score: even par through 3 holes (3 pars)" in sheet
    assert "0-5 ft 1 of 2; 5-10 ft 0 of 1; 15-25 ft 0 of 1" in sheet
    assert "Birdie putts from inside 15 feet: 0 of 2 converted" in sheet
    assert ("from 150-250 yd 1 of 1 on the green, average 4 ft from the hole; "
            "from 100-150 yd 2 of 2 on the green, average 14 ft from the hole") in sheet
    assert "Greens in regulation: 3 of 3" in sheet
    assert "Already used" not in sheet
    # the same sheet whatever the shot: the booth picks what fits
    assert eng._round_form_facts("Mike", False, Hud(lie="tee", to_pin="400 yards", shot_number=1)) == [sheet]

    eng._write_transcript([Line("color", "Nothing today from inside ten feet for Mike, nought for three.")], "live")
    assert eng._round_form_facts("Mike", True, putt) == []          # just used: rests this hole and the next
    r.seq = 6
    (sheet,) = eng._round_form_facts("Mike", True, putt)
    assert "Already used this round: putting" in sheet
    assert eng.store.recent_form_mentions("Mike") == []             # today's don't count as a recent round
    eng._write_transcript([Line("color", "Sarah's driving has been excellent today.")], "live")
    assert [r[0] for r in eng.store.db.execute("SELECT player FROM form_mentions")] == ["Mike"]   # not credited to Mike
    eng._form_pending = (r.id, r.side_for("Mike").key, ["Mike"], r.seq)
    eng._write_transcript([Line("pbp", "Mike is up next."), Line("color", "Sarah's putting has been excellent today.")], "live")
    eng._write_transcript([Line("pbp", "Mike and Sarah: three of four fairways today, the pair of them.")], "live")
    assert eng.store.db.execute("SELECT COUNT(*) FROM form_mentions").fetchone()[0] == 1          # neither is Mike's
    eng._round_form_facts("Nobody", True, putt)                     # another player's setup clears the pending sheet
    eng._write_transcript([Line("color", "Mike's fairways so far: all of them.")], "live")
    assert eng.store.db.execute("SELECT COUNT(*) FROM form_mentions").fetchone()[0] == 1
    r.format = "scramble"
    (sheet,) = eng._round_form_facts("Mike", True, putt)
    assert "Approaches:" not in sheet                               # a partner's shot isn't this ball's finish
    del r.par[2]
    (sheet,) = eng._round_form_facts("Mike", True, putt)
    assert "Score:" not in sheet                                    # a missing par would read as a birdie-free +4


def test_form_topics_needs_a_stat_and_a_subject():
    from commentator.engine import form_topics

    assert form_topics("Finds the fairway, lovely.") == []
    assert form_topics("He's hit five of six fairways so far.") == ["fairways"]
    assert form_topics("Two three-putts today, he'll want this one close.") == ["three-putts", "putting"]
    assert form_topics("His approaches are averaging twelve feet from the hole.") == ["approach leaves"]


def test_length_norm_judges_a_shot_against_the_players_own_game(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.prompts import system_prompt

    eng = _engine(tmp_path)
    tee = Hud(lie="tee", to_pin="400 yards", shot_number=1)
    assert eng._length_norm_facts("Kathy", "DR", True, 400, 117) == []      # no sample yet: nothing to judge by
    for total in (100, 110, 105, 115, 95):
        eng.store.record_shot(player="Kathy", hole="Hole 1, par 4, 400 yards", shot=Shot(club="DR"), before=tee,
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=total, offline_yards=None,
                              to_pin_yards=400)
    for total in (60, 62, 58, 61, 59):   # full 7-irons, the green out of reach
        eng.store.record_shot(player="Kathy", hole="Hole 2", shot=Shot(club="7I"), before=Hud(lie="fairway"),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=total, offline_yards=None,
                              to_pin_yards=150)
    eng.store.record_shot(player="Kathy", hole="Hole 2", shot=Shot(club="7I"), before=Hud(lie="fairway"),
                          after=Hud(), tags=[], carry_game_yards=None, total_yards=50, offline_yards=None,
                          to_pin_yards=55)   # a partial: the pin was in reach, not her full 7-iron
    for _ in range(2):   # mishits from well out still count: a full swing is judged by the pin, not the result
        eng.store.record_shot(player="Kathy", hole="Hole 2", shot=Shot(club="7I"), before=Hud(lie="fairway"),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=20, offline_yards=None,
                              to_pin_yards=150)
    for _ in range(3):   # out of the rough: the lie took the distance, so it's no measure of a full 7-iron
        eng.store.record_shot(player="Kathy", hole="Hole 2", shot=Shot(club="7I"), before=Hud(lie="rough"),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=25, offline_yards=None,
                              to_pin_yards=150)
    assert eng._is_drive(tee) and not eng._is_drive(Hud(lie="tee", to_pin="140 yards", shot_number=1))
    assert eng._length_norm_facts("Kathy", "DR", True, 400, 112) == [
        "Kathy's drives usually go about 105 yards in total. This one was about that, a normal length for them: nothing to remark on."]
    assert eng._length_norm_facts("Kathy", "DR", True, 400, 80) == [
        "Kathy's drives usually go about 105 yards in total. This one went 25 yards shorter than that."]
    assert eng._length_norm_facts("Kathy", "7I", False, 150, lie="fairway") == [
        "Kathy's full 7-iron shots usually go about 59 yards in total."]
    assert eng._length_norm_facts("Kathy", "7I", False, 150, lie="rough") == []
    assert eng._length_norm_facts("Kathy", "7I", False, 30, 20, lie="fairway") == []   # a bump-and-run isn't a short 7-iron
    assert eng._length_norm_facts("Kathy", None, False, 150, lie="fairway") == []
    assert "Judge a player's distance against their own game" in system_prompt(eng.cfg, LEAGUE)


def test_in_round_prompts_know_the_day_and_time():
    from datetime import datetime

    from commentator.prompts import clock_fact, shot_prompt

    assert clock_fact(datetime(2026, 10, 20, 17, 31)) == (
        "Local time: Tuesday evening, 5:31 pm. Background only: a day or time-of-day remark now and then at most.")
    assert clock_fact(datetime(2026, 10, 24, 9, 5)).startswith("Local time: Saturday morning, 9:05 am.")
    _, facts_text = shot_prompt(player="Mike", team=None, facts=["Club: driver."], hole="Hole 1", recent_lines=[],
                                routine=True, has_images=False)
    assert "Local time:" in facts_text


def test_news_and_trivia_prompts_place_the_story_in_time_and_stick_to_the_article():
    from commentator.prompts import news_prompt, trivia_prompt

    user, facts = news_prompt(topic='"X" (via espn.com, published yesterday)')
    assert "Local time:" in facts and "not something happening now" in user
    user, _ = trivia_prompt(course="Riviera", title="Riviera Country Club", article="text")
    assert "a nickname isn't a namesake" in user


def test_streak_facts_name_runs_the_score_line_hides(tmp_path):
    e = _engine_with(tmp_path, LEAGUE)
    e._start_round(Round(league=LEAGUE, gspro_players=["Mike"], course="X", scheduled_format=None, holes=9,
                         is_league=False))
    r = e.round

    def card(*scores):
        r.par = {q: 4 for q in range(1, 10)}
        r.card_scores = {"Mike": dict(enumerate(scores, 1))}
        r.seq = len(scores) + 1

    card(5, 4, 3, 3)
    assert e._streak_facts("Mike") == ["Mike has made birdie or better on each of the last 2 holes: 2 in a row."]
    card(4, 5, 6, 5)
    assert e._streak_facts("Mike") == ["Mike has dropped a shot on each of the last 3 holes: 3 in a row."]
    card(5, 4, 4, 3, 4, 4)
    assert e._streak_facts("Mike") == ["Mike hasn't dropped a shot in the last 5 holes."]
    card(4, 4, 3, 4, 4, 4)       # clean from the start: the score line already says so
    assert e._streak_facts("Mike") == []
    card(4, 3, 4)
    assert e._streak_facts("Mike") == []


def _earlier_round(store, side, course, day, scores, pars=None, **cols):
    pars = pars or {h: 4 for h in scores}
    import datetime
    ended = datetime.datetime.fromisoformat(day).timestamp()
    row = {"session_id": store.session_id, "ended_at": ended, "date": day, "course": course, "side": side, "holes": 9,
           "holes_played": len(scores), "complete": 1, "gross": sum(scores.values()), "par": sum(pars.values()),
           "scores": json.dumps({str(h): s for h, s in scores.items()}),
           "hole_pars": json.dumps({str(h): p for h, p in pars.items()}), "is_league": 0, **cols}
    store.db.execute(f"INSERT INTO rounds ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    store.db.commit()


def test_hole_history_is_rationed_and_goes_to_one_side_a_hole(tmp_path):
    from commentator.hud import Hud

    e = _engine_with(tmp_path, LEAGUE)
    for day in ("2026-10-01", "2026-10-08"):   # bogey or worse on every hole, both times
        _earlier_round(e.store, "Mike", "Pebble", day, {h: 5 for h in range(1, 10)})
    e._start_round(Round(league=LEAGUE, gspro_players=["Mike", "Sarah"], course="Pebble", scheduled_format=None,
                         holes=9, start_hole=1, is_league=False))
    r = e.round
    told = {}
    for seq in range(1, 10):
        r.seq = seq
        told[seq] = e._hole_recall_facts("Mike")
        assert e._hole_recall_facts("Mike") == told[seq]   # a rebuilt setup keeps its own
        assert e._hole_recall_facts("Sarah") == []          # one side a hole (and Sarah has no history)
    # A nine gets one, though every hole qualifies.
    assert [q for q, f in told.items() if f] == [1]
    assert told[1] == ["Mike has made bogey or worse on this hole both times they've played it before."]
    # An eighteen gets three, spaced.
    e._start_round(Round(league=LEAGUE, gspro_players=["Mike"], course="Pebble", scheduled_format=None,
                         holes=18, start_hole=1, is_league=False))
    got = []
    for seq in range(1, 10):
        e.round.seq = seq
        got += [seq] if e._hole_recall_facts("Mike") else []
    assert got == [1, 4, 7]
    # The last round's standout putting comes once a round, on a putt from the second hole on.
    _earlier_round(e.store, "Mike", "Pebble", "2026-10-15", {h: 4 for h in range(1, 10)}, putts=24, putt_holes=9)
    for day in ("2026-09-01", "2026-09-02", "2026-09-03"):
        _earlier_round(e.store, "Mike", "Augusta", day, {h: 4 for h in range(1, 10)}, putts=16, putt_holes=9)
    e._start_round(Round(league=LEAGUE, gspro_players=["Mike"], course="Pebble", scheduled_format=None,
                         holes=18, start_hole=1, is_league=False))
    e.rng.random = lambda: 0.0
    putt, tee = Hud(shot_number=3, lie="green"), Hud(shot_number=1)
    e.round.seq = 1
    assert e._recall_moment_facts("Mike", True, putt) == []
    e.round.seq = 2
    assert e._recall_moment_facts("Mike", False, tee) == []
    # A missed roll stands for that shot even when its setup is rebuilt.
    e.rng.random = lambda: 0.9
    assert e._recall_moment_facts("Mike", True, Hud(shot_number=2, lie="green")) == []
    e.rng.random = lambda: 0.0
    assert e._recall_moment_facts("Mike", True, Hud(shot_number=2, lie="green")) == []
    told = ["Mike took 24 putts over 9 holes last round, 2.7 a hole against 1.8 usually."]
    assert e._recall_moment_facts("Mike", True, putt) == told
    assert e._recall_moment_facts("Mike", True, putt) == told   # rebuilt setup, same shot
    assert e._recall_moment_facts("Mike", True, Hud(shot_number=4, lie="green")) == []
    e.round.seq = 3
    assert e._recall_moment_facts("Mike", True, putt) == []
    # The opener has the last round, and, the round as a whole being unremarkable, the course record.
    last, here = e._recall_opener_facts(e.round)
    assert last.startswith("Mike's last round: on October 15") and last.endswith(", 36 (even par) for 9 holes at Pebble.")
    assert here.startswith("Mike has played Pebble 3 times before, most recently on October 15")
    assert here.endswith("; best: 36 (even par) for 9 holes.")


async def test_with_commentary_off_the_setup_screens_players_reach_the_round(tmp_path):
    from commentator.league import League
    from commentator.models import RoundStartEvent

    # No early opener (preround off), but the setup screen is still read: a guest not up first on the
    # tee is in the round, in the setup's slot order, so their shots and log scores are theirs.
    frame = _players_tab("Pebble Beach", {1: "Kroll", 2: "Barrows"})
    e = _engine_with(tmp_path, League({}))
    e.cfg.commentary.preround = False
    await _run_setup_watch(e, [frame, frame, {"load_course": "Pebble Beach"}],
                           until=lambda p: e._played_setup is not None)
    assert e._pending_opening is None and e._played_setup is not None
    e.current_par, e.current_course = 3, "Pebble Beach"
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="Kroll E Shot 1 150 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="150 yards")))
    assert list(e.round.roster) == ["Kroll", "Barrows"]
    assert [n for n in e.round.slot_names if n] == ["Kroll", "Barrows"]


async def test_a_guest_first_seen_on_the_first_tee_joins_the_round(tmp_path):
    from commentator.league import League
    from commentator.round import Round

    e = _engine_with(tmp_path, League({}))
    e.round = Round(league=e.league, gspro_players=["Kroll"], course="Pebble Beach", scheduled_format=None,
                    holes=18, start_hole=1, is_league=False)
    e.round.slot_names = ["Kroll"]
    e._note_player(Hud(player_text="Barrows E Shot 1 150 YDS", shot_number=1, score_to_par="E"))
    assert list(e.round.roster) == ["Kroll", "Barrows"] and e.round.slot_names == ["Kroll", "Barrows"]
    assert e._player("Barrows E Shot 1 150 YDS", None) == "Barrows"
    # An OCR slip of a player already in, a later shot, or a later hole: nobody new.
    e._note_player(Hud(player_text="Kro1l E Shot 1 150 YDS", shot_number=1, score_to_par="E"))
    e._note_player(Hud(player_text="Smith 1st (E) Shot 2 40 YDS", shot_number=2, score_to_par="E"))
    e.round.seq = 2
    e._note_player(Hud(player_text="Jones E Shot 1 150 YDS", shot_number=1, score_to_par="E"))
    assert list(e.round.roster) == ["Kroll", "Barrows"]


async def test_a_guest_admitted_late_takes_the_slot_before_players_not_up_yet(tmp_path):
    from commentator.league import League
    from commentator.round import Round

    # The tee showed Kroll and Smith; Barrows (slot 2) was missed. He sets up after Kroll, before Smith,
    # so he's GSPro's player 2 and Smith's log scores stay Smith's.
    e = _engine_with(tmp_path, League({}))
    e.round = Round(league=e.league, gspro_players=["Kroll", "Smith"], course="Pebble Beach",
                    scheduled_format=None, holes=18, start_hole=1, is_league=False)
    e.round.slot_names = ["Kroll", "Smith"]
    for who in ("Kroll", "Barrows", "Smith"):
        e._note_player(Hud(player_text=f"{who} E Shot 1 150 YDS", shot_number=1, score_to_par="E"))
    assert e.round.slot_names == ["Kroll", "Barrows", "Smith"]


async def test_a_guest_isnt_added_to_a_league_round(tmp_path):
    e = _engine(tmp_path)
    e.current_par, e.current_course = 4, "Pebble Beach"
    from commentator.models import RoundStartEvent
    await e.handle_round_start(RoundStartEvent(hud=Hud(player_text="MikeD E Shot 1 400.3 YDS", shot_number=1,
                                                       score_to_par="E", to_pin="400.3 yards",
                                                       others=[OtherPlayer("Sarah", "400.3 yards", "E")])))
    assert e.round.is_league
    before = list(e.round.roster)
    e._note_player(Hud(player_text="Barrows E Shot 1 400 YDS", shot_number=1, score_to_par="E"))
    assert list(e.round.roster) == before


def _guest_round(tmp_path, names):
    from commentator.league import League
    from commentator.round import Round

    e = _engine_with(tmp_path, League({}))
    e.round = Round(league=e.league, gspro_players=names, course="Pebble Beach", scheduled_format=None,
                    holes=18, start_hole=1, is_league=False)
    e.round.slot_names = list(names)
    e.round.shot_floor = e.store.last_shot_id()
    return e


def _tee(name, shot=1, score="E"):
    return Hud(player_text=f"{name} {score} Shot {shot} 150 YDS", shot_number=shot, score_to_par=score)


def _logged_guests(tmp_path, names):
    e = _guest_round(tmp_path, names)
    e.cfg.source.gspro_log_truth = True
    e.gspro.mode = "course"
    e.gspro.first_hole = 0
    e.gspro.players_seen.update(range(len(names)))
    return e


def _played(e, seq, who, unread=()):
    """Hole `seq` of the round finished by `who` (slot -> strokes) on GSPro's log, with a tee shot each
    on the booth's record (the player box read, but for slots `unread`), and the round on to the next hole."""
    for slot, (name, strokes) in who.items():
        e.gspro.hole_scores[(slot, seq - 1)] = strokes
        e._shot_seq += 1
        e.state.shots.append(ShotRecord(name, Shot(club="Dr"), f"hole {seq} par 4",
                                        Hud() if slot in unread else _tee(name), [],
                                        round_id=e.round.id, hole_seq=seq, impact_seq=e._shot_seq))
    e.round.seq = seq + 1
    e._check_log_round()


def test_a_player_who_leaves_partway_keeps_their_holes_and_a_late_joiner_gets_only_theirs(tmp_path):
    # Round 1692: Josh was added on hole 2 and removed after 5, then Dan took that slot on 9. GSPro logs
    # neither: a removed player's slot closes up, and one added partway is the next slot.
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _played(e, 4, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    assert r.left == {}                                     # one quiet hole could be a missed score
    _played(e, 5, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    assert r.left == {"Lee": 3} and r.slot_names == ["Kroll", "Barrows"]
    assert r.log_scores["Lee"] == {1: 6, 2: 6, 3: 6} and "Lee" in r.roster
    _played(e, 6, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    _played(e, 7, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Dan", 3)})   # Dan's first tee went unread
    e.gspro.active_player = 3                               # past a slot nobody's been read in yet
    e._note_player(_tee("Sam", score="-1"))
    assert "Sam" not in r.roster
    e.gspro.active_player = 2                               # a slot the round doesn't have is up
    e._note_player(_tee("Dan", score="-1"))
    assert r.slot_names == ["Kroll", "Barrows", "Dan"] and r.joined == {"Dan": 7}
    assert r.log_scores["Dan"] == {7: 3}                    # slot 2's holes 1-3 were Lee's
    assert r.log_scores["Lee"] == {1: 6, 2: 6, 3: 6}
    for seq in range(8, 19):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Dan", 3)})
    assert r.left == {"Lee": 3}
    assert r.complete()                                     # nobody waits on Lee's 4-18 or Dan's 1-6


def test_a_round_quit_after_someone_left_keeps_the_hole_the_rest_finished(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    for seq in (4, 5, 6):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    r.seq = 6                                               # hole 6 holed out, quit before the next tee
    assert r.left == {"Lee": 3}
    e.state.shots.append(ShotRecord("Lee", Shot(club="PT"), "hole 4 par 4", Hud(), [], round_id=r.id,
                                    hole_seq=4, lie_before="green", shot_number=3))   # putted on 4, then removed
    e._record_round_stats(r, "quit", complete=False)
    assert r.stats_through == 6
    lee = next(s for s in r.sides if "Lee" in s.gspro)
    assert r.side_stats(lee, e.state.shots).holes_scored == 3 == r.player_stats("Lee", e.state.shots).holes_scored


def test_a_player_found_late_keeps_the_holes_they_played_before_it(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll"])
    r = e.round
    e.gspro.hole_scores.update({(0, 0): 4, (1, 0): 5, (0, 1): 4, (1, 1): 6})
    r.seq = 3
    e.gspro.active_player = 1                               # slot 1 finished hole 2: there all along
    e._note_player(_tee("Barrows", score="+2"))
    assert r.slot_names == ["Kroll", "Barrows"] and r.joined == {}
    assert r.log_scores["Barrows"] == {1: 5, 2: 6}


def test_a_player_who_leaves_from_the_middle_is_named_by_the_shots_and_the_rest_move_up(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    e.state.shots.append(ShotRecord("Barrows", Shot(club="Dr"), "hole 4 par 4", _tee("Barrows"), [],
                                    round_id=r.id, hole_seq=4))   # teed off on 4, then removed
    for seq in (4, 5):                                      # Barrows gone: Lee's in slot 1 now
        _played(e, seq, {0: ("Kroll", 4), 1: ("Lee", 7)})
    assert r.left == {"Barrows": 3} and r.slot_names == ["Kroll", "Lee"]
    assert r.log_scores["Barrows"] == {1: 5, 2: 5, 3: 5}
    assert r.log_scores["Lee"] == {1: 6, 2: 6, 3: 6, 4: 7, 5: 7}
    e.gspro.active_player = 2
    e._note_player(_tee("Barrows"))                         # and back on 6
    assert r.slot_names == ["Kroll", "Lee", "Barrows"] and r.left == {} and r.skipped == {"Barrows": {4, 5}}
    e._check_log_round()                                    # the holes they missed aren't a leaving again
    assert r.left == {}
    _played(e, 6, {0: ("Kroll", 4), 1: ("Lee", 7), 2: ("Barrows", 2)})
    assert r.log_scores["Barrows"] == {1: 5, 2: 5, 3: 5, 6: 2}


def test_who_left_is_only_taken_from_the_names_the_screen_read(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    for seq in (4, 5):                                      # Lee's box unread: the old slots named Barrows
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 7)}, unread={1})
    assert r.left == {}


def test_a_player_who_leaves_for_the_last_two_holes_is_seen_when_the_round_completes(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    r.set_holes(5)
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _played(e, 4, {0: ("Kroll", 4), 1: ("Lee", 7)})
    _played(e, 5, {0: ("Kroll", 4), 1: ("Lee", 7)})
    r.seq = 5                                               # the last hole: GSPro doesn't move on from it
    e.gspro.round_completes += 1
    e._check_log_round()
    assert r.left == {"Barrows": 3} and r.log_scores["Lee"] == {1: 6, 2: 6, 3: 6, 4: 7, 5: 7}


def test_two_players_who_leave_together_both_leave_and_ones_on_different_holes_wait(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee", "Moss"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6), 3: ("Moss", 7)})
    for seq in (4, 5):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Lee", 6)})
    assert r.left == {"Barrows": 3, "Moss": 3} and r.slot_names == ["Kroll", "Lee"]
    assert r.log_scores["Lee"] == {1: 6, 2: 6, 3: 6, 4: 6, 5: 6}

    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee", "Moss"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6), 3: ("Moss", 7)})
    for seq in (4, 5):                                      # Moss gone after 3, then Lee after 5
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    for seq in (6, 7):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    assert r.left == {"Moss": 3, "Lee": 5} and r.slot_names == ["Kroll", "Barrows"]

    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee", "Moss"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6), 3: ("Moss", 7)})
    _played(e, 4, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})   # Moss gone after 3, Lee after 4
    for seq in (5, 6, 7):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    assert r.left == {}                                     # which left when isn't told: wait


def test_shots_the_log_named_by_the_old_slots_go_to_whoever_moved_up(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    early = ShotRecord("Barrows", Shot(club="PT"), "hole 3 par 4", Hud(), [], round_id=r.id, hole_seq=3)
    named = ShotRecord("Barrows", Shot(club="7i"), "hole 4 par 4", Hud(), [], round_id=r.id, hole_seq=4)
    read = ShotRecord("Kroll", Shot(club="9i"), "hole 4 par 4", _tee("Kroll"), [], round_id=r.id, hole_seq=4)
    gone = ShotRecord("Lee", Shot(club="PT"), "hole 4 par 4", Hud(), [], round_id=r.id, hole_seq=4)   # slot 2 closes
    for fire, (rec, slot, why) in enumerate([(early, 1, "GSPro's log (x)"), (named, 1, "GSPro's log (x)"),
                                             (read, 0, "screen"), (gone, 2, "GSPro's log (x)")], start=900):
        e._fire_rows[fire] = (None, rec, slot, slot)
        e._row_source[fire] = why
    for seq in (4, 5):                                      # Barrows gone after 3: Lee's in slot 1
        _played(e, seq, {0: ("Kroll", 4), 1: ("Lee", 7)})
    assert r.left == {"Barrows": 3}
    assert (early.player, named.player, read.player) == ("Barrows", "Lee", "Kroll")
    _played(e, 6, {0: ("Kroll", 4), 1: ("Lee", 7)})
    e.gspro.active_player = 2
    e._note_player(_tee("Dan"))                             # a new player in the slot Lee's move left empty
    assert r.joined == {"Dan": 7} and gone.player == "Lee"


def _menu(e, hole):
    """GSPro's player menu opened on hole `hole` of the round (or just after it), seen by the booth."""
    e.gspro.player_menus += 1
    e.gspro.menu_hole = hole + e.round.start_hole - 2
    e.gspro.menu_fires = e.gspro.fires
    e._check_log_round()


def _pills(e, *names):
    """SETTINGS' PLAYERS tab read twice running in the round: its cards' names ("" for EMPTY SLOT)."""
    pills = [*names, *[None] * (8 - len(names))]
    for _ in range(2):
        e._note_round_pills(e.round, list(pills))


def _setup(e, up, *others, slot=None):
    """A setup read with `up` on the player box, `others` on the others rows, GSPro's log having just
    selected slot `slot`."""
    if slot is not None:
        e.gspro.active_player = slot
        e.gspro.turns += 1
    hud = _tee(up)
    hud.others = [OtherPlayer(name=o) for o in others]
    e._confirm_pill_leavers(hud, (e._shot_seq, e.gspro.active_player, 0.0, e.gspro.turns))


def test_players_renamed_empty_slot_on_the_players_screen_leave_at_the_next_tee(tmp_path):
    # Round 13 at Tot Hill Farm: Josh and Corey were renamed EMPTY SLOT on SETTINGS' PLAYERS tab on
    # hole 10's tee. The log went on with Cody and Paul in slots 0 and 1, credited to Josh and Corey.
    from commentator.engine.common import _empty_pill

    assert _empty_pill(["EMPTY", "SL0T"]) and _empty_pill(["Empty Slot"]) and not _empty_pill(["CODY"])
    names = ["Josh", "Corey", "Cody", "Paul"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 10):
        _played(e, seq, {i: (n, 4 + i) for i, n in enumerate(names)})
    e.gspro.active_player = 1                               # Corey's last turn on 9
    _pills(e, "", "", "CODY", "?")                          # as the recording read: PAUL's yellow pill unread
    _pills(e, "", "?", "CODY", "?")                         # (Corey's pill unread: not him back)
    _setup(e, "Paul", "Cody")                               # no select since: the log's slot is stale
    assert r.left == {}                                     # the screen can be left without saving
    _setup(e, "Paul", "Cody", slot=3)                       # GSPro's slots not closed up
    assert r.left == {}
    _setup(e, "Paul", "Cody", slot=1)
    assert r.left == {"Josh": 9, "Corey": 9} and r.slot_names == ["Cody", "Paul"]
    _played(e, 10, {0: ("Cody", 3), 1: ("Paul", 8)})
    assert r.log_scores["Cody"][10] == 3 and r.log_scores["Paul"][10] == 8
    assert max(r.log_scores["Josh"]) == 9 == max(r.log_scores["Corey"])


def test_an_empty_slot_not_saved_or_not_matching_the_slots_leaves_no_one(tmp_path):
    names = ["Josh", "Corey", "Cody", "Paul"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    _pills(e, "", "COREY", "CODY", "PAUL")
    _setup(e, "Cody", "Josh", "Corey", "Paul", slot=2)      # Exit without saving: Josh still there
    assert r.left == {} and e._pill_leavers is None
    _pills(e, "", "COREY", "CODY", "PAUL")
    _pills(e, "JOSH", "COREY", "CODY", "PAUL")              # renamed back before leaving the screen
    assert e._pill_leavers is None
    _pills(e, "", "CODY", "COREY", "PAUL")                  # not the slots as the booth has them
    assert e._pill_leavers is None
    e._note_round_pills(r, ["", "COREY", "CODY", "PAUL", None, None, None, None])   # read once only
    assert e._pill_leavers is None
    _pills(e, "", "?", "?", "?")                            # no name read to place the cards
    assert e._pill_leavers is None
    _pills(e, "", "", "CODY", "PAUL")
    _setup(e, "Cody", "Corey", "Paul", slot=1)              # Corey put back, Josh's removal saved
    assert r.left == {"Josh": 3} and r.slot_names == ["Corey", "Cody", "Paul"] and e._pill_leavers is None


def test_a_turn_after_some_of_those_shown_empty_settles_only_those_ahead_of_it(tmp_path):
    names = ["Josh", "Cody", "Corey", "Paul"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    _pills(e, "", "CODY", "COREY", "PAUL")
    _pills(e, "?", "CODY", "", "PAUL")                      # Josh unread now: still leaving, with Corey
    assert tuple(e._pill_leavers[1]) == ("Josh", "Corey")
    _setup(e, "Cody", "Paul", slot=0)                       # Cody's move says only Josh has gone
    assert r.left == {"Josh": 3} and tuple(e._pill_leavers[1]) == ("Corey",)
    _setup(e, "Paul", "Cody", slot=1)
    assert r.left == {"Josh": 3, "Corey": 3} and r.slot_names == ["Cody", "Paul"]


def _fired(e, fire, name, slot, hole):
    """A shot GSPro's log fired (its count `fire`) for slot `slot`, on the booth's record as `name`'s."""
    x = ShotRecord(name, Shot(club="Dr"), f"hole {hole} par 4", Hud(), [], round_id=e.round.id, hole_seq=hole)
    e._fire_rows[fire] = (None, x, slot, 0)
    e._row_source[fire] = "GSPro's log (x)"
    e.gspro.fires = fire
    return x


def test_shown_empty_again_after_play_shots_before_the_later_visit_keep_their_players(tmp_path):
    names = ["Josh", "Corey", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    e.gspro.fires = 900
    _pills(e, "", "COREY", "CODY")                          # not saved: Josh plays on
    e.gspro.turns += 1
    tee = _fired(e, 901, "Josh", 0, 4)
    e.gspro.turns += 1
    e.gspro.fires = 902
    _pills(e, "", "", "CODY")                               # Josh and Corey, saved this time
    assert e._pill_leavers == (r.id, {g: (e.gspro.turns, 902, {3}, 0) for g in ("Josh", "Corey")})
    _setup(e, "Cody", slot=0)
    assert r.left == {"Josh": 3, "Corey": 3} and tee.player == "Josh"


def test_shown_empty_on_visits_on_different_holes_is_left_to_the_log(tmp_path):
    names = ["Josh", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    e.gspro.fires = 900
    _pills(e, "", "CODY")                                   # not saved: Josh plays 4
    e.gspro.turns += 1
    _played(e, 4, {0: ("Josh", 5), 1: ("Cody", 4)})
    tee = _fired(e, 910, "Josh", 0, 5)                      # and tees off on 5, then is removed
    e.gspro.turns += 1
    _pills(e, "", "CODY")
    _setup(e, "Cody", slot=0)
    assert r.left == {} and e._pill_leavers[1]["Josh"][2] == {3, 4}
    _menu(e, 5)
    _played(e, 5, {0: ("Cody", 4)})
    assert r.left == {"Josh": 4} and tee.player == "Josh" and e._pill_leavers is None


def test_the_log_finding_them_gone_first_keeps_the_screens_cut_off(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    tee = ShotRecord("Barrows", Shot(club="Dr"), "hole 4 par 4", Hud(), [], round_id=r.id, hole_seq=4)
    e._fire_rows[900] = (None, tee, 1, 0)                   # Barrows teed off on 4 in slot 1, then was removed
    e._row_source[900] = "GSPro's log (x)"
    e.gspro.fires = 900
    _menu(e, 4)
    _pills(e, "KROLL", "", "LEE")
    _played(e, 4, {0: ("Kroll", 4), 1: ("Lee", 7)})         # the log sees it before any setup read
    assert r.left == {"Barrows": 3} and tee.player == "Barrows" and e._pill_leavers is None


def test_a_shot_struck_before_the_menu_keeps_its_player_whatever_the_screen_showed(tmp_path):
    for pills in (("", "?", "CODY"), ()):                   # one pill unread; the screen not read at all
        names = ["Josh", "Corey", "Cody"]
        e = _logged_guests(tmp_path, names)
        r = e.round
        for seq in range(1, 4):
            _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
        tee = _fired(e, 900, "Josh", 0, 4)                  # Josh teed off on 4, then he and Corey left
        _menu(e, 4)
        if pills:
            _pills(e, *pills)
        _played(e, 4, {0: ("Cody", 4)})
        assert r.left == {"Josh": 3, "Corey": 3} and tee.player == "Josh", pills


def test_a_shot_between_two_menus_on_the_hole_is_left_as_read(tmp_path):
    names = ["Josh", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    e.gspro.fires = 900
    _menu(e, 4)                                             # nothing changed
    tee = _fired(e, 901, "Josh", 0, 4)
    _menu(e, 4)                                             # Josh removed
    _played(e, 4, {0: ("Cody", 4)})
    assert r.left == {"Josh": 3} and tee.player == "Josh"


def test_the_menu_opened_again_after_play_is_left_to_the_log(tmp_path):
    names = ["Josh", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    e.gspro.fires = 900
    _menu(e, 4)
    _pills(e, "", "CODY")                                   # not saved: Josh plays 4
    e.gspro.turns += 1
    _played(e, 4, {0: ("Josh", 5), 1: ("Cody", 4)})
    tee = _fired(e, 910, "Josh", 0, 5)
    _menu(e, 5)                                             # removed on this visit, its screen unread
    _setup(e, "Cody", slot=0)
    assert r.left == {} and r.log_scores["Cody"][4] == 4
    _played(e, 5, {0: ("Cody", 4)})
    assert r.left == {"Josh": 4} and tee.player == "Josh" and r.log_scores["Cody"][4] == 4


def test_an_unread_card_ahead_of_the_player_up_leaves_it_to_the_others_rows(tmp_path):
    names = ["Josh", "Corey", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    _pills(e, "", "?", "CODY")
    _setup(e, "Cody", slot=1)                               # Josh or Corey closed up: which isn't known
    assert r.left == {}
    _setup(e, "Cody", "Corey", slot=1)                      # Corey on the others rows: Josh it was
    assert r.left == {"Josh": 3}


def test_empty_slot_moved_to_another_card_with_no_names_read_leaves_no_one(tmp_path):
    names = ["Josh", "Corey", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    _pills(e, "", "COREY", "CODY")
    _pills(e, "?", "", "?")                                 # Josh put back, Corey removed
    _setup(e, "Cody", slot=1)
    assert r.left == {} and e._pill_leavers is None
    _pills(e, "", "COREY", "CODY")
    _pills(e, "JOSH", "", "C0DY")                           # the same, Cody's card misread
    _setup(e, "Cody", slot=1)
    assert r.left == {} and e._pill_leavers is None
    _pills(e, "", "COREY", "CODY")
    _pills(e, "?", "", "C0DY")                              # the same, Josh's unread and Cody's misread
    _setup(e, "Cody", slot=1)
    assert r.left == {} and e._pill_leavers is None
    _pills(e, "", "COREY", "CODY")
    _pills(e, "?", "?", "?")                                # the same, nothing read
    _setup(e, "Cody", slot=1)
    assert r.left == {}
    _pills(e, "", "COREY", "CODY")
    _menu(e, 4)                                             # the same, on another visit not read
    _setup(e, "Cody", slot=1)
    assert r.left == {}
    _pills(e, "", "COREY", "CODY")
    _pills(e, "JOSH", "", "CODY", "PAUL")                   # the same, and Paul added
    _setup(e, "Cody", slot=1)
    assert r.left == {} and e._pill_leavers is None
    _pills(e, "", "COREY", "CODY")
    e._note_round_pills(r, ["JOSH", "", "CODY", *[None] * 5])   # the same, seen once before it's saved
    _setup(e, "Cody", slot=1)
    assert r.left == {} and e._pill_leavers is None
    _pills(e, "", "COREY", "CODY")
    e._note_round_pills(r, ["?", "", "CODY", *[None] * 5])      # Corey shown empty once, Josh unread
    _setup(e, "Cody", slot=1)
    assert r.left == {}


def test_one_shown_empty_as_another_tees_off_new_is_left_to_the_log(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _menu(e, 3)
    _pills(e, "", "BARROWS", "LEE")
    e.gspro.active_player = 2
    e._note_player(_tee("Dan"))
    _setup(e, "Barrows", slot=0)
    assert r.left == {} and r.arrivals
    _played(e, 4, {0: ("Barrows", 4), 1: ("Lee", 4), 2: ("Dan", 3)})
    assert r.left == {"Kroll": 3} and r.joined == {"Dan": 4} and r.log_scores["Dan"] == {4: 3}


def test_a_shot_struck_before_the_players_screen_keeps_its_player(tmp_path):
    names = ["Josh", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    tee = ShotRecord("Josh", Shot(club="Dr"), "hole 4 par 4", Hud(), [], round_id=r.id, hole_seq=4)
    e._fire_rows[900] = (None, tee, 0, 0)                   # Josh teed off on 4 in slot 0, then was removed
    e._row_source[900] = "GSPro's log (x)"
    e.gspro.fires = 900
    _pills(e, "", "CODY")
    _setup(e, "Cody", slot=0)
    assert r.left == {"Josh": 3} and tee.player == "Josh"


def test_an_empty_slot_on_a_hole_the_leaver_finished_is_left_to_the_log(tmp_path):
    names = ["Josh", "Corey", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    e.gspro.hole_scores[(0, 3)] = 5                         # Josh holed out on 4, the others still out there
    e._check_log_round()
    _pills(e, "", "COREY", "CODY")
    assert e._pill_leavers is None and r.log_scores["Josh"][4] == 5

    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4) for i, n in enumerate(names)})
    e.gspro.hole_scores[(0, 3)] = 5                         # the same, the booth not synced to it yet
    _pills(e, "", "COREY", "CODY")
    assert e._pill_leavers is None and 4 not in r.log_scores["Josh"]
    e._round_pills = None
    del e.gspro.hole_scores[(0, 3)]
    e.gspro._picked.add((0, 3))                              # the same, picked up: its score not posted yet
    _pills(e, "", "COREY", "CODY")
    assert e._pill_leavers is None


def test_what_holds_a_departure_back_is_logged_once(tmp_path, caplog):
    import logging

    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    r.slot_guess = True
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    with caplog.at_level(logging.INFO, logger="commentator.engine"):
        _menu(e, 3)
        _played(e, 4, {0: ("Kroll", 4), 1: ("Barrows", 5)})
        e._check_log_round()
    held = [m for m in caplog.messages if "no one taken as left yet" in m]
    assert r.left == {} and len(held) == 1 and "slot order is a guess" in held[0]


def test_a_player_removed_with_the_menu_opened_is_seen_after_one_hole(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _menu(e, 3)                                             # after hole 3 holed out
    _played(e, 4, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    assert r.menus == [(3, 9, 0)] and r.left == {"Lee": 3}

    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    e._shot_seq += 1                                        # Barrows teed off on 4, then was removed;
    tee = ShotRecord("Barrows", Shot(club="Dr"), "hole 4 par 4", _tee("Barrows"), [],
                     round_id=r.id, hole_seq=4, impact_seq=e._shot_seq)
    _menu(e, 4)
    e.state.shots.append(tee)                               # his shot's record was kept after the menu opened
    _played(e, 4, {0: ("Kroll", 4), 1: ("Lee", 7)})
    assert r.left == {"Barrows": 3} and r.log_scores["Lee"] == {1: 6, 2: 6, 3: 6, 4: 7}


def test_a_removal_the_menu_cant_settle_is_still_seen_after_two_holes(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _menu(e, 3)
    e._shot_seq += 1
    e.state.shots.append(ShotRecord("Lee", Shot(club="PT"), "hole 4 par 4", _tee("Lee"), [],
                                    round_id=r.id, hole_seq=4, impact_seq=e._shot_seq))   # a misread
    _played(e, 4, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    assert r.left == {}
    _played(e, 5, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    assert r.left == {"Lee": 3}


def test_one_quiet_hole_with_the_menu_opened_long_before_still_waits(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    _played(e, 1, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _menu(e, 1)
    for seq in (2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _played(e, 4, {0: ("Kroll", 4), 1: ("Barrows", 5)})
    assert r.left == {}


def test_a_name_close_to_a_players_in_a_new_slot_after_the_menu_is_someone_added(tmp_path):
    for opened in (False, True):
        e = _logged_guests(tmp_path, ["Mike", "Smith"])
        r = e.round
        e._note_player(_tee("Mike"))
        for seq in (1, 2, 3):
            _played(e, seq, {0: ("Mike", 4), 1: ("Smith", 5)})
        if opened:
            _menu(e, 3)
        e.gspro.active_player = 0
        e._note_player(_tee("Mikey", score="+1"))           # Mike, misread: in his own slot
        e.gspro.active_player = 2
        e._note_player(_tee("Mikey", score="E"))
        assert r.slot_names == (["Mike", "Smith", "Mikey"] if opened else ["Mike", "Smith"])
        assert r.arrivals == []
    e = _logged_guests(tmp_path, ["Mike", "Smith"])
    e._note_player(_tee("Mike"))
    _played(e, 1, {0: ("Mike", 4), 1: ("Smith", 5)})
    _menu(e, 1)
    e.gspro.active_player = None                            # no slot up in the log yet
    e._note_player(_tee("Mikey", score="+1"))
    assert e.round.slot_names == ["Mike", "Smith"]


def test_a_player_added_as_another_is_removed_takes_the_slot_once_the_hole_is_done(tmp_path):
    # One removed and one added at the same menu: GSPro's count of slots doesn't change.
    for gone, order in (("Lee", ["Kroll", "Barrows", "Dan"]), ("Barrows", ["Kroll", "Lee", "Dan"])):
        e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
        r = e.round
        for seq in (1, 2, 3):
            _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
        _menu(e, 3)
        e.gspro.active_player = 2
        e._note_player(_tee("Dan"))
        assert "Dan" not in r.roster and r.arrivals == [("Dan", None, 4, 2)]
        _played(e, 4, dict(enumerate([(x, 3 if x == "Dan" else 4) for x in order])))
        assert r.left == {gone: 3} and r.slot_names == order and r.joined == {"Dan": 4} and r.arrivals == []
        assert r.log_scores["Dan"] == {4: 3} and r.log_scores[gone] == {1: 5 if gone == "Barrows" else 6} | {
            2: 5 if gone == "Barrows" else 6, 3: 5 if gone == "Barrows" else 6}

    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])   # no menu: nothing says anyone was swapped
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    e.gspro.active_player = 2
    e._note_player(_tee("Dan"))
    _played(e, 4, {0: ("Kroll", 4), 1: ("Barrows", 4), 2: ("Dan", 3)})
    assert r.arrivals == [] and r.left == {} and "Dan" not in r.roster


def test_a_swap_settled_a_hole_late_keeps_the_hole_they_joined_and_everyone_can_be_replaced(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _menu(e, 4)                                             # opened during hole 4, so still recent on 5
    e.gspro.active_player = 2
    e._note_player(_tee("Dan"))
    _played(e, 4, {0: ("Kroll", 4), 1: ("Barrows", 4), 2: ("Dan", 3)}, unread={0})   # Kroll unread: not clear
    e._note_player(_tee("Dan", score="-1"))                 # his next tee
    _played(e, 5, {0: ("Kroll", 4), 1: ("Barrows", 4), 2: ("Dan", 3)})
    assert r.left == {"Lee": 3} and r.joined == {"Dan": 4} and r.log_scores["Dan"] == {4: 3, 5: 3}

    e = _logged_guests(tmp_path, ["Kroll"])
    r = e.round
    for seq in (1, 2):
        _played(e, seq, {0: ("Kroll", 4)})
    _menu(e, 2)
    e.gspro.active_player = 0
    e._note_player(_tee("Dan"))
    _played(e, 3, {0: ("Dan", 3)})
    assert r.left == {"Kroll": 2} and r.slot_names == ["Dan"] and r.log_scores["Dan"] == {3: 3}


def test_a_swap_that_doesnt_settle_is_dropped(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows", "Lee"])
    r = e.round
    for seq in (1, 2, 3):
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 5), 2: ("Lee", 6)})
    _menu(e, 3)
    e.gspro.active_player = 2
    e._note_player(_tee("Dan"))
    for seq in (4, 5):                                      # Lee still read: who left isn't clear
        _played(e, seq, {0: ("Kroll", 4), 1: ("Barrows", 4), 2: ("Lee", 3)})
    assert r.arrivals == [("Dan", None, 4, 2)] and r.left == {}
    _played(e, 6, {0: ("Kroll", 4), 1: ("Barrows", 4), 2: ("Lee", 3)})
    assert r.arrivals == [] and "Dan" not in r.roster


def test_a_newcomer_waits_while_a_slot_is_unnamed(tmp_path):
    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    r = e.round
    r.slot_names[1] = None
    e.gspro.hole_scores.update({(0, 0): 4, (1, 0): 7, (0, 1): 4, (1, 1): 7})
    r.seq = 3
    e.gspro.active_player = 2
    e._note_player(_tee("Derek", score="+1"))
    assert "Derek" not in r.roster


async def test_a_guests_misread_name_is_still_theirs_and_a_misread_admission_is_renamed(tmp_path):
    from commentator.models import Shot

    e = _guest_round(tmp_path, ["Kroll"])
    e._note_player(_tee("Barr0ws"))   # added under a misread
    assert list(e.round.roster) == ["Kroll", "Barr0ws"]
    for text in ("Barrows 2nd (E) Shot 2", "Barows 2nd (E) Shot 2", "BARROWS 2nd (E) Shot 2"):
        assert e._player(text, None) == "Barr0ws"
    e.store.record_shot(player="Barr0ws", hole="hole 1 par 3", shot=Shot(club="7I"), before=_tee("Barr0ws"),
                        after=Hud(lie="green"), tags=[], carry_game_yards=None, total_yards=None,
                        offline_yards=None, course="Pebble Beach", is_league=False)
    for shot in (2, 3, 4):
        e._note_player(_tee("Barrows", shot))
    r = e.round
    assert list(r.roster) == ["Kroll", "Barrows"] and r.slot_names == ["Kroll", "Barrows"]
    assert [x[0] for x in e.store.db.execute("SELECT player FROM shots")] == ["Barrows"]
    e.cfg.source.gspro_log_truth = True
    assert e._gspro_idx("Barr0ws") == 1             # a shot in flight across the rename keeps its log index


async def test_a_near_name_after_its_lookalike_teed_off_is_held_until_read_again(tmp_path):
    e = _guest_round(tmp_path, ["Mike", "Smith"])
    e._note_player(_tee("Mike"))
    e._note_player(_tee("Mikey"))                   # Mike or a misread of him: held
    assert list(e.round.roster) == ["Mike", "Smith"]
    assert e._player("Mikey E Shot 1 150 YDS", None) != "Mike"
    e._note_player(_tee("Smith"))
    e._note_player(_tee("Mikey", 2, "E"))           # read again at another shot: a player
    assert e.round.slot_names == ["Mike", "Mikey", "Smith"]
    assert e._player("Mikey 2nd (E) Shot 2", None) == "Mikey"
    # A re-read of Mike's own tee setup with look-alike characters is still Mike.
    e._note_player(_tee("M1ke"))
    assert list(e.round.roster) == ["Mike", "Smith", "Mikey"]


async def test_the_scorecard_adds_a_player_the_round_missed_in_its_row_order(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["Kroll", "Smith"])
    r = e.round
    card = Scorecard(holes=list(range(1, 19)), scores={"KROLL": {1: 3}, "BARROWS": {1: 4}, "SMITH": {1: 5}})
    assert r.apply_scorecard(card) and e._admit_from_card(r, card)
    r.apply_scorecard(card)
    assert r.slot_names == ["Kroll", "Barrows", "Smith"] and r.card_scores["Barrows"] == {1: 4}
    assert not e._admit_from_card(r, card)          # once


async def test_a_lookalike_of_the_opening_player_is_held_and_the_card_doesnt_duplicate_a_misread(tmp_path):
    from commentator.hud import Scorecard
    from commentator.league import League
    from commentator.models import RoundStartEvent

    # Mike opens (the round start's setup); Mikey, missed at the start, is next: held, not Mike's.
    e = _engine_with(tmp_path, League({}))
    e.current_par, e.current_course = 3, "Pebble Beach"
    await e.handle_round_start(RoundStartEvent(hud=_tee("Mike")))
    e._note_player(_tee("Mikey"))
    assert list(e.round.roster) == ["Mike"] and e._player("Mikey E Shot 1 150 YDS", None) != "Mike"
    # Ambiguous between two players: held, not added.
    e = _guest_round(tmp_path / "b", ["Barrows", "Barrow"])
    e._note_player(_tee("Barows"))
    assert list(e.round.roster) == ["Barrows", "Barrow"]
    # A guest added under a look-alike misread is the card's row for that name, not a new player.
    e = _guest_round(tmp_path / "c", ["M1ke", "Smith"])
    card = Scorecard(holes=list(range(1, 19)), scores={"MIKE": {1: 3}, "SMITH": {1: 4}})
    assert e.round.apply_scorecard(card) and not e._admit_from_card(e.round, card)
    assert e.round.card_scores["M1ke"] == {1: 3}


async def test_held_guests_and_card_rows_keep_gspros_order(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["John", "Smith"])
    for who in ("John", "John A", "John B", "Smith"):
        e._note_player(_tee(who))
    e._note_player(_tee("John B", 2))
    e._note_player(_tee("John A", 2))
    assert e.round.slot_names == ["John", "John A", "John B", "Smith"]

    e = _guest_round(tmp_path / "b", ["Smith", "Jones"])
    card = Scorecard(holes=list(range(1, 19)),
                     scores={"SMITH": {1: 3}, "MIKE": {1: 4}, "MIKEY": {1: 5}, "JONES": {1: 6}})
    assert e.round.apply_scorecard(card) and e._admit_from_card(e.round, card)
    assert e.round.slot_names == ["Smith", "Mike", "Mikey", "Jones"]


def test_renaming_back_and_forth_keeps_one_current_name(tmp_path):
    e = _guest_round(tmp_path, ["Barr0ws"])
    r = e.round
    assert r.rename_player("Barr0ws", "Barrows") and r.rename_player("Barrows", "Barr0ws")
    assert r.current_name("Barrows") == r.current_name("Barr0ws") == "Barr0ws"


def test_a_misread_league_players_name_is_still_their_league_name(tmp_path):
    from commentator.round import Round

    e = _engine(tmp_path)
    e.round = Round(league=e.league, gspro_players=["MikeD"], course="X", scheduled_format=None, holes=18,
                    is_league=False)
    assert e._player("M1keD 2nd (E) Shot 2 150 YDS", None) == e._player("MikeD 2nd (E) Shot 2 150 YDS", None) == "Mike"


def test_a_card_row_a_letter_off_a_held_name_is_that_player(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["Mike", "Smith"])
    e._note_player(_tee("Mike"))
    e._note_player(_tee("Mikey"))   # held
    card = Scorecard(holes=list(range(1, 19)), scores={"MIKE": {1: 3}, "MIKEYY": {1: 4}, "SMITH": {1: 5}})
    assert e.round.apply_scorecard(card) and e._admit_from_card(e.round, card)
    assert e.round.slot_names == ["Mike", "Mikey", "Smith"] and not e.round.held


def test_a_card_row_near_a_player_matched_only_loosely_isnt_added(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["Mike", "Smith"])
    card = Scorecard(holes=list(range(1, 19)), scores={"MIK": {1: 3}, "MIKEY": {1: 4}, "SMITH": {1: 5}})
    assert e.round.apply_scorecard(card)
    assert not e._admit_from_card(e.round, card) and list(e.round.roster) == ["Mike", "Smith"]
    # A name a guest was renamed from is the new player's once they're added.
    e.round.rename_player("Mike", "Jon")
    assert e.round.add_player("Mike") and e.round.current_name("Mike") == "Mike"


async def test_a_scorecard_read_missing_a_row_adds_nobody(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["John", "Smith"])
    r = e.round
    card = Scorecard(holes=list(range(1, 19)), scores={"MIKE": {1: 4}, "SMITH": {1: 5}})   # JOHN's row unread
    r.apply_scorecard(card)
    assert not e._admit_from_card(r, card) and r.slot_names == ["John", "Smith"]


async def test_a_name_with_letters_missing_read_twice_waits_for_the_card(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["John A", "John B"])
    e._note_player(_tee("John A"))
    e._note_player(_tee("John"))          # John B, his last letter dropped
    e._note_player(_tee("John", 2))       # and again
    assert list(e.round.roster) == ["John A", "John B"]
    card = Scorecard(holes=list(range(1, 19)), scores={"JOHN A": {1: 3}, "JOHN B": {1: 4}})
    e.round.apply_scorecard(card)
    assert not e._admit_from_card(e.round, card) and e.round.slot_names == ["John A", "John B"]


async def test_no_card_row_below_an_unresolved_one_is_added(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["John A", "Smith"])
    r = e.round
    r.slot_names = ["John A", None, None, "Smith"]
    card = Scorecard(holes=list(range(1, 19)),
                     scores={"JOHN": {1: 3}, "JOHN B": {1: 4}, "BARROWS": {1: 5}, "SMITH": {1: 6}})
    r.apply_scorecard(card)
    assert not e._admit_from_card(r, card) and r.slot_names == ["John A", None, None, "Smith"]


async def test_no_card_row_below_one_without_scores_is_added(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["Mike", "Smith"])
    r = e.round
    r.slot_names = ["Mike", None, None, "Smith"]
    card = Scorecard(holes=list(range(1, 19)),
                     scores={"MIKE": {1: 3}, "BARROWS": {}, "JONES": {1: 4}, "SMITH": {1: 6}})
    r.apply_scorecard(card)
    assert not e._admit_from_card(r, card) and r.slot_names == ["Mike", None, None, "Smith"]


async def test_a_scorecard_with_fewer_rows_than_slots_adds_nobody(tmp_path):
    from commentator.hud import Scorecard

    e = _guest_round(tmp_path, ["Mike", "Smith"])
    r = e.round
    r.slot_names = ["Mike", None, None, "Smith"]
    card = Scorecard(holes=list(range(1, 19)), scores={"MIKE": {1: 3}, "JONES": {1: 5}, "SMITH": {1: 6}})
    r.apply_scorecard(card)   # BARROWS's name unread: his row isn't there at all
    assert not e._admit_from_card(r, card) and r.slot_names == ["Mike", None, None, "Smith"]


async def test_a_held_player_confirmed_late_takes_an_unread_slot_not_a_new_one(tmp_path):
    e = _guest_round(tmp_path, ["Mike", "Smith"])
    e.round.slot_names = ["Mike", None, None, "Smith"]
    e.cfg.source.gspro_log_truth = True
    for name in ("Mike", "Mikey", "Barrows", "Smith"):
        e._note_player(_tee(name))
    assert e._gspro_idx("Barrows") is None and e._gspro_idx("Mike") == 0   # Mikey may be a player
    e._last_row[1] = ("barrows' shot",)
    e._note_player(_tee("Mikey", 2))
    assert e.round.slot_names == ["Mike", "Mikey", "Barrows", "Smith"]
    assert e._gspro_idx("Barrows") == 2 and 1 not in e._last_row


async def test_a_league_player_teed_after_a_held_name_waits_for_their_index_too(tmp_path):
    from commentator.round import Round

    e = _engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    e.round = Round(league=e.league, gspro_players=["Zed", "MikeD"], course="X", scheduled_format=None, holes=18,
                    is_league=False)
    e.round.slot_names = ["Zed", "MikeD"]
    for name in ("Zed", "Zedd", "MikeD"):
        e._note_player(_tee(name))
    assert e.round.held and e._gspro_idx("Mike") is None



def test_a_shot_with_no_name_on_screen_goes_to_whoever_gspros_log_says_hit_it(tmp_path):
    from commentator.models import Shot
    from commentator.state import ShotRecord

    e = _guest_round(tmp_path, ["Kroll"])
    e.cfg.source.gspro_log_truth = True
    assert e._solo_name() == "Kroll"                 # one player: every shot is theirs
    e.gspro.players_seen.update({0, 1})
    assert e._solo_name() is None                    # the log saw a second player

    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.gspro.players_seen.update({0, 1})

    def shot(fire, who, owner):
        rec = ShotRecord(who or "unknown", Shot(club="PT"), "hole 1 par 3", Hud(), [], round_id=e.round.id)
        sid = e.store.record_shot(player=who, hole="hole 1 par 3", shot=Shot(club="PT"), before=Hud(),
                                  after=Hud(), tags=[], carry_game_yards=None, total_yards=None,
                                  offline_yards=None, course="X", attributed=bool(who))
        e._fire_rows[fire] = (sid, rec, None, None)
        e._row_source[fire] = "screen" if who else "none yet"
        e._owners_due.add(fire)
        e.gspro._fire_info.setdefault(fire, {"player": owner})
        e.gspro.fires = fire
        e._apply_log_corrections()
        return rec, e.store.db.execute("SELECT player, attributed FROM shots WHERE id = ?", (sid,)).fetchone()

    first, _ = shot(1, None, 1)
    assert first.player == "unknown"                          # not confirmed yet: unknown beats a guess
    shot(2, "Barrows", 1)
    assert shot(3, None, 1)[0].player == "unknown"
    shot(4, "Barrows", 1)
    assert first.player == "Barrows"                          # two reads agreed with the log: the earlier too
    rec, row = shot(5, None, 1)
    assert rec.player == "Barrows" and tuple(row) == ("Barrows", 1)
    assert e._fire_rows[5][2] == 1                            # later corrections find it as theirs
    e._last_row[1] = (1, None, None, None, None)
    e.gspro._fire_info[6] = {"player": 1, "holed": True}
    rec, row = shot(6, None, 1)
    assert rec.outcome == "holed" and 1 not in e._last_row   # its result, and it's their last shot now
    assert shot(7, None, 0)[0].player == "Kroll"              # the other slot's known: this one's the rest
    assert shot(8, "Kroll", 1)[0].player == "Kroll"           # the screen wins a disagreement...
    assert shot(9, None, 1)[0].player == "unknown"            # ...and the slot isn't trusted any more
    rec, _ = shot(10, None, None)
    assert 10 in e._owners_due                                # the shooter's line isn't in yet


@pytest.mark.parametrize("at_once", [True, False])
async def test_a_round_with_the_player_box_hidden_still_names_every_shot(tmp_path, monkeypatch, at_once):
    import asyncio

    from commentator.models import RoundEndEvent, ShotEvent
    from commentator.sources.gspro_log import parse_events

    # A reported round, replayed: one player, commentary off, GSPro hiding the player box for the
    # flight, so six of nine shots were read with no name and went in the stats as "unknown". GSPro's
    # log names them: as they're hit (the round's only player), or after (the log's shooter).
    e, r = await _log_round(tmp_path)
    c = e.cfg.commentary
    c.hole_result_window_seconds = c.lag_result_window_seconds = 0.05
    e._follower = type("Follower", (), {"primed": True})()
    e.gspro.version = "3.1.6.20"
    if not at_once:
        monkeypatch.setattr(e, "_solo_name", lambda: None)
    clubs = ["7I", "PW", "PT", "7I", "SW", "PT", "PT", "PW", "PT"]
    named = {1, 2, 4}   # the shots whose player box the screen read
    text = (Path(__file__).parent / "fixtures/logs/3.1.6.20-solo-player-box-hidden/output_log.txt").read_text()
    e.commentary_on = False
    shots = 0
    for ev in parse_events(text):
        if ev.kind == "end_round":
            await asyncio.sleep(0.6)   # the named shots' background result watches poll twice a second
            e._apply_log_corrections()
            await e.handle_round_end(RoundEndEvent(reason="test"))
        e.gspro.apply(ev)
        if ev.kind == "launch_mode":   # the line after "Shot Fired": the shot's in, as the booth sees it
            shots += 1
            hud = Hud(player_text="MikeD E Shot 1 100 YDS", shot_number=1) if shots in named else Hud()
            await e.handle_shot(ShotEvent(shot=Shot(club=clubs[shots - 1], carry=5.0 if clubs[shots - 1] == "PT"
                                                    else 120.0), hud_hint=hud, impact_hud_hint=hud))
        elif ev.kind == "state":
            e._apply_log_corrections()
    assert shots == 9
    rows = e.store.db.execute("SELECT player, outcome FROM shots ORDER BY id").fetchall()
    assert {p for p, _ in rows} == {"Mike"}
    rows = [row for row in rows if row[1] != "gimme"]   # the conceded putts GSPro counted: 4, 5 and 3
    assert len(rows) == 9
    outcomes = {i + 1: o for i, (_, o) in enumerate(rows) if clubs[i] == "PT"}
    assert outcomes == {3: "conceded", 6: "missed", 7: "conceded", 9: "conceded"}


def _row_maker(e):
    """Record a shot the way handle_shot does for GSPro's log (its fire, who the screen said), and run the
    log corrections with the shooter's line (`owner`, `hole`) in."""
    from commentator.state import ShotRecord

    def shot(fire, who, owner, hole=0, outcome=None, club="7I", sp=None, slot=None):
        rec = ShotRecord(who or "unknown", Shot(club=club), "hole 1 par 4", Hud(), [], round_id=e.round.id)
        rec.outcome = outcome
        sid = e.store.record_shot(player=who, hole="hole 1 par 4", shot=Shot(club=club), before=Hud(),
                                  after=Hud(), tags=[], carry_game_yards=None, total_yards=None,
                                  offline_yards=None, course="X", attributed=bool(who))
        # (`slot`: the one the screen's name had when it was recorded, when not the log's)
        e._fire_rows[fire] = (sid, rec, (owner if slot is None else slot) if who else None, hole if who else None)
        e._row_source[fire] = "screen" if who else "none yet"
        e._owners_due.add(fire)
        e.gspro._fire_info[fire] = {"player": owner, "hole": hole}
        if sp is not None:
            e.gspro._fire_info[fire]["launch"] = {"sp": sp, **_LAUNCH}
        e.gspro.fires = fire
        e._apply_log_corrections()
        return rec
    return shot


def test_the_setup_screens_slots_name_a_shot_gspro_hid_the_name_for(tmp_path):
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    assert shot(1, None, 1).player == "unknown"              # a tee-order guess at the slots isn't enough
    e.round.setup_slots = ["Kroll", "Barrows"]               # read off GSPro's setup screen
    assert shot(2, None, 1).player == "Barrows"
    shot(3, "Kroll", 1)                                      # the screen says otherwise: that slot's in doubt
    assert shot(4, None, 1).player == "unknown"
    assert shot(5, None, 0).player == "Kroll"                # the other's still good


def _file_ball(name, sp, hole=0, n=1):
    """A currentRound.dat stroke of `name`'s with ball speed `sp` (the rest of its launch as _LAUNCH)."""
    return {"ShotID": f"{name}-{hole}-{n}", "PlayerName": name, "Hole": hole, "HoleShot": n, "ShotResult": 0,
            "HoleResult": 3, "EndingSurface": 2, "GhostData": {"sp": sp, **_LAUNCH}}


_LAUNCH = {"el": 12.0, "az": 0.5, "ts": 3000.0, "sa": 2.0}


def test_gspros_round_file_places_the_players_the_setup_screen_misread(tmp_path):
    # The setup screen read Kroll first, but GSPro has Barrows in slot 0: the log credited slot 0 with
    # the ball the round file has under Barrows.
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Kroll", "Barrows"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    e._file_entries = [_file_ball("Barrows", 150.0), _file_ball("Kroll", 140.0)]
    e.gspro._fire_info = {1: {"player": 0, "hole": 0, "launch": {"sp": 150.0, **_LAUNCH}},
                          2: {"player": 1, "hole": 0, "launch": {"sp": 140.0, **_LAUNCH}}}
    e.gspro.fires = 2
    assert e._slot_trust(0, "Kroll") == "the setup screen's slots"
    e._apply_log_corrections()
    assert e.round.slot_names == ["Barrows", "Kroll"] and e.round.setup_slots is None
    assert e._slot_trust(0, "Barrows") == "GSPro's round file names the slot" and e._slot_trust(0, "Kroll") is None
    assert e._gspro_idx("Barrows") == 0 and e._gspro_idx("Kroll") == 1
    shot = _row_maker(e)
    e._last_row[1] = e._pending_finish[1] = (e.store.db.execute("SELECT coalesce(max(id), 0) + 1 FROM shots")
                                             .fetchone()[0], None, 0, 0, 0)   # followed on Kroll's slot
    e._file_entries += [_file_ball("Barrows", 130.0, n=2), _file_ball("Kroll", 120.0, n=2)]
    rec = shot(3, "Kroll", 0, outcome="holed", sp=130.0, slot=1)
    assert rec.player == "Barrows"                           # the screen misread who was up: the file's stands
    assert rec.outcome is None and 1 not in e._last_row and 1 not in e._pending_finish   # Kroll's slot's, void
    e.gspro._fire_info[3]["holed"], e.gspro.fires = True, 40   # re-graded on its own slot, however late
    e._settle_outcomes()
    assert rec.outcome == "holed"
    assert shot(4, None, 1).player == "Kroll"                # a hidden name is the file's slot's
    # Kroll's own ball credited to slot 0 (Barrows left, and GSPro closed the slots up): the file has it
    # under Kroll, so the screen's name stands.
    assert shot(5, "Kroll", 0, sp=120.0).player == "Kroll"
    # Kroll in two slots: neither is known to be his any more (slot 1 was, before the slots closed up).
    assert e.round.file_slots == {} and e._slot_trust(1, "Kroll") != "GSPro's round file names the slot"


def test_a_shot_the_file_moves_to_its_shooters_slot_is_their_last_not_their_shot_before(tmp_path):
    # Barrows' earlier ball waits on his slot for where it stopped: the next one, credited to Kroll's
    # slot, is Barrows' by GSPro's round file, and his next setup is where THAT one stopped.
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Kroll", "Barrows"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    e._file_entries = [_file_ball("Barrows", 150.0), _file_ball("Kroll", 140.0)]
    e.gspro._fire_info = {1: {"player": 0, "hole": 0, "launch": {"sp": 150.0, **_LAUNCH}},
                          2: {"player": 1, "hole": 0, "launch": {"sp": 140.0, **_LAUNCH}}}
    e.gspro.fires = 2
    e._apply_log_corrections()
    assert e._gspro_idx("Barrows") == 0
    shot = _row_maker(e)
    older = shot(2, "Barrows", 0, sp=150.0)
    e._last_row[0] = e._pending_finish[0] = (e._fire_rows[2][0], older, 0, 0, 0)
    e._file_entries += [_file_ball("Barrows", 130.0, n=2)]
    rec = shot(3, "Kroll", 0, sp=130.0, slot=1)
    assert rec.player == "Barrows"
    assert 0 not in e._last_row and 0 not in e._pending_finish


def test_a_hole_out_the_screen_misread_next_stroke_unholed_stands_once_the_file_renames_it(tmp_path):
    # Kroll holed out; Barrows' next stroke, read as Kroll's, was stored as Kroll's fourth (unholing his
    # third). GSPro's round file has it as Barrows': Kroll's hole-out stands again.
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Kroll", "Barrows"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    e._file_entries = [_file_ball("Barrows", 150.0), _file_ball("Kroll", 140.0)]
    e.gspro._fire_info = {1: {"player": 0, "hole": 0, "launch": {"sp": 150.0, **_LAUNCH}},
                          2: {"player": 1, "hole": 0, "launch": {"sp": 140.0, **_LAUNCH}}}
    e.gspro.fires = 2
    e._apply_log_corrections()
    assert e._gspro_idx("Kroll") == 1
    shot = _row_maker(e)
    holed = shot(2, "Kroll", 1, outcome="holed", sp=140.0)
    holed.shot_id = hid = e._fire_rows[2][0]
    e.state.shots.append(holed)
    e.store.set_shot_result(hid, outcome="holed")
    record = e.store.record_shot

    def unholing(**kw):   # (the store's played-on check, with the strokes' numbers)
        sid = record(**kw)
        e.store.db.execute("UPDATE shots SET outcome = 'missed' WHERE id = ?", (hid,))
        return sid
    e.store.record_shot = unholing
    e._file_entries += [_file_ball("Barrows", 130.0, n=2)]
    rec = shot(3, "Kroll", 0, sp=130.0, slot=1)
    assert rec.player == "Barrows"
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (hid,)).fetchone()[0] == "holed"


def test_a_shared_profiles_shot_the_file_gives_its_own_shooter_counts_in_their_stats(tmp_path):
    # Read as a shared profile's (not counted for anyone), GSPro's round file has the ball as Barrows' own.
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Kroll", "Barrows"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    e._file_entries = [_file_ball("Barrows", 150.0), _file_ball("Kroll", 140.0)]
    e.gspro._fire_info = {1: {"player": 0, "hole": 0, "launch": {"sp": 150.0, **_LAUNCH}},
                          2: {"player": 1, "hole": 0, "launch": {"sp": 140.0, **_LAUNCH}}}
    e.gspro.fires = 2
    e._apply_log_corrections()
    shot = _row_maker(e)
    e._anonymous = lambda p: p == "Kroll"
    record = e.store.record_shot
    e.store.record_shot = lambda **kw: record(**{**kw, "attributed": kw["player"] != "Kroll"})
    e._file_entries += [_file_ball("Barrows", 130.0, n=2)]
    rec = shot(3, "Kroll", 0, sp=130.0, slot=1)
    assert rec.player == "Barrows"
    assert tuple(e.store.db.execute("SELECT player, attributed FROM shots WHERE id = ?",
                                    (e._fire_rows[3][0],)).fetchone()) == ("Barrows", 1)


def test_a_late_stored_earlier_swing_the_file_moves_keeps_its_shooters_newer_finish(tmp_path):
    # Barrows' later swing (fire 3) is already his last; the earlier one (fire 2), stored after it by a
    # slow handler, moves to his slot: his newer swing's finish still follows.
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Kroll", "Barrows"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    e._file_entries = [_file_ball("Barrows", 150.0), _file_ball("Kroll", 140.0)]
    e.gspro._fire_info = {1: {"player": 0, "hole": 0, "launch": {"sp": 150.0, **_LAUNCH}},
                          2: {"player": 1, "hole": 0, "launch": {"sp": 140.0, **_LAUNCH}}}
    e.gspro.fires = 2
    e._apply_log_corrections()
    assert e._gspro_idx("Barrows") == 0
    shot = _row_maker(e)
    newer = shot(4, "Barrows", 0, sp=150.0)
    nid = e._fire_rows[4][0]
    e._last_row[0] = e._pending_finish[0] = (nid, newer, 0, 0, 0)
    e._file_entries += [_file_ball("Barrows", 130.0, n=2)]
    rec = shot(3, "Kroll", 0, sp=130.0, slot=1)
    assert rec.player == "Barrows" and e._fire_rows[3][0] > nid
    assert e._last_row[0][0] == nid and e._pending_finish[0][0] == nid


def test_a_result_followed_on_the_right_slot_under_a_misread_order_goes_with_the_shot_the_file_renames(tmp_path):
    # The setup screen read Kroll first, and the screen read Kroll for Barrows' ball: its result was
    # followed on slot 0, Barrows' own, so it stands when GSPro's round file has the ball as Barrows'.
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Kroll", "Barrows"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    rec = shot(1, "Kroll", 0, outcome="holed", sp=150.0)
    sid = e._fire_rows[1][0]
    e._last_row[0] = e._pending_finish[0] = (sid, None, 0, 0, 0)
    e._file_entries, e._file_version = [_file_ball("Barrows", 150.0)], 2
    e._apply_log_corrections()
    assert rec.player == "Barrows" and rec.outcome == "holed" and sid not in e._void_watch
    assert e._last_row[0][0] == sid and e._pending_finish[0][0] == sid   # where it stopped still follows
    assert e.store.db.execute("SELECT player FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "Barrows"


def test_a_shot_named_right_but_followed_on_a_misread_orders_slot_is_graded_on_its_own_once_the_file_places_it(tmp_path):
    # The setup screen read Bob second, but GSPro has him first: his putt, named right, was followed on
    # slot 1. GSPro's round file places him in slot 0, and the putt's graded there.
    e = _guest_round(tmp_path, ["Alice", "Bob"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Alice", "Bob"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    rec = shot(1, "Bob", 0, outcome="holed", sp=150.0, slot=1)
    e._outcomes_due.discard(1)   # (the log's owner line was taken already)
    e._file_entries, e._file_version = [_file_ball("Bob", 150.0)], 2
    e._apply_log_corrections()
    assert rec.player == "Bob" and e._fire_rows[1][2] == 0
    e.gspro._fire_info[1]["holed"], e.gspro.fires = True, 40
    e._settle_outcomes()
    assert rec.outcome == "holed"


def test_a_pickup_given_on_the_misread_players_slot_stays_theirs_when_the_file_renames_the_shot(tmp_path):
    # Bob's ball read as Alice's, followed on Alice's slot, where GSPro logged Alice picking up: the
    # pick-up is Alice's, not Bob's, once GSPro's round file has the ball as his.
    e = _guest_round(tmp_path, ["Alice", "Bob"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Alice", "Bob"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    rec = shot(1, "Alice", 1, sp=150.0, slot=0)
    e._picked_fires[1] = e._fire_rows[1][0]
    e.round.picked_up.add(("Alice", rec.hole_seq))
    e._file_entries, e._file_version = [_file_ball("Bob", 150.0)], 2
    e._apply_log_corrections()
    assert rec.player == "Bob" and ("Bob", rec.hole_seq) not in e.round.picked_up and 1 not in e._picked_fires


def test_a_setup_order_the_round_file_overturns_takes_back_the_log_scores_read_under_it(tmp_path):
    # The setup screen's order was trusted, and the log's scores were read by it; GSPro's round file has
    # Bob in slot 0, so none of its placements are known to hold: their scores go back to the log.
    e = _guest_round(tmp_path, ["Alice", "Bob", "Carol", "Dan"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Alice", "Bob", "Carol", "Dan"]
    e.gspro.players_seen.update({0, 1, 2, 3})
    e.gspro.mode = "course"
    e.round.log_scores = {n: {1: 4} for n in ("Alice", "Bob", "Carol", "Dan")}
    e._file_entries = [_file_ball("Bob", 150.0)]
    e.gspro._fire_info = {1: {"player": 0, "hole": 0, "launch": {"sp": 150.0, **_LAUNCH}}}
    e.gspro.fires = 1
    e._apply_log_corrections()
    assert e.round.file_slots == {"Bob": 0} and e.round.slot_guess
    assert "Carol" not in e.round.log_scores and "Dan" not in e.round.log_scores


def test_a_shot_the_log_credited_before_the_round_file_had_it_is_moved_once_the_file_names_the_slot(tmp_path):
    # The setup screen had the slots right, but the screen read Kroll for Barrows' ball, and its score
    # line came in before GSPro's round file was matched: kept as Kroll's then, Barrows' once it is.
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Barrows", "Kroll"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    rec = shot(1, "Kroll", 0, sp=150.0)
    assert rec.player == "Kroll"                             # nothing yet to say otherwise
    e._file_entries, e._file_version = [_file_ball("Barrows", 150.0)], 2
    e._apply_log_corrections()
    assert e.round.file_slots == {"Barrows": 0} and rec.player == "Barrows"
    rec = shot(2, "Kroll", 0, sp=140.0)                      # slot 0 is Barrows', but the file hasn't this ball
    assert rec.player == "Kroll"
    e._file_entries, e._file_version = [*e._file_entries, _file_ball("Barrows", 140.0, n=2)], 3
    e._apply_log_corrections()
    assert rec.player == "Barrows"                           # it has now: no new slot, still moved


def test_no_file_slots_without_the_logs_launch_numbers(tmp_path):
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.setup_slots = ["Kroll", "Barrows"]
    e._file_entries = [_file_ball("Barrows", 150.0)]
    e.gspro._fire_info = {1: {"player": 0, "hole": 0}}       # GSPro 3.59 logs no launch numbers
    e.gspro.fires = 1
    e._apply_log_corrections()
    assert e.round.file_slots == {} and e.round.slot_names == ["Kroll", "Barrows"] and not e.round.slot_guess


def test_screen_reads_correct_a_guessed_slot_order_and_its_log_scores(tmp_path):
    # Joined mid-round on a green: the HUD's list put Dan first, but GSPro has Derek in slot 0, Dan in 2.
    e = _guest_round(tmp_path, ["Dan", "Drew", "Derek"])
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1, 2})
    e.gspro.mode = "course"
    e.gspro.first_hole = 0
    e.gspro.hole_scores = {(0, 0): 5, (1, 0): 6, (2, 0): 4}   # Derek 5, Drew 6, Dan 4
    shot = _row_maker(e)
    first = shot(1, "Dan", 2, outcome="holed", club="PT")
    e._fire_rows[1] = (*e._fire_rows[1][:2], None, None)     # as recorded: Dan had no slot yet
    e._scramble_pairs = {frozenset({0, 1})}                   # teams read off the log under the guess
    e._sync_log_scores(e.round)
    assert e._gspro_idx("Dan") is None and e.round.log_scores == {}   # nobody's placed: no guessing
    shot(2, "Derek", 0)
    shot(3, "Dan", 2)                                        # Dan's second read: placed in slot 2
    assert e.round.slot_names == ["Derek", "Drew", "Dan"]
    assert e._gspro_idx("Dan") == 2 and e._gspro_idx("Derek") is None   # Derek has one read so far
    assert e._fire_rows[1][2:] == (2, 0)                     # Dan's first shot is followed from the log now
    assert first.player == "Dan"
    assert e._scramble_pairs == set()                        # re-read under the new order
    assert shot(6, None, 2).player == "Dan"                  # the reads vouch for his slot: a hidden name is his
    shot(4, "Derek", 0)
    assert e._gspro_idx("Derek") == 0 and e._gspro_idx("Drew") == 1   # the last slot is the one left
    e._sync_log_scores(e.round)                              # the booth's next poll of the log
    assert e.round.log_scores == {"Dan": {1: 4}, "Drew": {1: 6}, "Derek": {1: 5}}
    shot(5, "Dan", 0)                                        # one stray read doesn't move anyone
    assert e.round.slot_names == ["Derek", "Drew", "Dan"]


def test_a_player_is_not_placed_in_the_slot_left_when_the_log_has_slots_the_order_lacks(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Carol"])
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 2})                      # GSPro's slot 1 is someone the round doesn't have
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)
    assert e._gspro_idx("Alice") == 0 and e._gspro_idx("Carol") is None
    shot(3, "Carol", 2)
    shot(4, "Carol", 2)
    assert e.round.slot_names == ["Alice", None, "Carol"] and e._gspro_idx("Carol") == 2


def test_two_players_read_into_one_slot_place_neither(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    for fire, who in enumerate(["Alice", "Alice", "Bob", "Bob"], 1):
        shot(fire, who, 0)                                   # one of them is misread: no telling which
    assert e._gspro_idx("Alice") is None and e._gspro_idx("Bob") is None
    assert shot(5, None, 0).player == "unknown"


def test_scores_read_under_a_placement_the_reads_take_back_are_dropped(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])             # GSPro really has Bob in slot 0
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    e.gspro.first_hole = 0
    e.gspro.hole_scores = {(0, 0): 4, (1, 0): 5}
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)                                      # misreads: Alice placed in 0, Bob in the slot left
    e._sync_log_scores(e.round)
    assert e.round.log_scores == {"Alice": {1: 4}, "Bob": {1: 5}}
    shot(3, "Bob", 0)
    shot(4, "Bob", 0)                                        # the reads now conflict: nobody's placed
    assert e.round.log_scores == {}


def test_a_slot_the_log_shows_later_unplaces_the_player_left_for_the_last_slot(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    e.gspro.first_hole = 0
    e.gspro.hole_scores = {(0, 0): 4, (1, 0): 5}
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)
    e._sync_log_scores(e.round)
    assert e.round.log_scores == {"Alice": {1: 4}, "Bob": {1: 5}}   # Bob by elimination
    e.gspro.players_seen.add(2)                              # a third slot: slot 1 needn't be Bob's
    e._sync_log_scores(e.round)
    assert e.round.log_scores == {"Alice": {1: 4}}


def test_a_pick_up_follows_its_shot_when_the_reads_change_whose_slot_it_was(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])             # the guess; GSPro has Bob in slot 0
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)                                      # misreads place Alice in slot 0
    rec = shot(3, None, 0)
    assert rec.player == "Alice"
    rec.hole_seq = 1
    bob = shot(4, None, 1)                                   # Bob's, by the slot left
    assert bob.player == "Bob"
    bob.hole_seq = 1
    e.gspro.pickups.append((0, 0))
    e._apply_log_corrections()
    assert e.round.picked_up == {("Alice", 1)}
    for fire in range(5, 11):
        shot(fire, "Alice", 1, hole=1)                       # the reads now say slot 1 is Alice's
    assert e.round.slot_names == ["Bob", "Alice"]
    e._apply_log_corrections()
    assert (rec.player, bob.player) == ("Bob", "Alice")      # the two swap: the pick-up stays with slot 0
    assert e.round.picked_up == {("Bob", 1)}


@pytest.mark.parametrize("both", [False, True])
def test_a_pick_up_stays_with_its_shot_when_a_swap_is_learned_over_two_polls(tmp_path, both):
    e = _guest_round(tmp_path, ["Alice", "Bob"])             # the guess; GSPro has Bob in slot 0
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)                                      # misreads place Alice in slot 0, Bob in 1
    a, b = shot(3, None, 0), shot(4, None, 1)
    a.hole_seq = b.hole_seq = 1
    e.gspro.pickups.append((1, 0))                           # slot 1 picked up (and slot 0, `both`)
    if both:
        e.gspro.pickups.append((0, 0))
    e._apply_log_corrections()
    want = {("Alice", 1), ("Bob", 1)} if both else {("Alice", 1)}
    assert e.round.picked_up == ({("Alice", 1), ("Bob", 1)} if both else {("Bob", 1)})
    e.gspro.players_seen.add(2)                              # a third slot: Bob's no longer placed by elimination
    e._sync_log_scores(e.round)
    for fire in range(5, 11):
        shot(fire, "Alice", 1, hole=1)                       # slot 1 is Alice's
    e._sync_log_scores(e.round)
    assert b.player == "Alice" and e.round.picked_up == {("Alice", 1)}   # a's still Alice's, too
    shot(11, "Bob", 0, hole=1)
    shot(12, "Bob", 0, hole=1)                               # a poll later, slot 0 is Bob's
    e._sync_log_scores(e.round)
    assert a.player == "Bob" and e.round.picked_up == want


def test_a_re_map_renames_a_log_named_shot_however_long_ago_it_was(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])             # the guess; GSPro has Bob in slot 0
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)                                      # misreads place Alice in slot 0
    rec = shot(3, None, 0)
    assert rec.player == "Alice"
    e._forget_fires(30)                                      # long after shot 3, the booth has let its row go
    for fire in range(70, 76):                               # when the reads come round to slot 1 being Alice's
        shot(fire, "Alice", 1, hole=1)
    assert e.store.db.execute("SELECT player FROM shots WHERE id = 3").fetchone()[0] == "Bob"
    e._apply_log_corrections()
    assert rec.player == "Bob"


def test_a_pick_up_waits_for_the_screen_named_shot_it_ends_to_be_placed(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0).hole_seq = 1
    e._fire_rows[1] = (*e._fire_rows[1][:2], None, None)     # as recorded: Alice had no slot yet
    e.gspro.pickups.append((0, 0))                           # and she picked up after it
    e._apply_log_corrections()
    shot(2, "Alice", 0, hole=1)                              # next hole: her second read places her
    e._apply_log_corrections()
    assert e.round.picked_up == {("Alice", 1)}


def test_a_scramble_pick_follows_its_shot_when_the_reads_change_whose_slot_it_was(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])             # the guess; GSPro has Bob in slot 0
    e.round.format = "scramble"
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)                                      # misreads place Alice in slot 0
    rec = shot(3, None, 0)
    assert rec.player == "Alice"
    e.gspro.pick_gimmes.append((0, 0))                       # GSPro picked it (a chip) inside the circle
    e._apply_log_corrections()
    gimmes = "SELECT COUNT(*) FROM shots WHERE outcome = 'gimme'"
    assert rec.outcome == "conceded" and e.store.db.execute(gimmes).fetchone()[0] == 1
    for fire in range(4, 10):
        shot(fire, "Alice", 1, hole=1)
    shot(10, "Bob", 0, hole=1)
    shot(11, "Bob", 0, hole=1)                               # the reads now say slot 0 is Bob's
    e._apply_log_corrections()
    assert rec.player == "Bob" and rec.outcome == "conceded"
    assert e.store.db.execute("SELECT player FROM shots WHERE outcome = 'gimme'").fetchall()[0][0] == "Bob"


def test_swapped_players_conceded_putts_each_follow_their_own_shot(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])             # the guess; GSPro has Bob in slot 0
    e.round.format = "scramble"
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)                                      # misreads place Alice in slot 0, Bob in 1
    a, b = shot(3, None, 0), shot(4, None, 1)
    e.gspro.pick_gimmes.extend([(0, 0), (1, 0)])             # both picked inside the circle
    e._apply_log_corrections()
    gimmes = "SELECT player FROM shots WHERE outcome = 'gimme' ORDER BY id"
    assert [x[0] for x in e.store.db.execute(gimmes)] == ["Alice", "Bob"]
    for fire in range(5, 11):
        shot(fire, "Alice", 1, hole=1)                       # the reads now say slot 1 is Alice's
    assert (a.player, b.player) == ("Bob", "Alice")
    assert [x[0] for x in e.store.db.execute(gimmes)] == ["Bob", "Alice"]


def test_a_screen_named_shot_followed_on_the_wrong_slot_is_graded_again_on_its_own(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])             # the guess; GSPro has Bob in slot 0
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)                                      # misreads place Alice in slot 0
    putt = shot(3, "Alice", 1, club="PT")
    sid = e._fire_rows[3][0]
    e._fire_rows[3] = (sid, putt, 0, 0)                      # as recorded: followed on her guessed slot, 0
    e._record_result(sid, "missed", "[test]", putt=True, rec=putt)   # Bob's next putt: "missed"
    e.gspro._fire_info[3]["holed"] = True                    # her own line: she holed it
    old = shot(4, "Alice", 1, club="PT")
    e._fire_rows[4] = (e._fire_rows[4][0], old, 0, 0)
    del e.gspro._fire_info[4]                                # GSPro's log has let this one's line go
    for fire in range(5, 10):
        shot(fire, "Alice", 1, hole=1)                       # the reads now say slot 1 is Alice's
    assert e.round.slot_names == ["Bob", "Alice"]
    e._apply_log_corrections()
    assert putt.outcome == "holed" and e._fire_rows[3][2:] == (1, 0)
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "holed"
    assert e._fire_rows[4][2:] == (1, 0)                     # followed on her slot, as its line was owned


def test_a_screen_named_shot_on_its_own_log_line_keeps_its_result_through_a_re_map(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    putt = shot(1, "Alice", 0, club="PT")
    sid = e._fire_rows[1][0]
    e._record_result(sid, "holed", "[test]", putt=True, rec=putt)
    shot(2, "Alice", 0)                                      # Alice placed in slot 0
    for fire in range(35, 37):
        shot(fire, "Bob", 0, hole=1)                         # misreads: the reads conflict, nobody's placed
    for fire in range(37, 45):
        shot(fire, "Alice", 0, hole=1)                       # and settle back on Alice
    e._apply_log_corrections()
    assert putt.outcome == "holed"
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "holed"


def test_a_scramble_pick_a_re_map_voids_is_given_again(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])             # the guess; GSPro has Bob in slot 0
    e.round.format = "scramble"
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    shot(1, "Alice", 0)
    shot(2, "Alice", 0)                                      # misreads place Alice in slot 0
    chip = shot(3, "Alice", 1)
    e._fire_rows[3] = (e._fire_rows[3][0], chip, 0, 0)       # as recorded: followed on her guessed slot, 0
    e.gspro.pick_gimmes.append((0, 0))                       # slot 0 picked inside the circle
    e._apply_log_corrections()
    gimmes = "SELECT COUNT(*) FROM shots WHERE outcome = 'gimme'"
    assert chip.outcome == "conceded" and e.store.db.execute(gimmes).fetchone()[0] == 1
    for fire in range(4, 10):
        shot(fire, "Alice", 1, hole=1)                       # the reads now say slot 1 is Alice's
    e._apply_log_corrections()
    assert chip.outcome is None                              # not slot 0's shot after all
    assert e.store.db.execute(gimmes).fetchone()[0] == 1     # the pick goes to slot 0's own shot


def test_a_shot_no_one_else_could_have_hit_is_the_last_player_on_the_holes(tmp_path):
    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    early = shot(1, None, 1, hole=0)
    shot(2, "Kroll", 0, hole=0, outcome="holed", club="PT")
    assert early.player == "unknown"                         # Kroll was still out when it was hit
    assert shot(3, None, 1, hole=0).player == "Barrows"      # Kroll had holed out: it's Barrows's
    assert e.round.log_agree[(1, "Barrows")] == 1            # and it vouches for the slot


def test_a_shot_given_to_the_only_player_goes_back_when_gspros_log_has_someone_else_hit_it(tmp_path):
    from commentator.state import ShotRecord

    e = _guest_round(tmp_path, ["Alice"])
    e.cfg.source.gspro_log_truth = True
    e.gspro.players_seen.add(0)
    e.gspro.mode = "course"
    rec = ShotRecord("Alice", Shot(club="7I"), "hole 1 par 4", Hud(), [], round_id=e.round.id)   # no lie read
    sid = e.store.record_shot(player="Alice", hole="hole 1 par 4", shot=Shot(club="7I"), before=Hud(),
                              after=Hud(lie="rough"), tags=[], carry_game_yards=None, total_yards=None,
                              offline_yards=None, course="X", attributed=True)
    e._fire_rows[1] = (sid, rec, None, None)
    e._row_source[1] = "the round's only player"
    e._record_result(sid, "conceded", "[watch on Alice's line]", putt=False, rec=rec)
    e.store.set_shot_result(sid, finish_yards=1.3)            # where Alice's ball stopped
    assert e.store.finish_of(sid) == ("green", 1.3)
    e._owners_due.add(1)
    e.gspro._fire_info[1] = {"player": 1, "hole": 0}         # a second player, not on screen yet
    e.gspro.players_seen.add(1)
    e.gspro.fires = 1
    e._apply_log_corrections()
    assert rec.player == "unknown" and rec.outcome is None and 1 in e._unnamed
    rows = e.store.db.execute("SELECT player, outcome, lie_after, finish_yards FROM shots ORDER BY id").fetchall()
    assert [tuple(x) for x in rows] == [("unknown", None, "rough", None)]   # the gimme and its finish are gone
    assert e._fire_rows[1][2:] == (None, None)                # nor is it slot 1's for a pickup to find
    assert rec.hud.lie is None
    e._record_result(sid, "holed", "[watch on Alice's line]", putt=False, rec=rec)
    assert rec.outcome is None                                 # and that watch can't grade it again


def test_a_hole_picked_up_before_the_round_ended_isnt_a_gimme_after(tmp_path):
    from commentator.state import ShotRecord

    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    rec = ShotRecord("Barrows", Shot(club="7I"), "hole 1 par 4", Hud(), [], round_id=e.round.id)
    sid = e.store.record_shot(player="Barrows", hole="hole 1 par 4", shot=Shot(club="7I"), before=Hud(),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=None,
                              offline_yards=None, course="X", attributed=True)
    e._fire_rows[1] = (sid, rec, 1, 0)
    e._outcomes_due.add(1)
    e.gspro._fire_info[1] = {"player": 1, "hole": 0}
    e.gspro.fires = 1
    e.gspro.mode = "menu"                                    # GSPro ended the round and reset its own
    e.gspro.last_hole_scores = {(1, 0): 8}
    e.gspro.last_picked = {(1, 0)}
    e._settle_outcomes()
    assert rec.outcome is None


def test_a_shamble_players_last_shot_named_after_the_fact_is_conceded(tmp_path):
    from commentator.state import ShotRecord

    e = _guest_round(tmp_path, ["Kroll", "Barrows"])
    e.cfg.source.gspro_log_truth = True
    e.round.no_scramble = True                               # a shamble, off the setup screen
    e.gspro.team_scores = True                               # GSPro copied the drive picked
    e.gspro.mode = "course"
    rec = ShotRecord("Barrows", Shot(club="PT"), "hole 1 par 4", Hud(), [], round_id=e.round.id)
    sid = e.store.record_shot(player="Barrows", hole="hole 1 par 4", shot=Shot(club="PT"), before=Hud(),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=None,
                              offline_yards=None, course="X", attributed=True)
    e._fire_rows[1] = (sid, rec, 1, 0)
    e._outcomes_due.add(1)
    e.gspro._fire_info[1] = {"player": 1, "hole": 0}
    e.gspro.fires = 1
    e.gspro.hole_scores[(1, 0)] = 5
    e._settle_outcomes()
    assert rec.outcome == "conceded"


def test_a_holes_strokes_on_gspros_log_place_the_shots_no_name_was_read_for(tmp_path):
    e = _guest_round(tmp_path, ["Kroll", "Barrows", "Lee"])
    e.cfg.source.gspro_log_truth = True
    e.gspro.players_seen.update({0, 1, 2})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    a, b = shot(1, None, 1), shot(2, None, 1)
    shot(3, "Kroll", 0)
    shot(4, "Barrows", 1)
    shot(5, "Kroll", 0, outcome="conceded", club="PT")
    shot(6, "Lee", 2, outcome="holed")
    assert (a.player, b.player) == ("unknown", "unknown")    # the log's slot 2 isn't known: no one's left over
    e.gspro.hole_scores.update({(0, 0): 3, (1, 0): 6, (2, 0): 1})   # Kroll: 2 and the gimme
    e._apply_log_corrections()
    assert (a.player, b.player) == ("unknown", "unknown")    # Barrows 3 short of 6 with 2 unnamed: not theirs
    e.gspro._penalties[(1, 0)] = 2                           # two were penalty strokes: the rest are the
    e._apply_log_corrections()                               # 2 unnamed, Barrows's 1 and the gimme to come
    assert (a.player, b.player) == ("Barrows", "Barrows")
    rows = e.store.db.execute("SELECT player FROM shots WHERE id IN (1, 2)").fetchall()
    assert [r[0] for r in rows] == ["Barrows", "Barrows"]


def test_the_setup_read_is_used_when_its_load_screen_was_misread(tmp_path):
    import time

    e = _engine(tmp_path)
    e._setup_seen = ("3s Greenville", ["Kroll", "Barrows"], ["Kroll", "Barrows"], time.monotonic())
    assert e._with_setup_players(["Kroll"], "Pebble Beach") == (["Kroll"], None)   # another course
    assert e._setup_seen is None
    e._setup_seen = ("3s Greenville", ["Kroll", "Barrows"], ["Kroll", "Barrows"], time.monotonic())
    assert e._with_setup_players(["Kroll"], "3s Greenville") == (["Kroll", "Barrows"], ["Kroll", "Barrows"])


def test_round_end_keeps_the_end_of_gspros_log(tmp_path, monkeypatch):
    import commentator.engine as engine_mod

    e = _engine(tmp_path)
    e.cfg.log_dir = str(tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    src = tmp_path / "output_log.txt"
    src.write_bytes(b"old\n" * 10 + b"Shot Fired\n")
    e.cfg.source.gspro_log = str(src)
    patch_engine(monkeypatch, "GSPRO_LOG_KEEP_BYTES", 11)
    for i in range(7):
        (tmp_path / "logs" / f"gspro-2026-01-0{i + 1}-120000.log").write_text("x")
    e._keep_gspro_log()
    kept = sorted(p.name for p in (tmp_path / "logs").glob("gspro-*.log"))
    assert len(kept) == engine_mod.KEEP_GSPRO_LOGS and kept[0] == "gspro-2026-01-04-120000.log"
    assert (tmp_path / "logs" / kept[-1]).read_bytes() == b"Shot Fired\n"


def test_lead_change_facts_call_a_new_leader_a_tie_and_a_comeback():
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="X", scheduled_format=None, holes=5,
              is_league=False)
    r.set_log_scores("MikeD", {1: 7, 2: 4, 3: 3, 4: 3})
    r.set_log_scores("Sarah", {1: 4, 2: 4, 3: 4, 4: 5})
    assert r.lead_change_facts(3) == []          # Sarah still leads
    assert r.standing_fact(3) == "On the card after 3 holes: Sarah leads by 2 shots; Mike is 2 back."
    assert r.standing_fact(4) == "On the card after 4 holes: Mike and Sarah are tied for the lead."
    assert r.standing_fact(5) is None            # Mike's 5 isn't on the card yet
    assert r.lead_change_facts(4) == ["Tied for the lead on the card after 4 holes: Mike and Sarah. "
                                      "Before this hole Sarah led alone."]
    # A wrap branch built while Mike putts on 5, with Sarah already in with a 5.
    r.set_log_scores("Sarah", {1: 4, 2: 4, 3: 4, 4: 5, 5: 5})
    assert r.lead_change_facts(5, (r.side_for("Mike").key, 5, 3)) == [
        "Lead change on the card with this hole: Mike now leads outright, by 2 shots, after 5 holes. "
        "Before this hole Mike and Sarah were tied for the lead.",
        "Comeback: Mike was 3 shots off the lead earlier in this round."]
    assert r.lead_change_facts(5) == []          # Mike's 5 isn't on the card yet


def test_lead_change_facts_race_the_teams_in_a_scramble():
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah", "Josh", "Corey"], course="X",
              scheduled_format=None, holes=3, is_league=False)
    r.play_scramble([["MikeD", "Sarah"], ["Josh", "Corey"]])
    r.set_log_scores("MikeD", {1: 4, 2: 5})
    r.set_log_scores("Josh", {1: 5, 2: 3})
    assert r.lead_change_facts(2) == [
        "Lead change on the card with this hole: Josh & Corey now leads outright, by 1 shot, after 2 holes. "
        "Before this hole MikeD & Sarah led alone."]


def test_lead_change_facts_count_a_blow_up_hole_at_the_leagues_cap():
    r = Round(league=LEAGUE, gspro_players=["MikeD", "Sarah"], course="X", scheduled_format=None, holes=3,
              is_league=False)
    r.par = {1: 4, 2: 4, 3: 4}
    r.week_card = {"handicap": {"max_hole_score": {"amountOverPar": 2, "isGross": True}}}
    r.set_log_scores("MikeD", {1: 3, 2: 10})     # the 10 counts as a 6
    r.set_log_scores("Sarah", {1: 4, 2: 8})      # ...and the 8
    assert r.lead_change_facts(2) == []          # Mike still leads by one


def test_the_round_status_counts_the_sign_off_and_a_new_round_at_once(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from commentator import engine as engine_mod

    patch_engine(monkeypatch, "ROUND_STATUS_CHECK_S", 0.01)
    signing = asyncio.Event()
    done = asyncio.Event()

    async def handle(event):
        app.round.ended = True
        signing.set()
        await done.wait()          # composing the sign-off: nothing in the speech queue yet

    app = SimpleNamespace(round=None, speech=SimpleNamespace(is_idle=lambda: True), _round_handling=0, _live_stop_task=None,
                          cfg=SimpleNamespace(log_dir=str(tmp_path)), _handle_round_end=handle, live_mirror=None,
                          _struck_at=0.0)
    app._in_round = lambda: Engine._in_round(app)
    path = tmp_path / engine_mod.ROUND_STATUS

    async def status(want):
        for _ in range(500):   # up to 5 s: a busy test run is slow to schedule the loop
            if path.exists() and json.loads(path.read_text())["round"] is want:
                return True
            await asyncio.sleep(0.01)
        return False

    async def go():
        loop = asyncio.create_task(Engine._round_status_loop(app))
        assert await status(False)
        app.round = SimpleNamespace(ended=False)       # a round starts: written well before the 5 s rewrite
        assert await status(True)
        end = asyncio.create_task(Engine.handle_round_end(app, None))
        await signing.wait()
        await asyncio.sleep(0.05)
        assert await status(True)                      # ended, but still signing off
        done.set()
        await end
        assert await status(False)
        loop.cancel()
    asyncio.run(go())


async def test_a_setup_misread_who_never_plays_the_first_hole_leaves_the_round(tmp_path):
    from commentator.models import HoleChangeEvent
    from commentator.state import ShotRecord

    # As seen live: the setup read a phantom "KY" into slot 2. Brian and Jay play hole 1; GSPro's log
    # never has slot 2 up. After hole 1 KY's out, and the others keep their GSPro slots.
    e = _guest_round(tmp_path, ["Brian", "Jay", "KY"])
    e.cfg.source.gspro_log_truth = True
    e.state.current_hole, e.current_course = "Hole 1 Par 4", "Pebble Beach"
    e.gspro.players_seen.update({0, 1})
    e._pending_finish[2], e._pending_finish[0] = "KY's", "Brian's"
    e.state.shots = [ShotRecord(g, Shot(club="DR"), "hole 1 par 4", Hud(), [], round_id=e.round.id)
                     for g in ("Brian", "Jay")]
    await e.handle_hole_change(HoleChangeEvent(previous="Hole 1 Par 4", current="Hole 2 Par 4", course="Pebble Beach"))
    assert list(e.round.roster) == ["Brian", "Jay"]
    assert e.round.slot_names == ["Brian", "Jay", None] and e._gspro_idx("Jay") == 1
    assert e._pending_finish == {0: "Brian's"}
    assert e.round.complete() is False   # waits on Brian and Jay alone now

    # Not someone whose slot GSPro had up, though: they're just quiet.
    e = _guest_round(tmp_path / "b", ["Brian", "Jay", "KY"])
    e.cfg.source.gspro_log_truth = True
    e.state.current_hole, e.current_course = "Hole 1 Par 4", "Pebble Beach"
    e.gspro.players_seen.update({0, 1, 2})
    e.state.shots = [ShotRecord("Brian", Shot(club="DR"), "hole 1 par 4", Hud(), [], round_id=e.round.id)]
    await e.handle_hole_change(HoleChangeEvent(previous="Hole 1 Par 4", current="Hole 2 Par 4", course="Pebble Beach"))
    assert list(e.round.roster) == ["Brian", "Jay", "KY"]

    # A league player's shots go by their league name (Mike), not their GSPro one (MikeD): still played.
    e = _engine(tmp_path / "c")
    e.round = Round(league=LEAGUE, gspro_players=["MikeD", "Guesty"], course="Pebble Beach", scheduled_format=None,
                    holes=18, start_hole=1, is_league=False)
    e.cfg.source.gspro_log_truth = False   # no log to vouch for anyone
    e.state.current_hole, e.current_course = "Hole 1 Par 4", "Pebble Beach"
    e.state.shots = [ShotRecord(g, Shot(club="DR"), "hole 1 par 4", Hud(), [], round_id=e.round.id)
                     for g in ("Mike", "Guesty")]
    await e.handle_hole_change(HoleChangeEvent(previous="Hole 1 Par 4", current="Hole 2 Par 4", course="Pebble Beach"))
    assert list(e.round.roster) == ["MikeD", "Guesty"]


async def test_a_chip_off_the_green_gets_a_fun_call_not_a_putt(tmp_path):
    # Old Head 7, 2026-11-12: a lob wedge chipped from 45 feet on the green was called "that long first
    # putt", and as a routine shot it might not have been called at all.
    from commentator.models import Shot, ShotEvent

    e = _engine(tmp_path)
    e.cfg.commentary.closer = e.cfg.commentary.opener = False
    e.cfg.commentary.routine_comment_rate = 0.0
    e.cfg.commentary.min_seconds_between_comments = 0
    e.state.current_hole = "Hole 7, par 3, 160 yards"
    green = Hud(player_text="MikeD 2nd Shot 2 45 FT", shot_number=2, to_pin="45 feet 11 inches", lie="green")
    await e.handle_shot(ShotEvent(shot=Shot(club="LW", carry=8.9), hud_hint=green, impact_hud_hint=green))
    shot_prompt = next(p for p in e.live_llm.prompts if "chipped off the putting surface" in p)
    assert "lob wedge" in shot_prompt and "never a putt" in shot_prompt

    putt = Hud(player_text="MikeD 3rd Shot 3 7 FT", shot_number=3, to_pin="7 feet", lie="green")
    e.live_llm.prompts.clear()
    await e.handle_shot(ShotEvent(shot=Shot(club="PT"), hud_hint=putt, impact_hud_hint=putt))
    assert not any("chipped off the putting surface" in p for p in e.live_llm.prompts)


def test_closing_facts_call_back_a_chip_off_the_green():
    from commentator.models import Shot
    from commentator.state import ShotRecord

    r = Round(league=LEAGUE, gspro_players=["MikeD"], course="Pebble Beach", scheduled_format=None)
    r.holes, r.start_hole, r.start_hole_assumed = 9, 1, False

    def rec(club, lie, to_pin, mulligan=False):
        return ShotRecord("MikeD", Shot(club=club), None, None, [], round_id=r.id, hole_seq=7, lie_before=lie,
                          to_pin_before=to_pin, mulligan=mulligan)
    records = [rec("LW", "green", "45 feet 11 inches"), rec("PT", "green", "7 feet"),
               rec("SW", "green", "300 feet", mulligan=True),
               rec("PW", "green", "967 feet 9 inches")]   # off another hole's green: not this
    facts = [f for f in r.closing_facts(records, {}) if "chipped off the green" in f]
    assert facts == ["A moment worth a callback: MikeD chipped off the green with the lob wedge instead of "
                     f"putting on {r.hole_name(7)}."]


async def test_a_quit_on_an_unplayed_tee_drops_its_hole_intro(tmp_path):
    # Old Head, 2026-11-12: quit on the tenth tee, and its intro and a weather line aired before the closer.
    from commentator.models import Line, RoundEndEvent
    from commentator.state import ShotRecord
    e = _engine(tmp_path)
    r = e._build_round(["MikeD"], "Somewhere", {"hole_count": 18}, is_league=False)
    e._start_round(r)
    r.par = {q: 4 for q in range(1, 19)}
    r.set_log_scores("MikeD", {q: 4 for q in range(1, 10)})
    drops = []
    e.speech.drop_since = drops.append

    async def fake_sign_off(rr, stats):
        pass
    e._sign_off = fake_sign_off
    r.seq = 10                                     # walked to the tenth tee
    e.speech.say([Line("pbp", "Par at the ninth.")])   # the ninth's wrap, queued before the intro
    wrapped = e.speech.exchange_mark()
    await e._tee_up("Hole 10, par 4, 400 yards")
    e.state.shots.append(ShotRecord("MikeD", Shot(club="DR"), None, None, [], round_id=r.id, hole_seq=10))
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert drops == []              # someone teed off on the tenth: it was played, its lines stay
    e.state.shots.clear()
    r.ended = False
    await e.handle_round_end(RoundEndEvent(reason="quit early in GSPro", abandoned=True))
    assert drops == [wrapped]       # only what was queued since the tenth's intro began


def test_a_rounds_stored_seats_follow_the_order_the_booth_learns(tmp_path):
    e = _engine(tmp_path)
    names = ["MikeD", "Sarah"]
    r = e._build_round(names, "Pebble Beach", {}, is_league=False)
    e._start_round(r)
    e._reconcile_slots(r, ["Sarah", "MikeD"])
    seats = dict(e.store.db.execute("SELECT name, seat FROM round_slots WHERE round_uuid = ?", (r.uuid,)).fetchall())
    assert seats == {n: r.slot_names.index(n) for n in names} and r.slot_names == ["Sarah", "MikeD"]


async def test_own_handicaps_are_worked_out_in_a_thread_without_holding_up_the_booth(tmp_path, monkeypatch):
    import asyncio
    import threading

    from commentator import engine as engine_mod
    from commentator import handicap_index
    from commentator.league import League
    from commentator.store import Store

    e = _engine_with(tmp_path, League({"teams": [{"name": "A", "players": [{"name": "Ann"}]}]}))
    e.store = Store(str(tmp_path / "season.db"))
    pars = {str(h): 4 for h in range(1, 10)}
    sid = e.store.db.execute("INSERT INTO sessions (started_at, date) VALUES (0, '2026-10-01')").lastrowid
    for i, score in enumerate((5, 5, 6, 4, 5, 6)):
        e.store.db.execute("INSERT INTO player_rounds (session_id, ended_at, player, course, scores, hole_pars)"
                           " VALUES (?, ?, 'Ann', 'Links', ?, ?)",
                           (sid, 1000.0 * (i + 1), json.dumps({h: score for h in pars}), json.dumps(pars)))
    e.store.db.commit()
    want = {"Ann": handicap_index.indexes(e.store.db)["Ann"]["index"]}
    assert want["Ann"] is not None

    go, threads = threading.Event(), []
    real = engine_mod._own_handicaps_from

    def slow(path):
        threads.append(threading.current_thread())
        assert go.wait(5)
        return real(path)

    patch_engine(monkeypatch, "_own_handicaps_from", slow)
    e._refresh_own_handicaps()
    await asyncio.sleep(0.05)
    assert e.league.own_indexes == {} and len(threads) == 1   # the booth carries on meanwhile
    e._refresh_own_handicaps()   # asked again while it runs: once more after it
    await asyncio.sleep(0.05)
    assert len(threads) == 1
    go.set()
    await e._own_handicaps_task
    assert e.league.own_indexes == want and len(threads) == 2
    assert threads[0] is not threading.current_thread() and threads[0].daemon

    e.store.db.execute("UPDATE player_rounds SET excluded = 1")   # not committed: worked out here, now
    e._refresh_own_handicaps()
    assert e.league.own_indexes == {} and len(threads) == 2
    e.store.db.rollback()

    go.clear()
    e._refresh_own_handicaps()   # a thread starts on the committed rounds...
    await asyncio.sleep(0.05)
    e.store.db.execute("UPDATE player_rounds SET excluded = 1")
    e._refresh_own_handicaps()   # ...then one worked out inline is newer: the thread's is dropped
    go.set()
    await e._own_handicaps_task
    assert e.league.own_indexes == {} and len(threads) == 3
    e.store.db.rollback()

    go.clear()
    e._refresh_own_handicaps()
    await asyncio.sleep(0.05)
    e._refresh_own_handicaps()   # a rerun waits on the running thread...
    e.store.db.execute("UPDATE player_rounds SET excluded = 1")
    e._refresh_own_handicaps()   # ...and is older than this
    go.set()
    await e._own_handicaps_task
    assert e.league.own_indexes == {} and len(threads) == 4
    e.store.db.rollback()

    e._refresh_own_handicaps()   # a thread asked for but not started yet...
    e.store.db.execute("UPDATE player_rounds SET excluded = 1")
    e._refresh_own_handicaps()   # ...is older too
    await e._own_handicaps_task
    assert e.league.own_indexes == {} and len(threads) == 4
    e.store.db.rollback()


def test_field_scoring_airs_only_on_standout_holes_and_at_most_three_a_round(tmp_path):
    import json

    from commentator.course_card import CourseCard

    e = _engine(tmp_path)
    cards = [{"1": 6, "2": 4, "3": 3, "4": 5, "5": 5, "6": 5},
             {"1": 5, "2": 4, "3": 4, "4": 5, "5": 5, "6": 5}]
    for scores in cards:
        e.store.db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, scores, is_league) "
                           "VALUES (?,?,?,?,?,?,?,1)", (e.store.session_id, 0.0, "2026-11-01", "Somewhere", "X", 9,
                                                       json.dumps(scores)))
    e.store.db.commit()
    r = e._build_round(["MikeD", "Sarah"], "Somewhere", {}, is_league=True)
    r.start_hole, r.start_hole_assumed = 1, False
    r.apply_course_card(CourseCard(name="Somewhere", par={h: 4 for h in range(1, 19)}, index={}))
    e._start_round(r)

    def field(seq, who="MikeD"):
        r.seq = seq
        return [f for f in e._hole_field_facts(who) if "league has played" in f or "of the holes" in f]

    assert field(1) == ["The league has played this hole 2 times this season, averaging 5.5 (+1.5 to par); "
                        "0 were under par.", "By the league's scores it is the hardest of the holes in this round."]
    assert field(1, "Sarah") == [] and len(field(1)) == 2   # a partner doesn't repeat it; a rebuild keeps it
    assert field(2) == []                                    # plays to par: nothing to say
    assert "easiest of the holes" in field(3)[-1]
    assert field(4) and field(5) == [] and field(6) == []    # +1.0 holes, but three is the cap


def test_field_scoring_reads_a_hole_whose_par_is_learned_during_play(tmp_path):
    import json

    e = _engine(tmp_path)
    for _ in range(2):
        e.store.db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, scores, is_league) "
                           "VALUES (?,?,?,?,?,?,?,1)", (e.store.session_id, 0.0, "2026-11-01", "Somewhere", "X", 9,
                                                       json.dumps({"1": 4, "2": 6})))
    e.store.db.commit()
    r = e._build_round(["MikeD"], "Somewhere", {}, is_league=True)
    r.start_hole, r.start_hole_assumed, r.par = 1, False, {1: 4}
    e._start_round(r)
    r.seq = 1
    e._hole_field_facts("MikeD")
    r.seq, r.par[2] = 2, 4
    assert any("+2.0 to par" in f for f in e._hole_field_facts("MikeD"))


def test_field_scoring_treats_equal_averages_as_a_tie(tmp_path):
    import json

    from commentator.course_card import CourseCard

    e = _engine(tmp_path)
    for scores in ({"1": 3, "2": 4, "3": 5}, {"1": 3, "2": 4, "3": 5}, {"1": 4, "2": 5, "3": 6}):
        e.store.db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, scores, is_league) "
                           "VALUES (?,?,?,?,?,?,?,1)", (e.store.session_id, 0.0, "2026-11-01", "Somewhere", "X", 9,
                                                       json.dumps(scores)))
    e.store.db.commit()
    r = e._build_round(["MikeD"], "Somewhere", {}, is_league=True)
    r.start_hole, r.start_hole_assumed = 1, False
    r.apply_course_card(CourseCard(name="Somewhere", par={1: 3, 2: 4, 3: 5} | {h: 4 for h in range(4, 19)}, index={}))
    e._start_round(r)
    for seq in (1, 2, 3):   # each plays exactly +1/3: no hardest, no easiest
        r.seq = seq
        assert not any("league has played" in f for f in e._hole_field_facts("MikeD"))


def test_round_end_keeps_gspros_round_file_and_only_warns_when_it_cant(tmp_path, caplog, monkeypatch):
    import logging
    import time

    e = _engine(tmp_path)
    e.cfg.log_dir = str(tmp_path / "logs")
    (tmp_path / "currentRound.dat").write_text('[{"PlayerName": "MikeD"}]', encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))   # the config's "~" is the user's folder
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    e.cfg.source.gspro_log = "~/Player.log"
    # The tee read "M1keD": still Mike, whose GSPro name the file has.
    r = Round(league=LEAGUE, gspro_players=["M1keD"], course="Pebble", scheduled_format=None, is_league=False)
    e._keep_round_file(r, time.time() - 5, e._round_file_names(r), [])
    assert [p.name.endswith("-Pebble.dat") for p in (tmp_path / "logs" / "round-files").iterdir()] == [True]

    (tmp_path / "blocked").write_text("a file where the folder would go")
    e.cfg.log_dir = str(tmp_path / "blocked")
    with caplog.at_level(logging.WARNING):
        e._keep_round_file(r, time.time() - 5, ["MikeD"], [])
    assert "Keeping a copy of GSPro's round file failed" in caplog.text


def test_gspros_wrong_hole_correction_is_noted_in_the_booth_log_once(tmp_path, caplog):
    import logging

    e = _engine(tmp_path)
    e.gspro.wrong_holes.append((0, 4))
    with caplog.at_level(logging.WARNING):
        e._apply_log_corrections()
        e._apply_log_corrections()
    assert caplog.text.count("GSPro scored a shot by player 0 (unnamed) on the wrong hole and corrected it on hole 5") == 1


async def test_gspros_log_scores_stand_in_for_the_scorecards_ocr(tmp_path):
    from commentator.models import ScorecardEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    r = e.round
    e.cfg.commentary.segments_on_hole_change = True
    e.current_par, r.par[1] = 4, 4
    e.state.current_hole = "par 4, 400 yards"
    e._follower = type("F", (), {"primed": True})()
    e.gspro.version = "4.1.9"
    r.par = {s: 4 for s in range(1, r.holes + 1)}
    assert not e._log_scores_cover(r)        # no stroke index yet: the card's is the handicap order
    r.index = {s: s for s in range(1, r.holes + 1)}
    r.log_scores = {"Kroll": {1: 4}, "Barrows": {1: 5}}
    assert e._log_scores_cover(r)            # every player in a slot: the card has nothing to add
    e._follower = None
    assert not e._log_scores_cover(r)        # no log being read: only the card has the scores
    e._follower = type("F", (), {"primed": True})()
    r.log_scores = {"Kroll": {1: 4}}
    assert not e._log_scores_cover(r)        # Barrows' score on the hole just played never reached the log
    r.log_scores = {"Kroll": {1: 4}, "Barrows": {1: 5}}
    e.gspro.players_seen.add(2)
    assert not e._log_scores_cover(r)        # someone the round doesn't have: the card admits them
    e.gspro.players_seen.discard(2)
    r.log_scores = {}
    calls = []
    e._kick_wrap_branches = lambda side_key, scores, other, *pinned: calls.append((side_key, scores, other, *pinned))
    e.gspro.hole_scores = {(0, 0): 4}        # Kroll holes out on the first hole: one side still to putt
    e._sync_log_scores(r)
    e._note_log_scores(r)
    queued = _queued(e)
    assert [type(q) for q in queued] == [ScorecardEvent] and queued[0].card is None
    e._note_log_scores(r)
    assert _queued(e) == []                  # once per score posted
    await e.handle_scorecard(queued[0])
    barrows = next(s for s in r.sides if "Barrows" in s.gspro)
    assert calls and calls[-1][0] == barrows.key and any("made 4" in f for f in calls[-1][2])


async def test_a_putt_from_a_slot_the_booth_cant_name_takes_its_result_from_the_logs_score_line(tmp_path):
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.round.slot_names, e.round.slot_guess = ["Kroll", "Barrows"], True   # a guess nobody's read has placed
    c = e.cfg.commentary
    c.hole_result_window_seconds = c.lag_result_window_seconds = 0.3
    e.commentary_on = False
    banner = []

    async def no_banner(*a, **k):
        banner.append(a)
        return None
    watched = []

    async def from_the_log(idx, *a, **k):
        watched.append((idx, k.get("fire")))
        return "holed"
    e._hole_result, e._wait_putt_result = no_banner, from_the_log
    e.screen = object()
    e.gspro._fire_info[1] = {"player": 1, "hole": 0}   # the log's score line for the stroke credits slot 1
    hud = _tee("Barrows", shot=3)
    await e.handle_shot(ShotEvent(shot=Shot(club="PT", carry=5.0), hud_hint=hud, impact_hud_hint=hud))
    assert e._gspro_idx("Barrows") is None and watched == [(1, 1)]
    assert [tuple(x) for x in e.store.db.execute("SELECT outcome FROM shots")] == [("holed",)]
    assert e.last_hole_result is None       # GSPro's log said it: not the banner (watched for meanwhile)


async def test_a_miss_from_a_slot_the_booth_cant_name_that_isnt_a_putt_any_more_grades_no_call(tmp_path):
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.round.slot_names, e.round.slot_guess = ["Kroll", "Barrows"], True
    c = e.cfg.commentary
    c.hole_result_window_seconds = c.lag_result_window_seconds = 0.3
    e.commentary_on = False

    async def no_banner(*a, **k):
        return None

    async def missed(*a, **k):
        return "missed"
    e._hole_result, e._wait_putt_result = no_banner, missed
    e._record_result = lambda *a, **k: False   # (GSPro's round file has made it a full shot meanwhile)
    e.screen = object()
    e.gspro._fire_info[1] = {"player": 1, "hole": 0}
    e._pending_prediction["Barrows"] = ("Al", False, e.state.current_hole)
    hud = _tee("Barrows", shot=3)
    await e.handle_shot(ShotEvent(shot=Shot(club="PT", carry=5.0), hud_hint=hud, impact_hud_hint=hud))
    assert e.store.db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0


async def test_a_putt_the_log_never_credits_keeps_the_banner_shown_while_waiting_on_the_log(tmp_path):
    import asyncio
    import time
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.round.slot_names, e.round.slot_guess = ["Kroll", "Barrows"], True
    c = e.cfg.commentary
    c.hole_result_window_seconds = c.lag_result_window_seconds = 0.3
    e.commentary_on = False
    start = time.monotonic()

    async def banner_now(*a, **k):   # up only briefly, right after the putt
        return "Birdie" if time.monotonic() - start < 0.2 else None

    async def no_credit(*a, **k):    # the log's wait for the stroke's credit runs out
        await asyncio.sleep(0.3)
        return None
    e._hole_result, e._log_shooter = banner_now, no_credit
    hud = _tee("Barrows", shot=3)

    class Screen:   # (the screen read: the HUD as it was)
        last_read_seconds = 0.0

        async def read_hud_async(self, parts=None, **k):
            return hud
    e.screen = Screen()
    start = time.monotonic()
    await e.handle_shot(ShotEvent(shot=Shot(club="PT", carry=5.0), hud_hint=None, impact_hud_hint=hud))
    assert e.last_hole_result == "Birdie"


async def test_a_long_putt_still_rolling_past_the_banner_gets_its_end_from_gspros_round_file(tmp_path):
    # Alternate shot: the log can't name the slot, and a 79-footer is still rolling when the banner's window
    # and the file's first look are over. With a screen to read too, GSPro's round file still settles it.
    import asyncio
    import time
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.round.slot_names, e.round.slot_guess = ["Kroll", "Barrows"], True
    c = e.cfg.commentary
    c.hole_result_window_seconds = c.lag_result_window_seconds = 0.1
    e.commentary_on = False

    async def nothing(*a, **k):
        return None
    late = []

    async def late_file_end(shot_id, tag, rec, player, *a, putt=False):
        late.append((shot_id, player, putt))
    e._hole_result = e._log_shooter = e._file_hole_end = nothing
    e._late_file_end, e._file_live = late_file_end, lambda: True
    hud = _tee("Barrows", shot=4)

    class Screen:
        last_read_seconds = 0.0

        async def read_hud_async(self, parts=None, **k):
            return hud
    e.screen = Screen()
    fired = time.time() - 5   # (fed from GSPro's files once the ball stopped)
    await e.handle_shot(ShotEvent(shot=Shot(club="PT", carry=5.0, timestamp=fired), hud_hint=None,
                                  impact_hud_hint=hud))
    await asyncio.sleep(0)
    sid = e.store.db.execute("SELECT id FROM shots").fetchone()[0]
    assert late == [(sid, "Barrows", True)]
    # Counted here, not at impact: struck at its fire, so a watch on the shot before takes no stroke after.
    assert e._impact_times[e._shot_seq] < time.monotonic() - 4


async def test_gspros_club_for_a_tee_shot_comes_before_the_drive_records(tmp_path):
    # The screen read no club, GSPro's file a 3-wood: no driving record for it, and stored as the 3-wood.
    import time

    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 1, 150.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 210.0), None,
                             lie_before="tee", lie_after="fairway", club="3W")

    async def refreshed():
        return None
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: True
    e.store.season_stats = lambda p: {"longest_drive": 100.0}
    e.store.today_longest_drive = lambda p: None
    hud = _tee("Kroll", shot=1)
    await e.handle_shot(ShotEvent(shot=Shot(club=None, carry=240.0, ball_speed=150.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    rec = e.state.shots[-1]
    assert rec.shot.club == "3W" and "season_best_drive" not in rec.tags
    # Stored with the screen's none; the stroke's pin sets GSPro's 3-wood, and a release takes it back.
    sid = rec.shot_id
    assert e._file_pins == {"s1": sid}
    club = lambda: e.store.db.execute("SELECT club FROM shots WHERE id = ?", (sid,)).fetchone()[0]
    assert club() is None
    e.store.apply_round_file([track], now=time.time(), pinned=e._file_pins)
    assert club() == "3W"
    e.store._release_track(sid)
    assert club() is None


async def test_the_screens_club_stands_over_gspros(tmp_path):
    # The screen read a driver, GSPro's file (the club selected at rest) a 3-wood: the driver was hit.
    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 1, 150.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 210.0), None,
                             lie_before="tee", lie_after="fairway", club="3W")

    async def refreshed():
        return None
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: True
    hud = _tee("Kroll", shot=1)
    await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=240.0, ball_speed=150.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    assert e.state.shots[-1].shot.club == "DR"
    assert e.store.db.execute("SELECT club FROM shots").fetchone()[0] == "DR"


async def test_gspros_putter_for_a_club_the_screen_missed_is_stored_as_a_putt(tmp_path):
    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 3, 8.0, True, (0.0, 0.0, 0.0), (0.0, 0.0, 5.0), None,
                             lie_before="green", lie_after="green", club="PT")

    async def refreshed():
        return None
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: True
    hud = _tee("Kroll", shot=3)
    hud.lie = "green"
    await e.handle_shot(ShotEvent(shot=Shot(club=None, carry=5.0, ball_speed=8.0, vla=4.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    # (stored with the screen's none: the stroke's pin sets GSPro's putter)
    assert tuple(e.store.db.execute("SELECT club, is_putt FROM shots").fetchone()) == (None, 1)


async def test_a_live_club_fill_taken_back_by_a_late_hole_out_copy_leaves_the_screens_putt_call(tmp_path):
    # A chip the screen read no club for, GSPro's file (read before its hole-out copy) the putter: once
    # the copy says the hole ended on it, the file can't say, and the chip is a full shot again.
    import time
    from dataclasses import replace as _replace

    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 3, 21.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 15.0), None,
                             lie_before="fairway", lie_after="green", club="PT")

    async def refreshed():
        return None
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: True
    hud = _tee("Kroll", shot=3)
    hud.lie = "fairway"
    shot = Shot(club=None, carry=14.0, ball_speed=21.0, vla=30.0)
    assert not shot.is_putt
    await e.handle_shot(ShotEvent(shot=shot, hud_hint=hud, impact_hud_hint=hud))
    sid = e.state.shots[-1].shot_id
    row = lambda: tuple(e.store.db.execute("SELECT club, is_putt FROM shots WHERE id = ?", (sid,)).fetchone())
    assert row() == (None, 0)   # the screen's: the stroke's pin sets GSPro's
    e.store.apply_round_file([track], now=time.time(), pinned=e._file_pins)
    assert row() == ("PT", 1)
    e.store.apply_round_file([_replace(track, dropped=True)], now=time.time(), pinned=e._file_pins)
    assert row() == (None, 0)


async def test_gspros_late_putt_call_on_a_filled_club_stands_once_the_fill_is_taken_back(tmp_path):
    # GSPro's log says putter only on the second look, after the file filled the club the screen missed:
    # the putt is the log's, and stays one when a hole-out copy takes the file's club back.
    import time
    from dataclasses import replace as _replace

    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 3, 21.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 15.0), None,
                             lie_before="fairway", lie_after="fringe", club="PT")

    async def refreshed():
        return None
    looks = []

    async def read_putter(shot, *a, **k):
        looks.append(shot.club)
        if len(looks) > 1:
            shot.putter, shot.club = True, "PT"
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: True
    e._read_putter = read_putter
    hud = _tee("Kroll", shot=3)
    hud.lie = "fairway"
    await e.handle_shot(ShotEvent(shot=Shot(club=None, carry=14.0, ball_speed=21.0, vla=30.0, club_speed=6.0,
                                            path=0.0, club_measured=True), hud_hint=hud, impact_hud_hint=hud))
    assert looks == [None, "PT"]
    sid = e.state.shots[-1].shot_id
    row = lambda: tuple(e.store.db.execute("SELECT club, is_putt FROM shots WHERE id = ?", (sid,)).fetchone())
    assert row() == ("PT", 1)
    # (the putter's club fields as filtered for it: a 0 its monitor doesn't measure isn't stored)
    assert e.store.db.execute("SELECT club_path FROM shots WHERE id = ?", (sid,)).fetchone()[0] is None
    e.store.apply_round_file([track], now=time.time(), pinned=e._file_pins)
    e.store.apply_round_file([_replace(track, dropped=True)], now=time.time(), pinned=e._file_pins)
    assert row() == ("PT", 1)


@pytest.mark.parametrize("copied_by", [1, 2, 3, 4, 99])
async def test_gspros_club_isnt_filled_live_on_a_stroke_the_hole_may_yet_end_on(tmp_path, copied_by):
    # The follow found the chip at rest on the green with GSPro's putter; its hole-out copy comes in by
    # the shot's `copied_by`th look at the file again, maybe while its result is waited on, or never.
    from dataclasses import replace as _replace

    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 3, 21.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 15.0), None,
                             lie_before="fairway", lie_after="green", club="PT")

    async def refreshed():
        return None
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    looks = []

    def track_of(p, b, i, sid=None, **k):
        looks.append(sid)
        return _replace(track, dropped=True) if sid and len([s for s in looks if s]) >= copied_by else track
    e._file_track_of = track_of
    e._file_ours = lambda *a, **k: True
    hud = _tee("Kroll", shot=3)
    hud.lie = "fairway"
    await e.handle_shot(ShotEvent(shot=Shot(club=None, carry=14.0, ball_speed=21.0, vla=30.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    rec = e.state.shots[-1]
    assert (rec.shot.club, rec.shot.is_putt) == (None, False)
    assert not {"putt", "long_putt"} & set(rec.tags)
    stored = e.store.db.execute("SELECT tags FROM shots WHERE id = ?", (rec.shot_id,)).fetchone()[0]
    assert not {"putt", "long_putt"} & set(json.loads(stored))
    assert tuple(e.store.db.execute("SELECT club, is_putt FROM shots WHERE id = ?", (rec.shot_id,)).fetchone()) \
        == (None, 0)


async def test_gspros_late_putt_call_stands_when_the_filled_clubs_round_turns_out_another(tmp_path):
    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 3, 21.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 15.0), None,
                             lie_before="fairway", lie_after="fringe", club="PT")

    async def refreshed():
        return None
    looks, ours = [], []

    async def read_putter(shot, *a, **k):
        looks.append(shot.club)
        if len(looks) > 1:
            shot.putter, shot.club = True, "PT"

    def file_ours(*a, **k):
        ours.append(1)
        return len(ours) == 1
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = file_ours
    e._read_putter = read_putter
    hud = _tee("Kroll", shot=3)
    hud.lie = "fairway"
    await e.handle_shot(ShotEvent(shot=Shot(club=None, carry=14.0, ball_speed=21.0, vla=30.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    assert len(looks) == 2 and len(ours) >= 2
    rec = e.state.shots[-1]
    assert (rec.shot.club, rec.shot.is_putt) == ("PT", True)
    assert tuple(e.store.db.execute("SELECT club, is_putt FROM shots WHERE id = ?", (rec.shot_id,)).fetchone()) \
        == ("PT", 1)


@pytest.mark.parametrize("file_putt, putt, ours", [(True, True, True), (None, False, True), (True, False, False)])
async def test_gspros_putt_call_in_its_file_stands_for_a_club_and_mode_nothing_else_read(tmp_path, file_putt, putt,
                                                                                          ours):
    # A 21 mph lag on the green, no club read and no launch mode in GSPro's log: too quick for a putt on
    # speed and launch alone, but GSPro's file says it played it as one (or doesn't say), unless the
    # file turns out to be another round's by the time the shot is recorded.
    import time
    from dataclasses import replace

    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 3, 21.0, file_putt, (0.0, 0.0, 0.0), (0.0, 0.0, 15.0),
                             None, lie_before="green", lie_after="green", club="PT")

    async def refreshed():
        return None
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    checks = []
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: checks.append(1) == [] or ours or len(checks) == 1
    hud = _tee("Kroll", shot=3)
    hud.lie = "green"
    shot = Shot(club=None, carry=0.0, ball_speed=21.0, vla=0.0)
    assert not shot.is_putt
    await e.handle_shot(ShotEvent(shot=shot, hud_hint=hud, impact_hud_hint=hud))
    rec = e.state.shots[-1]
    assert (rec.shot.club, rec.shot.is_putt) == (None, putt)
    # (stored as the guess: GSPro's call is the stroke's pin's to make, and take back)
    row = lambda: tuple(e.store.db.execute("SELECT club, is_putt FROM shots WHERE id = ?", (rec.shot_id,)).fetchone())
    assert row() == (None, 0)
    if ours:
        e.store.apply_round_file([replace(track, dropped=True)], now=time.time(), pinned=e._file_pins)
        assert row() == (None, int(putt))


@pytest.mark.parametrize("by_log", [False, True])
async def test_a_gimme_gspros_file_writes_after_the_store_filled_its_putter_settles_the_chip_as_a_full_shot(
        tmp_path, by_log):
    # The store filled GSPro's putter on a chip at rest on the green (synced onto its record), then the
    # hole ended on it: settled from the file's drop, or first by the log, which goes by the record's putt.
    # A miss settled on it while it was a putt (a scramble teammate played on) goes.
    from commentator import round_file

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    track = round_file.Track("s1", None, None, "Kroll", 1, 3, 21.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 15.0), None,
                             lie_before="fairway", lie_after="green", club="PT", dropped=True)
    rec = type("R", (), {"shot": Shot(club="PT", putter=True, ball_speed=21.0), "outcome": None,
                         "hud": _tee("Kroll", shot=3)})()
    results = []
    e.store.screen_putt = lambda shot_id: False if shot_id == 7 else None
    e.store.set_shot_result = lambda shot_id, outcome: results.append((shot_id, outcome))
    e.store.record_gimme = lambda shot_id, left: None
    e.store.set_lie_after = lambda shot_id, lie: None
    e.store.clear_miss = lambda shot_id, full: results.append((shot_id, full))
    e._file_tracks = [track]
    if by_log:
        e._record_result(7, "conceded", "[t]", putt=rec.shot.is_putt, rec=rec)
    else:
        e._file_end_due("s1", 7, "[t]", rec, False)
        e._settle_file_ends()
    assert (rec.outcome, rec.shot.is_putt, results) == ("conceded", False, [(7, True)])
    # (the miss goes too once the file's hole-out has taken the putter back first)
    e.store.screen_putt = lambda shot_id: None
    results.clear()
    e._record_result(8, "conceded", "[t]", putt=False)
    assert results == [(8, False)]


def test_a_miss_taken_back_leaves_other_outcomes(tmp_path):
    from commentator.store import Store
    st = Store(str(tmp_path / "season.db"))
    for putt, outcome in ((0, "missed"), (0, "holed"), (1, "missed")):
        st.db.execute("INSERT INTO shots (session_id, ts, is_putt, outcome, raw) VALUES (?, 1.0, ?, ?, '{}')",
                      (st.session_id, putt, outcome))
    for i in (1, 2, 3):
        st.clear_miss(i)
    assert [r[0] for r in st.db.execute("SELECT outcome FROM shots ORDER BY id")] == [None, "holed", "missed"]
    st.clear_miss(3, full=True)   # (a putt only by the club the file filled, before it's taken back)
    assert st.db.execute("SELECT outcome FROM shots WHERE id = 3").fetchone()[0] is None


async def test_a_file_club_dropped_with_its_stroke_takes_its_driving_record_with_it(tmp_path):
    # The file's driver for a club the screen missed, but by the time it's recorded GSPro's file is
    # another round's: the screen's none stands, with no driving record on it.
    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s1", None, None, "Kroll", 1, 1, 150.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 210.0),
                             None, lie_before="tee", lie_after="fairway", club="DR")

    async def refreshed():
        return None
    checks = []
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: checks.append(1) or len(checks) == 1
    e.store.season_stats = lambda p: {"longest_drive": 100.0}
    e.store.today_longest_drive = lambda p: None
    hud = _tee("Kroll", shot=1)
    await e.handle_shot(ShotEvent(shot=Shot(club=None, carry=240.0, ball_speed=150.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    rec = e.state.shots[-1]
    assert len(checks) == 2 and rec.shot.club is None and "season_best_drive" not in rec.tags



async def test_a_file_lie_dropped_with_its_stroke_leaves_the_lie_the_screen_had(tmp_path):
    # GSPro's file has the stroke from the sand, the screen the fairway; by the time it's recorded the
    # file is another round's: the fairway stands.
    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s2", None, None, "Kroll", 1, 2, 120.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 150.0),
                             None, lie_before="sand", lie_after="green")

    async def refreshed():
        return None
    checks = []
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: checks.append(1) or len(checks) == 1
    hud = _tee("Kroll", shot=2)
    hud.lie = "fairway"
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=150.0, ball_speed=120.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    assert len(checks) == 2 and e.state.shots[-1].lie_before == "fairway"
    assert e.store.db.execute("SELECT lie_before FROM shots").fetchone()[0] == "fairway"


async def test_a_file_lie_is_recorded_over_the_screens_which_it_keeps_to_go_back_to(tmp_path):
    from commentator import round_file
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s2", None, None, "Kroll", 1, 2, 120.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 150.0),
                             None, lie_before="sand", lie_after="green")

    async def refreshed():
        return None
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: True
    queued = []
    e._trail_carry = lambda player, entry: queued.append(entry)
    hud = _tee("Kroll", shot=2)
    hud.tiles = {"carry (game)": "140 yds"}
    hud.lie = "fairway"
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=150.0, ball_speed=120.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    # GSPro's sand is the shot's; the stored row has the screen's until the stroke's pin puts GSPro's on,
    # so a pin taken back leaves the fairway.
    assert e.state.shots[-1].lie_before == "sand"
    assert [q[1] for q in queued] == [e.state.shots[-1]] and queued[0][4]   # checked from its record (GSPro's sand)
    assert e.store.db.execute("SELECT lie_before FROM shots").fetchone()[0] == "fairway"
    assert e._file_pins.get("s2") == e.state.shots[-1].shot_id


async def test_a_setup_lie_gspros_file_gave_goes_back_to_the_screens_with_a_rejected_match(tmp_path):
    # The setup read had the fairway, GSPro's file sand (the screen's lie it overrode is kept): the file
    # turns out another round's by the time the shot's recorded, and the fairway stands.
    from commentator import round_file
    from commentator.engine import _setup_key
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s2", None, None, "Kroll", 1, 2, 120.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 150.0),
                             None, lie_before="sand", lie_after="green")

    async def refreshed():
        return None
    checks = []
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: checks.append(1) or len(checks) == 1
    queued = []
    e._trail_carry = lambda player, entry: queued.append(entry)
    hud = _tee("Kroll", shot=2)
    hud.tiles = {"carry (game)": "140 yds"}
    hud.to_pin, hud.lie = "150 yards", "sand"
    e._setup_lies[_setup_key(hud)], e._setup_screen_lies[_setup_key(hud)] = "sand", "fairway"
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=150.0, ball_speed=120.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    assert len(checks) == 2 and e.state.shots[-1].lie_before == "fairway"
    assert [q[1] for q in queued] == [e.state.shots[-1]] and queued[0][4]   # checked from its record, as it ends up
    assert e.store.db.execute("SELECT lie_before FROM shots").fetchone()[0] == "fairway"


async def test_a_setup_lie_gspros_file_gave_goes_back_to_the_screens_when_its_match_is_rejected_at_once(tmp_path):
    from commentator import round_file
    from commentator.engine import _setup_key
    from commentator.models import ShotEvent

    e = _logged_guests(tmp_path, ["Kroll", "Barrows"])
    e.commentary_on = False
    e.screen = None
    track = round_file.Track("s2", None, None, "Kroll", 1, 2, 120.0, False, (0.0, 0.0, 0.0), (0.0, 0.0, 150.0),
                             None, lie_before="sand", lie_after="green")

    async def refreshed():
        return None
    e._round_watch, e._refresh_round_file = type("W", (), {"written": 0.0})(), refreshed
    e._file_track_of = lambda *a, **k: track
    e._file_ours = lambda *a, **k: False
    hud = _tee("Kroll", shot=2)
    hud.to_pin, hud.lie = "150 yards", "sand"
    e._setup_lies[_setup_key(hud)], e._setup_screen_lies[_setup_key(hud)] = "sand", "fairway"
    await e.handle_shot(ShotEvent(shot=Shot(club="7I", carry=150.0, ball_speed=120.0), hud_hint=hud,
                                  impact_hud_hint=hud))
    assert e.state.shots[-1].lie_before == "fairway"
    assert e.store.db.execute("SELECT lie_before FROM shots").fetchone()[0] == "fairway"


def test_gspros_round_file_confirming_a_guessed_slot_grades_the_shots_named_right_before(tmp_path):
    e = _guest_round(tmp_path, ["Alice", "Bob"])
    e.cfg.source.gspro_log_truth = True
    e.round.slot_guess = True
    e.round.slot_names = ["Alice", "Bob"]
    e.gspro.players_seen.update({0, 1})
    e.gspro.mode = "course"
    shot = _row_maker(e)
    rec = shot(1, "Alice", 0, sp=150.0)
    e._fire_rows[1] = (*e._fire_rows[1][:2], None, None)   # credited before Alice was placed
    e._outcomes_due.discard(1)
    e._file_entries, e._file_version = [_file_ball("Alice", 150.0)], 2
    e._apply_log_corrections()
    assert rec.player == "Alice" and e._fire_rows[1][2] == 0 and 1 in e._outcomes_due


def test_reassigning_strokes_keeps_a_side_with_a_handicap_gone_and_overwrites_one_recomputed():
    from types import SimpleNamespace

    from commentator.round import Side

    known = {"Mike": 12.0, "Dan": 0.0}
    r = SimpleNamespace(is_league=True, format="best_ball", start_hole=1, holes=9, week_card=None, index={},
                        league=SimpleNamespace(handicap=known.get), _allowances=lambda: [0.75])
    mike = Side(key="m", label="Mike", players=["Mike"], gspro=["MikeD"], strokes=2)
    dan = Side(key="d", label="Dan", players=["Dan"], gspro=["DanD"], strokes=5)
    gone = Side(key="g", label="Guest", players=["Guest"], gspro=["Guest"], strokes=5)
    r.sides = [mike, dan, gone]
    Round._assign_strokes(r, r.sides)
    assert (mike.strokes, dan.strokes, gone.strokes) == (5, 0, 5)   # 12 x 9/18 x 0.75 = 4.5 -> 5
    Round._allocate_hole_strokes(r)
    assert mike.hole_strokes == {q: 1 if q <= 5 else 0 for q in range(1, 10)}
    assert sum(gone.hole_strokes.values()) == 5 and not any(dan.hole_strokes.values())
    # A practice round is gross only: nothing is assigned.
    r.is_league, mike.strokes = False, None
    Round._assign_strokes(r, r.sides)
    assert mike.strokes is None


def test_a_leagues_own_allowances_reach_the_rounds_strokes():
    from types import SimpleNamespace

    r = SimpleNamespace(format="best_ball", league=SimpleNamespace(data={"handicap_allowances": {"Best Ball": [0.9]}}))
    assert Round._allowances(r) == [0.9]
    r.league.data = {}
    assert Round._allowances(r) == [0.75]
    r.league.data = {"handicap_allowances": None}
    assert Round._allowances(r) == [0.75]


def test_an_individual_league_round_is_any_group_of_league_players(tmp_path):
    from commentator.league import League

    league = League({"teams": [{"name": n, "players": [{"name": n}]} for n in ("Ann", "Bob", "Cy")],
                     "schedule": [{"week": 1, "course": "Pebble Beach", "format": "stroke play"}]})
    assert league.individual and not LEAGUE.individual
    e = _engine_with(tmp_path, league)
    entry, practice = e._classify_round(["Ann", "Bob", "Cy"], "Pebble Beach")
    assert practice is None and entry["week"] == 1
    assert e._classify_round(["Ann"], "Pebble Beach")[1] is None
    _, practice = e._classify_round(["Ann", "Guesty"], "Pebble Beach")
    assert practice and "Guesty" in practice
    _, practice = e._classify_round(["Ann", "Ann"], "Pebble Beach")
    assert practice and "twice" in practice
    e._setup_format, e._setup_mode_read = "scramble", True
    _, practice = e._classify_round(["Ann", "Bob"], "Pebble Beach")
    assert practice and "scramble" in practice.lower()
    e._setup_format, e._setup_mode_read = None, False
    e.store.league_round_courses = lambda team: ["Pebble Beach"] if team == "Bob" else []
    _, practice = e._classify_round(["Ann", "Bob"], "Pebble Beach")
    assert practice and "Bob already played" in practice


def test_gspros_round_file_doesnt_put_players_back_in_the_slots_they_had_before_one_left(tmp_path):
    names = ["Josh", "Corey", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4 + i) for i, n in enumerate(names)})
    e._file_entries = [_file_ball(n, 150.0 - 10 * i) for i, n in enumerate(names)]
    e.gspro._fire_info = {i + 1: {"player": i, "hole": 0, "launch": {"sp": 150.0 - 10 * i, **_LAUNCH}}
                          for i in range(3)}
    e.gspro.fires = 3
    e._learn_file_slots()
    assert r.file_slots == {"Josh": 0, "Corey": 1, "Cody": 2}
    _menu(e, 3)
    _played(e, 4, {0: ("Corey", 5), 1: ("Cody", 6)})
    assert r.left == {"Josh": 3} and r.slot_names == ["Corey", "Cody"]
    assert r.file_slots == {"Corey": 0, "Cody": 1}
    e._file_entries.append(_file_ball("Corey", 120.0, hole=4))
    e.gspro._fire_info[4] = {"player": 0, "hole": 4, "launch": {"sp": 120.0, **_LAUNCH}}
    e.gspro.fires = 4
    e._learn_file_slots()
    assert r.slot_names == ["Corey", "Cody"]
    assert r.log_scores["Corey"] == {1: 5, 2: 5, 3: 5, 4: 5} and r.log_scores["Cody"] == {1: 6, 2: 6, 3: 6, 4: 6}
    # Cody's slot is still known from before (only Corey has matched since): his hidden name is his.
    e.gspro._fire_info[5] = {"player": 1, "hole": 4}
    assert r.file_slots == {"Corey": 0, "Cody": 1} and e._slot_trust(1, "Cody") == "GSPro's round file names the slot"
    # A later ball in slot 0 the file has under Cody: slot 0 isn't known to be Corey's any more.
    e._file_entries.append(_file_ball("Cody", 110.0, hole=4))
    e.gspro._fire_info[6] = {"player": 0, "hole": 4, "launch": {"sp": 110.0, **_LAUNCH}}
    e.gspro.fires = 6
    e._learn_file_slots()
    assert r.file_slots.get("Corey") != 0


def test_a_hidden_name_struck_before_a_player_left_goes_by_the_slots_then(tmp_path):
    names = ["Josh", "Corey", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4 + i) for i, n in enumerate(names)})
    josh, corey = _fired(e, 7, "unknown", None, 3), _fired(e, 8, "unknown", None, 3)
    e.gspro._fire_info = {7: {"player": 0, "hole": 2}, 8: {"player": 1, "hole": 2}}
    _menu(e, 3)
    _played(e, 4, {0: ("Corey", 5), 1: ("Cody", 6)})
    assert r.left == {"Josh": 3} and r.slot_names == ["Corey", "Cody"]
    e._unnamed.update({7, 8})   # (GSPro's log said whose they were only now)
    r.log_agree.update({(0, "Corey"): 3, (1, "Cody"): 3})
    e._name_unnamed()
    assert josh.player == "unknown" and 7 not in e._unnamed   # slot 0 was Josh's then, not Corey's
    assert corey.player == "Corey"                            # slot 1 then is slot 0 now
    # One the log named by an order since re-read: renamed by its slot then, as the slots are now.
    corey.player = "Cody"
    e._fire_rows[8] = (None, corey, 1, 2)
    e._renames.add(8)
    e._rename_remapped(r)
    assert corey.player == "Corey"
    # A re-read order that moves only slot 0 (slot 1 when it was struck): it's queued to be renamed.
    e._renames.clear()
    r.slot_guess = True
    assert e._recheck_slots(r, [None, "Cody"]) and 8 in e._renames and 7 not in e._renames


def test_a_shot_struck_while_a_players_slot_may_have_closed_up_has_no_slot_unless_it_couldnt_have_moved(tmp_path):
    names = ["Josh", "Corey", "Cody", "Kroll"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4 + i) for i, n in enumerate(names)})
    e.gspro._fire_info = {5: {"player": 2, "hole": 1}, 9: {"player": 2, "hole": 2}, 12: {"player": 2, "hole": 2},
                          13: {"player": 0, "hole": 2}}
    e.gspro.fires = 10
    _menu(e, 3)                      # (shot count 10) Corey's taken out here, or ...
    e.gspro.fires = 12
    _menu(e, 3)                      # ... at this visit
    e.gspro.fires = 14
    _played(e, 4, {0: ("Josh", 5), 1: ("Cody", 6), 2: ("Kroll", 7)})
    assert r.left == {"Corey": 3}
    assert e._slot_now(r, 9, 2) == 1      # before either visit: Cody's slot, closed up
    assert e._slot_now(r, 12, 2) is None  # between them: either order
    assert e._slot_now(r, 13, 0) == 0     # Josh's slot's before Corey's: the same either way
    assert e._slot_now(r, 15, 2) == 2     # since: as the slots are now
    assert e._slot_now(r, 9, 2, hole=3) == 1   # on the hole they left before, but before either visit
    r.menus.clear()
    e._slot_moves[r.id] = [(-1, 14, 1, 4)]   # no menu seen at all:
    assert e._slot_now(r, 5, 2) == 1 and e._slot_now(r, 9, 2) is None   # only holes before the last are sure
    assert e._slot_now(r, 2, 2) is None and e._slot_now(r, 2, 2, hole=0) == 1   # (a hole the log no longer has)


def test_a_slot_order_corrected_after_a_player_left_keeps_the_holes_before_from_the_slots_then(tmp_path):
    names = ["Josh", "Corey", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4 + i) for i, n in enumerate(names)})
    _menu(e, 3)
    _played(e, 4, {0: ("Corey", 5), 1: ("Cody", 6)})
    assert r.left == {"Josh": 3} and r.log_scores["Corey"] == {1: 5, 2: 5, 3: 5, 4: 5}
    # GSPro's round file has it the other way round: Cody in slot 0 (slot 1 before Josh left).
    was, r.slot_guess, r.slot_names = list(r.slot_names), True, ["Cody", "Corey"]
    r.file_slots = {"Cody": 0, "Corey": 1}
    assert e._recheck_slots(r, was)
    e._sync_log_scores(r)
    # (the hole Josh left after: the slots may have closed up during it, so the log doesn't say whose)
    assert r.log_scores["Cody"] == {1: 5, 2: 5, 4: 5} and r.log_scores["Corey"] == {1: 6, 2: 6, 4: 6}
    assert r.log_scores["Josh"] == {1: 4, 2: 4, 3: 4}


def test_gspros_round_file_corrects_a_misread_struck_before_a_player_left_by_the_slot_then(tmp_path):
    names = ["Josh", "Corey", "Cody"]
    e = _logged_guests(tmp_path, names)
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {i: (n, 4 + i) for i, n in enumerate(names)})
    shot = _fired(e, 8, "Josh", 1, 3)          # Corey's (slot 1 then), the screen read as Josh's
    e._fire_rows[8] = (None, shot, 1, 2)
    e._row_source[8] = "screen"
    e._fire_log[8] = (1, 2)
    e.gspro._fire_info = {8: {"player": 1, "hole": 2, "launch": {"sp": 140.0, **_LAUNCH}}}
    _menu(e, 3)
    _played(e, 4, {0: ("Corey", 5), 1: ("Cody", 6)})
    assert r.left == {"Josh": 3}
    e._file_entries = [_file_ball("Corey", 140.0, hole=2)]
    r.file_slots = {"Corey": 0, "Cody": 1}
    e._own_misread(r)
    assert shot.player == "Corey"
    # One named right whose slot was cleared: followed again on the slot it was struck in.
    e._fire_rows[8] = (None, shot, None, None)
    e._follow_placed(r)
    assert e._fire_rows[8][2:] == (1, 2) and 8 in e._outcomes_due


def test_a_slot_order_corrected_after_a_player_left_takes_the_holes_before_from_the_slot_each_had(tmp_path):
    # The booth had Corey, Josh, Cody; GSPro had Cody, Josh, Corey (slot -> strokes: 4, 5, 6).
    e = _logged_guests(tmp_path, ["Corey", "Josh", "Cody"])
    r = e.round
    for seq in range(1, 4):
        _played(e, seq, {0: ("Corey", 4), 1: ("Josh", 5), 2: ("Cody", 6)})
    _menu(e, 3)
    _played(e, 4, {0: ("Corey", 7), 1: ("Cody", 8)})
    assert r.left == {"Josh": 3}
    was, r.slot_guess, r.slot_names = list(r.slot_names), True, ["Cody", "Corey"]
    r.file_slots = {"Cody": 0, "Corey": 1}
    e._recheck_slots(r, was)
    e._sync_log_scores(r)
    assert r.log_scores["Corey"] == {1: 6, 2: 6, 4: 8}          # (not Josh's 5s: slot 2, then)
    assert r.log_scores["Cody"] == {1: 4, 2: 4, 3: 4, 4: 7}     # (before Josh's slot: the same either way)


def test_a_leavers_concede_on_the_tee_stays_theirs_when_the_slot_order_is_corrected(tmp_path):
    e = _logged_guests(tmp_path, ["Corey", "Josh", "Cody"])
    r = e.round
    e.gspro.tee_concedes.add((1, 0))       # Josh picked up on the first tee: GSPro's maximum
    for seq in range(1, 4):
        _played(e, seq, {0: ("Corey", 4), 1: ("Josh", 8 if seq == 1 else 5), 2: ("Cody", 6)})
    assert ("Josh", 1) in r.picked_up
    _menu(e, 3)
    _played(e, 4, {0: ("Corey", 7), 1: ("Cody", 8)})
    was, r.slot_guess, r.slot_names = list(r.slot_names), True, ["Cody", "Corey"]
    r.file_slots = {"Cody": 0, "Corey": 1}   # GSPro had Cody, Josh, Corey
    e._recheck_slots(r, was)
    e._sync_log_scores(r)
    assert ("Josh", 1) in r.picked_up and ("Corey", 1) not in r.picked_up
    assert r.log_scores["Josh"][1] == 8 and r.log_scores["Corey"] == {1: 6, 2: 6, 4: 8}


def test_a_concede_on_the_tee_on_the_hole_before_a_player_left_stays_with_who_had_it(tmp_path):
    e = _logged_guests(tmp_path, ["Josh", "Corey", "Cody"])
    r = e.round
    e.gspro.tee_concedes.add((1, 2))       # Corey picked up on the third tee
    for seq in range(1, 4):
        _played(e, seq, {0: ("Josh", 4), 1: ("Corey", 8 if seq == 3 else 5), 2: ("Cody", 6)})
    assert ("Corey", 3) in r.picked_up
    _menu(e, 3)
    _played(e, 4, {0: ("Corey", 7), 1: ("Cody", 8)})
    assert r.left == {"Josh": 3}
    e._sync_log_scores(r)
    assert ("Corey", 3) in r.picked_up and r.log_scores["Corey"][3] == 8



def test_a_concede_on_the_tee_moving_to_its_player_takes_no_one_elses_score_with_it(tmp_path):
    e = _logged_guests(tmp_path, ["Corey", "Josh", "Cody"])
    r = e.round
    e.gspro.tee_concedes.add((2, 0))       # GSPro's slot 2 (Corey, though the booth had Cody) picked up
    for seq in range(1, 4):
        _played(e, seq, {0: ("Corey", 4), 1: ("Josh", 5), 2: ("Cody", 8 if seq == 1 else 6)})
    _menu(e, 3)
    _played(e, 4, {0: ("Corey", 7), 1: ("Cody", 8)})
    was, r.slot_guess, r.slot_names = list(r.slot_names), True, ["Cody", "Corey"]
    r.file_slots = {"Cody": 0, "Corey": 1}   # GSPro had Cody, Josh, Corey
    e._recheck_slots(r, was)
    e._sync_log_scores(r)
    assert ("Corey", 1) in r.picked_up and ("Cody", 1) not in r.picked_up
    assert r.log_scores["Corey"][1] == 8 and r.log_scores["Cody"][1] == 4
