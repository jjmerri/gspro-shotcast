"""The GSPro output-log parser and state reducer, exercised against a real captured excerpt.

tests/data/gspro_output_log_sample.txt is a trimmed slice of a genuine output_log.txt: a course
load, the 18-hole par layout, and several holes of play including a water-ball penalty and a
hole-out.
"""

import re

from commentator.sources import gspro_log
from commentator.sources.gspro_log import (
    GsproLogFollower, GsproState, LogEvent, _split_trailing, aim_offset, build_state, live_log, parse_events,
)

SAMPLE = "tests/data/gspro_output_log_sample.txt"


def _text():
    return open(SAMPLE, errors="replace").read()


def _landing(material):
    """GSPro 3.59+'s first-bounce sound line, which names where the ball landed."""
    return f"magnitude: 7.6 | yForce 5.1 | material TVG{material} | SoundMultiplier 0.35 | elevation 1391"


def _as_3_59(text):
    """A GSPro 3.1 sample's landing lines as 3.59+ writes them (3.1's `Using Material` is gone)."""
    return re.sub(r"^Using Material TVG(\w+)$", lambda m: _landing(m.group(1)), text, flags=re.M)


def test_parser_ignores_unity_noise_and_extracts_events():
    kinds = {e.kind for e in parse_events(_text())}
    # The signal kinds we rely on are all present; the "(Filename:)" / Spline noise is dropped.
    assert {"state", "shot_fired", "sound_material", "tdist", "course", "layout", "hole_out"} <= kinds
    assert "material" not in kinds and "unparsed" not in kinds   # 3.1's `Using Material` is no longer read


def test_course_and_par_layout_are_read():
    s = build_state(_text())
    assert s.course == "paynes_valley_gsp"
    assert len(s.pars) == 18 and all(3 <= p <= 5 for p in s.pars)


def test_hole_out_counter_advances_on_a_holed_shot():
    assert build_state(_text()).hole_outs >= 1


def test_lie_and_distance_track_the_latest_shot():
    s = build_state(_text())
    assert s.lie in {"fairway", "green", "rough", "sand", "water", "tee", "deeprough", "semirough", "fringe"}
    assert s.to_pin is not None and s.to_pin >= 0


def test_a_water_ball_is_counted_as_a_penalty():
    # In the fixture, player 0 finds the water on hole index 3: Previous Score steps 1 -> 2 with no
    # shot fired between, so one penalty is counted and the stroke count reflects it.
    s = build_state(_text())
    assert s.penalties(0) >= 1 or any(s._penalties.values())


def _events_to_state(evs):
    s = GsproState()
    for e in evs:
        s.apply(e)
    return s


def test_penalty_rule_distinguishes_strokes_gimmies_and_penalties():
    # Hole 7 (index 6), player 0: tee shot (score 1), approach into water (score 2 then a penalty
    # bump to 3), recovery (4), then a conceded gimmie (5). Only the water bump is a penalty.
    evs = [
        LogEvent("state", player=0, hole=6, score=0),
        LogEvent("shot_fired"),
        LogEvent("state", player=0, hole=6, score=1),   # tee shot: real stroke
        LogEvent("shot_fired"),
        LogEvent("material", surface="water"),
        LogEvent("state", player=0, hole=6, score=2),   # approach landed, scored
        LogEvent("state", player=0, hole=6, score=3),   # penalty bump, no shot between
        LogEvent("shot_fired"),
        LogEvent("state", player=0, hole=6, score=4),   # recovery: real stroke
        LogEvent("gimmie"),
        LogEvent("state", player=0, hole=6, score=5),   # conceded putt, not a penalty
    ]
    s = _events_to_state(evs)
    assert s.penalties(0) == 1
    assert s.strokes_before(0) == 5
    assert s.shot_number(0) == 6


def test_counts_are_per_player_and_per_hole():
    evs = [
        LogEvent("state", player=0, hole=2, score=0),
        LogEvent("shot_fired"),
        LogEvent("state", player=0, hole=2, score=1),
        LogEvent("state", player=1, hole=2, score=0),   # a different player, same hole
    ]
    s = _events_to_state(evs)
    assert s.strokes_before(0) == 1
    assert s.strokes_before(1) == 0
    # Advancing to a new hole resets the active player's count.
    s.apply(LogEvent("state", player=0, hole=3, score=0))
    assert s.strokes_before(0) == 0


def test_per_index_lie_and_distance_stay_separate_per_player():
    # The crux of 2-ball attribution: each player's setup block (material -> state -> tdist) names its
    # player, so one player's data never clobbers the other's (the old global 'latest' bug).
    s = GsproState()
    s.apply(LogEvent("material", surface="fairway"))
    s.apply(LogEvent("state", player=0, hole=0, score=1))
    s.apply(LogEvent("tdist", to_pin=150.0, gimmie=1.3))
    s.apply(LogEvent("material", surface="sand"))
    s.apply(LogEvent("state", player=1, hole=0, score=1))
    s.apply(LogEvent("tdist", to_pin=40.0, gimmie=1.3))
    # tdist is metres; the accessors return yards (so a stale cross-attribution can't happen).
    assert s.lie_of(0) == "fairway" and abs(s.to_pin_of(0) - 150.0 * 1.0936133) < 0.1
    assert s.lie_of(1) == "sand" and abs(s.to_pin_of(1) - 40.0 * 1.0936133) < 0.1


def test_two_ball_interleaving_does_not_manufacture_a_penalty():
    # The partner's state lines interleave with this player's; the penalty flags are per index, so a
    # normal second stroke is never misread as a water-drop penalty.
    s = GsproState()
    s.apply(LogEvent("select", player=0)); s.apply(LogEvent("shot_fired"))
    s.apply(LogEvent("state", player=0, hole=0, score=1))
    s.apply(LogEvent("select", player=1)); s.apply(LogEvent("shot_fired"))
    s.apply(LogEvent("state", player=1, hole=0, score=1))
    s.apply(LogEvent("select", player=0)); s.apply(LogEvent("shot_fired"))
    s.apply(LogEvent("state", player=0, hole=0, score=2))   # P0's real 2nd stroke, not a penalty
    assert s.penalties(0) == 0 and s.penalties(1) == 0
    assert s.strokes_before(0) == 2 and s.strokes_before(1) == 1


def test_strokes_use_each_players_own_hole_not_the_global_one():
    # P0 moves to the next hole while P1 is still on the previous one; the partner's state line reverts
    # the global current_hole, but each player's count is read against their own hole.
    s = GsproState()
    s.apply(LogEvent("select", player=0)); s.apply(LogEvent("shot_fired"))
    s.apply(LogEvent("state", player=0, hole=0, score=3))
    s.apply(LogEvent("state", player=0, hole=1, score=0))   # P0 tees the next hole
    s.apply(LogEvent("state", player=1, hole=0, score=2))   # P1 still on the previous hole
    assert s.shot_number(0) == 1          # P0 is on a fresh hole, not hole 0's total + 1
    assert s.strokes_before(1) == 2


def test_a_penalty_drops_the_stale_lie_so_the_drop_shot_falls_back_to_ocr():
    s = GsproState()
    s.apply(LogEvent("material", surface="water"))
    s.apply(LogEvent("state", player=0, hole=0, score=1))
    s.apply(LogEvent("state", player=0, hole=0, score=2))   # penalty bump, no shot between
    assert s.penalties(0) == 1
    assert s.lie_of(0) is None        # 'water' forgotten; the drop's lie isn't logged


def test_multiplayer_flag_tracks_distinct_players_and_resets_on_a_new_course():
    s = GsproState()
    assert not s.multiplayer
    s.apply(LogEvent("state", player=0, hole=0, score=0))
    assert not s.multiplayer                       # one player so far
    s.apply(LogEvent("select", player=1))
    assert s.multiplayer                           # a second player took the clock
    s.apply(LogEvent("course", course="other_gsp"))
    assert not s.multiplayer                        # a new round clears the set


def test_hole_out_and_gimmie_each_have_their_own_counter():
    s = GsproState()
    for e in [LogEvent("gimmie"), LogEvent("hole_out"), LogEvent("gimmie")]:
        s.apply(e)
    assert s.gimmies == 2 and s.hole_outs == 1


def test_split_trailing_holds_a_partial_line():
    assert _split_trailing("a\nb\n") == ("", "a\nb\n")
    assert _split_trailing("a\nb") == ("b", "a\n")      # partial "b" carried over
    assert _split_trailing("abc") == ("abc", "")         # nothing complete yet


def test_follower_reads_only_appended_bytes_and_resets_on_truncation(tmp_path):
    p = tmp_path / "output_log.txt"
    p.write_text("old history we should skip\n")
    f = GsproLogFollower(str(p), GsproState())
    f._offset = p.stat().st_size                         # run() starts at EOF; emulate that
    # New shot lines appended after we started are parsed.
    with p.open("a") as fh:
        fh.write("ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 2\n")
        fh.write(_landing("sand") + "\n")
    for ev in parse_events(f._read_new()):
        f.state.apply(ev)
    assert f.state.strokes_before(0) == 3 and f.state.lie == "sand"   # 1 stroke added to 2
    # A GSPro restart rewrites the file smaller; the follower resets and reads from the top.
    p.write_text("ActivePlayer: 1  currentHole: 0  strokes: 1  Previous Score: 1\n")
    for ev in parse_events(f._read_new()):
        f.state.apply(ev)
    assert f.state.strokes_before(1) == 2 and f.state.current_hole == 0


def test_a_gspro_restart_after_the_booth_joined_its_round_starts_the_next_round_clean(tmp_path):
    p = tmp_path / "Player.log"
    p.write_text("Loading Course file C:/Courses/a_gsp/a_gsp.gkd\nLoading course A\n * Shot Fired! *\n"
                 "ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n"
                 "SGT Sync()\n" + "x" * 500 + "\n")   # a tournament round
    f = GsproLogFollower(str(p))
    f._prime()
    assert f.state.course == "a_gsp" and f.state.sgt
    p.write_text("GSPro Version: 4.1.9\nSelected Course: a_gsp\n"
                 "Loading Course file C:/Courses/a_gsp/a_gsp.gkd\n")   # GSPro restarted, writing the log afresh
    for ev in parse_events(f._read_new()):
        f.state.apply(ev)
    assert not f.state.sgt and f.state.round_ends == 1 and f.state.end_by_restart


def test_a_course_files_path_holding_another_line_separator_is_one_line():
    events = parse_events("Loading Course file C:/Users/Jane Doe/Jane Doe.lib\u2028 x/Courses/riviera/riviera.gkd\n")
    assert [(e.kind, e.course) for e in events] == [("course_file", "riviera")]


def test_hit_water_sets_and_clears_the_wet_flag():
    # The splash is logged (Hit_water, and "| material water |" on the bounce line) the instant the
    # ball goes in, before the penalty score bump. It drives the booth's instant water reaction.
    s = GsproState()
    for ev in parse_events(
        "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 0\n"
        "Selecting shot for player: 0\n"
        " * ------- Shot Fired! ------- *\n"
        "magnitude: 5.8 | yForce 3.2 | material water | SoundMultiplier 0.1\n"
        "Hit_water\n"
    ):
        s.apply(ev)
    assert s.wet(0) is True        # seen the instant the ball goes in
    for ev in parse_events("ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 1\n"):
        s.apply(ev)                # the shooter's score line credits the splash
    assert s.wet(0) is True
    assert s.wet(1) is False       # never attributed to the partner
    # The next shot (from the drop) is dry: the flag clears when that player fires again.
    for ev in parse_events(" * ------- Shot Fired! ------- *\n"):
        s.apply(ev)
    assert s.wet(0) is False


def test_wet_since_gates_a_stale_splash():
    # The in-flight tease passes `since` (this shot's impact time) so a splash from an EARLIER shot,
    # not yet cleared, can't tease the current (dry) shot while it is still in the air.
    s = GsproState()
    for ev in parse_events(
        "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 0\n"
        "Selecting shot for player: 0\n"
        " * ------- Shot Fired! ------- *\n"
        "Hit_water\n"
    ):
        s.apply(ev)
    stamp = s._unowned_wet
    assert s.wet(0) is True                       # no `since`: still wet
    assert s.wet(0, since=stamp - 1.0) is True     # splash is at/after the gate
    assert s.wet(0, since=stamp + 1.0) is False    # splash predates the gate: stale, don't fire


def test_wet_flag_clears_on_new_hole_and_same_course_restart():
    def wet_after(tail: str) -> bool:
        s = GsproState()
        for ev in parse_events(
            "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 1\n"
            "Selecting shot for player: 0\n"
            " * ------- Shot Fired! ------- *\n"
            "Hit_water\n" + tail
        ):
            s.apply(ev)
        return s.wet(0)

    # Moving to the next hole ends the previous hole's splash.
    assert wet_after("ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 2\n"
                     "ActivePlayer: 0  currentHole: 2  strokes: 1  Previous Score: 0\n") is False
    # Replaying the same hole (score decreases) starts dry too.
    assert wet_after("ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 0\n") is False


def test_splash_before_the_first_state_line_is_not_cleared():
    # The follower starts at EOF, so the first state line it sees for a player can arrive AFTER the
    # splash (active_player is set by the preceding "Selecting shot for player" line). That first state
    # line, where hole_by still defaults to None, must not be read as a hole change that wipes the flag.
    s = GsproState()
    for ev in parse_events(
        "Selecting shot for player: 0\n"
        " * ------- Shot Fired! ------- *\n"
        "Hit_water\n"
        "ActivePlayer: 0  currentHole: 2  strokes: 1  Previous Score: 0\n"
    ):
        s.apply(ev)
    assert s.wet(0) is True


def test_new_surface_materials_map_to_their_lies():
    from commentator.sources.gspro_log import MATERIAL_TO_LIE

    assert MATERIAL_TO_LIE["concrete"] == "cart path"
    assert MATERIAL_TO_LIE["wood"] == "structure"
    assert MATERIAL_TO_LIE["timber"] == "structure"
    assert MATERIAL_TO_LIE["pinestraw"] == "pine straw"
    # Read end to end: a material event followed by the player's setup block attaches the lie.
    s = GsproState()
    for ev in parse_events(
        _landing("concrete") + "\n"
        "ActivePlayer: 0  currentHole: 2  strokes: 1  Previous Score: 0\n"
    ):
        s.apply(ev)
    assert s.lie_of(0) == "cart path"


def test_range_round_end_and_completion_are_tracked():
    s = GsproState()
    for ev in parse_events(
        "ResetCriticalRoundVaraibles\nGreenKeeper Course Parse\nGSPro Multi Range\n"
        "RangeLevelLoaded()\nLoading course Practice\n"
    ):
        s.apply(ev)
    assert s.mode == "range"
    for ev in parse_events("End Round Button Click\nSelected Course: riviera_gsp\nLoading course Riviera\n"):
        s.apply(ev)
    assert s.mode == "course" and s.round_ends == 1
    for ev in parse_events(
        "ActivePlayer: 0  currentHole: 3  strokes: 1  Previous Score: 2\n"
        "Round Is Complete\n"
        '[{"active":false,"played":false,"par":5},{"active":true,"played":true,"par":4},'
        '{"active":true,"played":true,"par":3}]\n'
    ):
        s.apply(ev)
    assert s.round_completes == 1 and s.active_holes == 2 and s.pars == [5, 4, 3]
    for ev in parse_events("End Round Button Click\n"):
        s.apply(ev)
    # Leaving the round resets the per-round state, so a new round on the same course starts clean.
    assert s.mode == "menu" and s.round_ends == 2 and s.strokes_before(0) == 0


def test_a_round_synced_to_sim_golf_tournaments_is_a_tournament_one():
    s = GsproState()
    for ev in parse_events("Selected Course: yorkgc_gsp\nLoading course York Golf Club\n"
                           " * ------- Shot Fired! ------- *\n"):
        s.apply(ev)
    assert not s.sgt
    # GSPro reports each stroke to SGT just after it's struck.
    for ev in parse_events("SGT Sync() EP:sendSaveGame  Hole:0  Shot: 1\n"
                           '[{"ActiveHole":0,"SGTRefID":877,"playerName":"Steve","currentHoleShotNum":1}]\n'
                           "SGT Sync Success\n"):
        s.apply(ev)
    assert s.sgt and not s.last_sgt
    for ev in parse_events("End Round Button Click\n"):
        s.apply(ev)
    assert (s.sgt, s.last_sgt) == (False, True)   # the ended round's, for the booth to settle it with
    for ev in parse_events("Selected Course: yorkgc_gsp\nLoading course York Golf Club\n"):
        s.apply(ev)
    assert (s.sgt, s.last_sgt) == (False, False)   # the next round, unsynced, isn't (even left for the range)


def test_a_course_loaded_without_being_selected_is_still_a_course():
    # End Round on the multi range went straight to a course: GSPro logged its load but no
    # `Selected Course:`, and the range's shots don't count toward it.
    s = GsproState()
    for ev in parse_events("GSPro Multi Range\nRangeLevelLoaded()\nLoading course Practice\n"
                           " * ------- Shot Fired! ------- *\nEnd Round Button Click\n"):
        s.apply(ev)
    assert s.mode == "menu"
    for ev in parse_events("Loading course York Golf Club\n"):
        s.apply(ev)
    assert (s.mode, s.course_display, s.shots_since_course) == ("course", "York Golf Club", 0)
    # Go to Range at setup: the course's own range loads with the course still selected (and no
    # multi-range marker), and its Tee Off will be onto that course (see the engine).
    for ev in parse_events("End Round Button Click\nSelected Course: yorkgc_gsp\nLoading course Practice\n"):
        s.apply(ev)
    assert (s.mode, s.own_range, s.course) == ("range", True, "yorkgc_gsp")
    # Tee Off from there logs nothing, but the first score line does (the range logs none): the
    # course's first shot, not the range's, so a booth started after it joins the round.
    for ev in parse_events(" * ------- Shot Fired! ------- *\n" * 3 + "Hole out !!!\n"
                           + "ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n"):
        s.apply(ev)
    assert (s.mode, s.course) == ("course", "yorkgc_gsp")
    assert (s.shots_since_course, s.first_hole, s.current_hole) == (1, 0, 0)
    assert s.hole_scores == {(0, 0): 1} and s.fire_info(s.fires)["player"] == 0   # an ace, credited
    for ev in parse_events("End Round Button Click\nGSPro Multi Range\nRangeLevelLoaded()\nLoading course Practice\n"):
        s.apply(ev)
    assert s.mode == "range" and not s.own_range


def test_a_skill_tests_custom_round_is_not_a_round():
    # The sim PC's log, 2026-12-16: the range, then the practice area's Skill Test (its own End Round
    # as the custom rounds' menu comes up), then the "Short Game" custom round (20 wedges from 90 yards)
    # on a real course.
    s = GsproState()
    for ev in parse_events("GSPro Multi Range\nRangeLevelLoaded()\nLoading course Practice\nEnd Round Button Click\n"
                           "GSPro Practice Area\nLoading course Skill Test\nEnd Round Button Click\n"):
        s.apply(ev)
    assert s.skill_test and s.mode == "menu"
    for ev in parse_events("Select Custom Round - Index: 19\n"
                           '[{"RoundName":"Short Game","CourseName":"Whispering Pines"}]\n'
                           "Selected Course: whispering_pines_gsp\nLoading standard coure proc\n"
                           "Loading Course file C:\\GSproV1\\Courses/whispering_pines_gsp/whispering_pines_gsp.gkd\n"
                           "Loading course Whispering Pines\nPlayLevelLoaded - Is Custom Round\n"
                           "ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n"):
        s.apply(ev)
    assert (s.mode, s.course, s.skill_test, s.custom_round) == ("course", "whispering_pines_gsp", True, True)
    # Its End Round leaves it, and the course after it is a round again.
    for ev in parse_events("Round Is Complete\nEnd Round Button Click\n"):
        s.apply(ev)
    assert not s.skill_test
    for ev in parse_events("Selected Course: whispering_pines_gsp\nLoading course Whispering Pines\n"):
        s.apply(ev)
    assert s.mode == "course" and not s.skill_test
    # A course picked from the menus after the practice area (no custom round) isn't one either.
    for ev in parse_events("End Round Button Click\nLoading course Skill Test\nEnd Round Button Click\n"
                           "Selected Course: yorkgc_gsp\nLoading course York Golf Club\n"):
        s.apply(ev)
    assert s.mode == "course" and not s.skill_test


def test_the_course_folder_is_the_loaded_course_files():
    s = GsproState()
    york = "Loading Course file C:\\GSproV1\\Courses/yorkgc_gsp/yorkgc_gsp.gkd\n"
    for ev in parse_events("Selected Course: yorkgc_gsp\n" + york + york + "Loading course York Golf Club\n"):
        s.apply(ev)
    assert (s.mode, s.course, s.course_display, s.course_entries) == ("course", "yorkgc_gsp", "York Golf Club", 1)
    # A tournament logs no `Selected Course:`, and its folder as the course list spells it.
    for ev in parse_events("End Round Button Click\nLoading Course file C:\\GSproV1\\Courses/Riviera_GSP/Riviera_GSP.gsprou6\n"
                           "Loading course Riviera\n"):
        s.apply(ev)
    assert (s.mode, s.course, s.course_display, s.course_entries) == ("course", "riviera_gsp", "Riviera", 2)
    # Another course loaded than the one last selected: the loaded one's, and its mismatch.
    for ev in parse_events("End Round Button Click\nSelected Course: a_gsp\nLoading Course file C:/Courses/b_gsp/b_gsp.gkd\n"
                           "Course File Mismatch Detected!\nLoading course Wentworth by the Sea\n"):
        s.apply(ev)
    assert (s.course, s.course_display, s.mismatched_folders) == ("b_gsp", "Wentworth by the Sea", {"b_gsp"})


def test_follower_learns_from_the_backlog_that_gspro_is_on_the_range(tmp_path):
    path = tmp_path / "output_log.txt"
    path.write_text("Selected Course: riviera_gsp\nEnd Round Button Click\nGSPro Multi Range\nRangeLevelLoaded()\n")
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.mode == "range" and f._offset == path.stat().st_size
    assert f.state.round_ends == 0   # the backlog's history isn't replayed, only where GSPro is now


def test_follower_learns_from_the_backlog_that_gspro_is_in_a_skill_test(tmp_path):
    path = tmp_path / "output_log.txt"
    path.write_text("Loading course Skill Test\nEnd Round Button Click\nSelect Custom Round - Index: 19\n"
                    "Selected Course: whispering_pines_gsp\nLoading course Whispering Pines\n"
                    "PlayLevelLoaded - Is Custom Round\n")
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.mode == "course" and f.state.skill_test and f.state.custom_round
    # Started mid-load (its course selected, its file not yet logged): the file line keeps it a Skill Test.
    path.write_text("Loading course Skill Test\nEnd Round Button Click\nSelect Custom Round - Index: 19\n"
                    "Selected Course: whispering_pines_gsp\n")
    f = GsproLogFollower(str(path))
    f._prime()
    for ev in parse_events("Loading Course file C:\\GSproV1\\Courses/whispering_pines_gsp/whispering_pines_gsp.gkd\n"):
        f.state.apply(ev)
    assert f.state.skill_test


def test_follower_learns_from_the_backlog_whether_play_has_begun(tmp_path):
    path = tmp_path / "output_log.txt"
    path.write_text("Selected Course: riviera_gsp\nLoading course Riviera\n")
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.mode == "course" and f.state.shots_since_course == 0   # still on the opening tee
    assert f.state.course is None   # a selection only, maybe backed out of: not the round's folder
    path.write_text("Selected Course: riviera_gsp\n"
                    " * ------- Shot Fired! ------- *\nActivePlayer: 0  currentHole: 9  strokes: 1  Previous Score: 0\n"
                    " * ------- Shot Fired! ------- *\nActivePlayer: 0  currentHole: 11  strokes: 1  Previous Score: 0\n")
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.shots_since_course == 2 and f.state.first_hole == 9 and f.state.current_hole == 11
    assert f.state.live_shots_since_course == 0   # fired before the booth was watching
    f.state.apply(LogEvent("shot_fired"))
    assert (f.state.shots_since_course, f.state.live_shots_since_course) == (3, 1)
    path.write_text(path.read_text() + "End Round Button Click\n")
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.mode == "menu" and f.state.shots_since_course == 0


def test_a_booth_started_mid_round_takes_the_folder_gspro_loaded_it_from(tmp_path):
    path = tmp_path / "output_log.txt"
    path.write_text("Selected Course: a_gsp\nLoading Course file C:/Courses/a_gsp/a_gsp.gkd\n"
                    "Loading Course file C:/Courses/riviera_gsp/riviera_gsp.gkd\nLoading course Riviera\n"
                    " * ------- Shot Fired! ------- *\nActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n")
    f = GsproLogFollower(str(path))
    f._prime()
    assert (f.state.mode, f.state.course, f.state.course_loaded) == ("course", "riviera_gsp", True)
    assert f.state.course_display == "Riviera"   # (what a misread HUD gives way to)
    path.write_text("Selected Course: a_gsp\nLoading Course file C:/Courses/a_gsp\nLoading course A\n"
                    " * ------- Shot Fired! ------- *\nActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n")
    f = GsproLogFollower(str(path))
    f._prime()   # (a file line naming no folder: the folder isn't known, but the course's name is)
    assert (f.state.course, f.state.course_display) == (None, "A")


def test_a_booth_started_as_gspro_writes_a_course_file_line_reads_it_whole(tmp_path):
    path = tmp_path / "output_log.txt"
    path.write_text("Selected Course: a_gsp\nLoading Course file C:/Courses/a_gsp/a_gsp.gkd\n"
                    "Loading Course file D:/Profiles/Jane Doe/Jane Doe")   # cut off: GSPro is mid-line
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.course != "jane doe"
    with open(path, "a") as out:
        out.write(".Courses/riviera_gsp/riviera_gsp.gkd\nLoading course Riviera\n")
    for ev in parse_events(f._read_new()):
        f.state.apply(ev)
    assert (f.state.course, f.state.course_display) == ("riviera_gsp", "Riviera")


def test_a_course_files_path_is_only_its_folder_whatever_words_it_holds():
    from commentator.fixtures import check_log

    events = parse_events("Loading Course file D:/Shot Fired Sims/Leaves/Courses/york_gsp/york_gsp.gkd\n"
                          "Loading Course file D:/Jane Leaves/Courses\n")
    assert [(e.kind, e.course) for e in events] == [("course_file", "york_gsp")]
    assert not any("Jane" in p for p in check_log("Loading Course file D:/Jane Leaves/Courses\n"))


def test_the_log_followed_is_the_one_gspro_wrote_last(tmp_path, monkeypatch):
    import os
    old, beta = tmp_path / "output_log.txt", tmp_path / "Player.log"
    old.write_text("GSPro Version: 3.1.6.20\nSelected Course: paynes_valley_gsp\n")   # mid-round, no End Round
    beta.write_text("")                                  # 3.1 leaves Player.log empty
    assert live_log(str(old)) == str(old)
    f = GsproLogFollower(str(old))
    f._prime()
    assert f.path == str(old) and f.state.version == "3.1.6.20" and f.state.mode == "course"
    beta.write_text("GSPro Version: 3.59.11 PUBLIC BETA\nSelected Course: paynes_valley_gsp\n")   # GSPro restarted as the beta
    os.utime(old, (1, 1))
    monkeypatch.setattr(gspro_log, "LOG_RECHECK_SECONDS", 0)
    chunk = f._read_new()
    assert f._switched
    f._new_session()                                     # as run() does: the 3.1 round is over
    assert f.state.round_ends == 1
    for e in parse_events(chunk):
        f.state.apply(e)
    assert f.path == str(beta) and f.state.version == "3.59.11" and f.state.course == "paynes_valley_gsp"
    assert live_log(str(tmp_path / "custom.log")) == str(tmp_path / "custom.log")   # a named file is used as is


def test_gspro_3_59_lines_give_the_same_landing_rest_aim_and_flag_as_3_1():
    import time
    # Real GSPro 3.59.11 lines: no `Using Material`, no `Roll dist`, no `Flag hit`, aim with 0.00.
    bounce = "magnitude: 7.635617 | yForce 5.11382 | material TVG{} | SoundMultiplier 0.35 | SoundForceScale 0.70 | elevation 1391\n"
    s = _replay("(-17.67, -399.27, 0.00)\n" + FIRE + bounce.format("fairway"))
    info = s.fire_info(s.fires)
    assert info["aim"] == (-17.67, -399.27) and info["landed"] == "fairway" and "rest_at" not in info
    assert s.altitude_ft == 1391
    s.apply(parse_events(_line(1, 1, 0))[0])
    assert "rest_at" in s.fire_info(s.fires)             # the shooter's score line: the ball stopped
    s = _replay(FIRE + bounce.format("pin"))
    assert s.fire_info(s.fires)["flag_hit"]
    # The first bounce names the landing, once: the ones after it are the ball rolling out.
    s = _replay(FIRE + bounce.format("sand") + bounce.format("fairway") + "Roll dist ft3.2\n")
    assert s.fire_info(s.fires)["landed"] == "sand" and s.kinds["material"] == 1
    rest = s.fire_info(s.fires)["rest_at"]
    time.sleep(0.01)
    s.apply(parse_events(_line(1, 1, 0))[0])
    assert s.fire_info(s.fires)["rest_at"] == rest


def test_skipping_hole_one_marks_a_late_start_until_the_next_round():
    s = GsproState()
    for ev in parse_events("Selected Course: paynes_valley_gsp\nLoading course Paynes Valley\nSkipping hole 1\n"):
        s.apply(ev)
    assert s.starts_late
    for ev in parse_events("End Round Button Click\nSelected Course: paynes_valley_gsp\n"):
        s.apply(ev)
    assert not s.starts_late


def test_the_altitude_gspro_plays_at_is_read_from_a_bounce_until_the_course_changes():
    s = GsproState()
    bounce = ("magnitude: 10.34195 | yForce 4.88229 | material TVGfairway | SoundMultiplier 0.3370993 | "
              "SoundForceScale 0.6741985 | elevation 2080\r\n")
    for ev in parse_events("Selected Course: wynn_gsp\n" + bounce):
        s.apply(ev)
    assert s.altitude_ft == 2080.0
    for ev in parse_events("Selected Course: cabotcliffs_gsp\n"):
        s.apply(ev)
    assert s.altitude_ft is None


def test_putting_mode_is_read_per_shot_fired():
    import time
    text = ("* ------- Shot Fired! ------- *\nLaunchExt Vars: sp 3.42, el 0\nLaunchExt - Putting Mode\n"
            "* ------- Shot Fired! ------- *\nLaunchExt - Regular Mode\n")
    s = GsproState()
    assert not s.logs_launch_mode
    impact = time.monotonic()
    base = s.fires
    assert s.putting_mode(base, impact) is None          # not logged yet
    evs = parse_events(text)
    assert [e.putting for e in evs if e.kind == "launch_mode"] == [True, False]
    assert [e.kind for e in evs[:3]] == ["shot_fired", "launch", "launch_mode"]
    for e in evs[:3]:
        s.apply(e)
    assert s.logs_launch_mode and s.putting_mode(base, impact) is True    # the fire after impact
    assert s.putting_mode(s.fires, impact) is True       # already tailed when impact was snapshotted
    for e in evs[3:]:
        s.apply(e)
    s._fire_at[1] -= 20                                   # the putt was 20 s ago
    assert s.putting_mode(1, time.monotonic()) is False  # so the shot after it, played as a full shot


def _replay(text):
    s = GsproState()
    for e in parse_events(text):
        s.apply(e)
    return s


FIRE = "Selecting shot for player: 0\n* ------- Shot Fired! ------- *\n"


def _line(hole, strokes, prev, player=0):
    return f"ActivePlayer: {player}  currentHole: {hole}  strokes: {strokes}  Previous Score: {prev}\n"


def test_the_score_line_adds_its_strokes_so_the_next_stroke_is_right():
    # Captured order: the tee shot settles, then "strokes: 1  Previous Score: 0". The player has 1, so
    # the next stroke is the 2nd (reading Previous Score alone left every stroke number one behind).
    s = _replay(FIRE + _line(4, 1, 0))
    assert s.strokes_before(0) == 1 and s.shot_number(0) == 2


def test_a_mulligan_with_a_negative_line_is_flagged_and_its_penalty_dropped():
    # Real log (Paynes Valley): tee shot onto the cart path, the OB penalty, then both taken back.
    s = _replay(FIRE + _line(8, 1, 0) + _line(8, 1, 1) + _line(8, -2, 2) + FIRE + _line(8, 1, 0))
    assert s.mulligan_fires == {1: "undo"} and s.penalties(0) == 0 and s.shot_number(0) == 2 and not s.pickups


def test_a_mulligan_with_no_negative_line_is_flagged_from_the_repeated_score():
    # Real log (Cabot Cliffs 12): the tee shot, then the re-hit's line repeats "Previous Score: 0".
    s = _replay(FIRE + _line(11, 1, 0) + FIRE + _line(11, 1, 0) + FIRE + _line(11, 1, 1))
    assert s.mulligan_fires == {1: "repeat"} and s.shot_number(0) == 3


def test_a_wrong_hole_correction_is_recorded_and_its_strokes_0_line_isnt_a_mulligan(caplog, tmp_path):
    # GSPro 4.x SetScore: a shot scored against another hole is taken off it, and the shooter's line
    # follows with strokes forced to 0 (repeating their last score).
    fixed = ("Extra shot counted on wrong hole. Score corrected.\n"
             "UnityEngine.Debug:LogWarning (object)\n" + _line(4, 0, 2))
    assert [e.kind for e in parse_events(fixed)] == ["wrong_hole", "state"]
    with caplog.at_level("WARNING"):
        s = _replay(FIRE + _line(4, 1, 0) + FIRE + _line(4, 1, 1) + FIRE + fixed)
    assert s.wrong_holes == [(0, 4)] and s.kinds["wrong_hole"] == 1 and not s.unparsed
    assert not s.mulligan_fires and s.penalties(0) == 0 and s.shot_number(0) == 3
    assert "wrong hole: player 0, hole 5" in caplog.text
    # Only the line straight after it: play goes on as usual, a later repeat still a mulligan.
    s = _replay(FIRE + _line(4, 1, 0) + FIRE + _line(4, 1, 1) + FIRE + fixed + FIRE + _line(4, 1, 2)
                + FIRE + _line(4, 1, 2))
    assert s.wrong_holes == [(0, 4)] and s.mulligan_fires == {4: "repeat"} and s.shot_number(0) == 4
    # Only its own strokes-0 line, and not one from after a reset: those score as usual.
    s = _replay(FIRE + _line(4, 1, 0) + "Extra shot counted on wrong hole. Score corrected.\n"
                + FIRE + _line(4, 1, 1))
    assert not s.wrong_holes and s.shot_number(0) == 3
    s = _replay(FIRE + _line(4, 1, 0) + "Extra shot counted on wrong hole. Score corrected.\n"
                + FIRE + _line(4, 0, 1, player=1))
    assert not s.wrong_holes
    s = _replay(FIRE + _line(4, 1, 0) + "Extra shot counted on wrong hole. Score corrected.\n"
                + "Shot counted on wrong hole, fixed\n" + _line(4, 0, 1))
    assert not s.wrong_holes
    s = _replay(FIRE + _line(4, 1, 0) + "Extra shot counted on wrong hole. Score corrected.\n")
    s._reset_round()
    s.apply(LogEvent("state", player=1, hole=0, score=0, strokes=0))
    assert not s.wrong_holes
    # One already in the log when the booth starts isn't warned of again.
    path = tmp_path / "output_log.txt"
    path.write_text(FIRE + _line(4, 1, 0) + fixed)
    caplog.clear()
    with caplog.at_level("WARNING"):
        GsproLogFollower(str(path))._prime()
    assert "wrong hole" not in caplog.text
    # Reworded, it's flagged for the health checks rather than missed.
    assert [e.kind for e in parse_events("Shot counted on wrong hole, fixed\n")] == ["unparsed"]


def test_a_pick_up_caps_the_hole_without_counting_penalties():
    # Real log (Cabot Cliffs 11, par 4): four strokes, then GSPro takes them back, writes 7 and adds
    # the conceding stroke: 8, a quad bogey. Not seven penalty strokes.
    text = FIRE + _line(10, 1, 0) + "".join(FIRE + _line(10, 1, n) for n in (1, 2, 3))
    s = _replay(text + _line(10, -4, 4) + _line(10, 7, 0) + _line(10, 1, 7))
    assert s.strokes_before(0) == 8 and s.penalties(0) == 0
    assert s.pickups == [(0, 10)] and s.picked_up(0, 10) and not s.mulligan_fires
    # Final on the conceding stroke, before any move to another hole: no scorecard read needed for it.
    assert s.hole_scores == {(0, 10): 8}
    # The hole replayed (a round restarted on this course): open again, not picked up.
    s = _replay(text + _line(10, -4, 4) + _line(10, 7, 0) + _line(10, 1, 7) + _line(11, 1, 0) + FIRE + _line(10, 1, 0))
    assert not s.picked_up(0, 10) and s.shot_number(0) == 2


def test_a_hole_conceded_on_the_tee_is_a_pick_up_not_penalties():
    # GSPro's ConcedeActivePlayer with no stroke taken (Dylan and Mom each conceded hole 15 on the tee,
    # 2026-11-16, "SCORE: 8" at their double-par setting): nothing to take back, the capped score, then
    # the conceding stroke.
    s = _replay(_line(14, 0, 0) + _line(14, 7, 0) + _line(14, 1, 7))
    assert s.strokes_before(0) == 8 and s.penalties(0) == 0
    assert s.tee_concedes == {(0, 14)} and s.picked_up(0, 14) and not s.pickups
    s = _replay(_line(14, 0, 0) + _line(14, 7, 0) + _line(14, 1, 7) + "Selecting shot for player: 0\n" + _line(15, 0, 0))
    assert s.hole_scores[(0, 14)] == 8
    # The hole replayed (a round restarted on this course) and conceded on the tee this time.
    s = _replay(FIRE + _line(14, 1, 0) + FIRE + _line(14, 1, 1) + "Selecting shot for player: 0\n" + _line(15, 0, 0)
                + _line(14, 0, 0) + _line(14, 7, 0) + _line(14, 1, 7))
    assert s.strokes_before(0) == 8 and s.penalties(0) == 0 and s.tee_concedes == {(0, 14)}
    # Replayed again, with a stroke this time: no longer conceded.
    for ev in parse_events(FIRE + _line(14, 1, 0)):
        s.apply(ev)
    assert not s.tee_concedes and not s.picked_up(0, 14)
    # A tee shot after a strokes-0 line is just the hole's first stroke.
    s = _replay(_line(14, 0, 0) + FIRE + _line(14, 1, 0))
    assert s.strokes_before(0) == 1 and s.penalties(0) == 0 and not s.pickups and not s.mulligan_fires


def test_a_tee_concede_from_before_the_booth_started_is_scored_on_the_next_hole(tmp_path):
    path = tmp_path / "output_log.txt"
    path.write_text("Selected Course: x_gsp\n" + _line(14, 0, 0) + _line(14, 7, 0) + _line(14, 1, 7))
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.tee_concedes == {(0, 14)} and f.state.primed_seen == {0}
    for e in parse_events(FIRE + _line(15, 1, 0)):
        f.state.apply(e)
    assert f.state.hole_scores[(0, 14)] == 8
    # The backlog ending between the concede's lines.
    path.write_text("Selected Course: x_gsp\n" + _line(14, 0, 0))
    f = GsproLogFollower(str(path))
    f._prime()
    for e in parse_events(_line(14, 7, 0) + _line(14, 1, 7)):
        f.state.apply(e)
    assert f.state.tee_concedes == {(0, 14)} and f.state.penalties(0) == 0
    # Or after it, with a tee shot struck since: that shot's score line is just its stroke.
    path.write_text("Selected Course: x_gsp\n" + _line(14, 0, 0) + FIRE)
    f = GsproLogFollower(str(path))
    f._prime()
    for e in parse_events(_line(14, 1, 0)):
        f.state.apply(e)
    assert not f.state.tee_concedes and not f.state.pickups and f.state.strokes_before(0) == 1


def test_a_pick_up_from_before_the_booth_started_can_still_reopen(tmp_path):
    path = tmp_path / "output_log.txt"
    path.write_text("Selected Course: x_gsp\n" + FIRE + _line(10, 1, 0)
                    + "".join(FIRE + _line(10, 1, n) for n in (1, 2, 3))
                    + _line(10, -4, 4) + _line(10, 7, 0) + _line(10, 1, 7))
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.picked_up(0, 10)
    for e in parse_events(_line(11, 1, 0) + FIRE + _line(10, 1, 0)):
        f.state.apply(e)
    assert not f.state.picked_up(0, 10) and f.state.shot_number(0) == 2


def test_penalty_surface_is_kept_per_shot():
    import time
    s = _replay(FIRE + "LaunchExt - Regular Mode\nPenalty Surface TVGsand, Spin71%, Speed 78%, VLA 100%\n"
                + _line(1, 1, 1))
    info = dict(s.fire_info(s.fire_of(s.fires, time.monotonic())))
    assert info.pop("rest_at")
    assert info == {"player": 0, "hole": 1, "putting": False, "penalty": "sand", "lie_cost": (71, 78), "score": 2}


def test_a_repeated_score_in_a_team_format_is_a_mulligan_only_when_it_repeats_the_players_last_shot():
    # Real log (Bethpage 4, scramble): Dan tees off twice before Derek; the first was taken back.
    text = "Standard Teammate Result Copy\n" + FIRE + _line(3, 1, 0) + FIRE + _line(3, 1, 0)
    assert _replay(text).mulligan_fires == {1: "repeat"}
    # Kiawah 12: Dan's ball found a penalty area (a line a stroke ahead, with no shot), Derek's was
    # picked, and Dan's next stroke repeats the penalty's line. Not a do-over.
    text = ("Standard Teammate Result Copy\n" + FIRE + _line(11, 1, 1, player=1) + _line(11, 1, 2, player=1)
            + "Selecting shot for player: 0\n" + FIRE + _line(11, 1, 2, player=0) + FIRE + _line(11, 1, 2, player=1))
    assert not _replay(text).mulligan_fires


# GSPro hands the clock over with "Next Player" and no new select block, so the player last selected
# isn't always the one swinging; the shooter's own score line follows each shot. (Paynes Valley, 2-ball)
NEXT = "Putt Out Mode\nNext Player\n"


def test_next_player_shots_and_hole_outs_go_to_the_shooter():
    s = _replay(
        _line(2, 1, 0, player=0) + "Selecting shot for player: 0\n" + NEXT
        + "* ------- Shot Fired! ------- *\nHole out !!! \n"      # player 1 holes out
        + _line(2, 1, 2, player=1)
    )
    assert s.hole_outs_of(1) == 1 and s.hole_outs_of(0) == 0
    assert s.fire_info(s.fires)["player"] == 1


def test_a_mulligan_after_a_handover_flags_the_shooters_own_swing():
    # Wes putts out (gimme) after Toby was last selected; Toby tees off, takes a mulligan (the repeated
    # score line) and re-hits. The mulligan is Toby's tee shot, not Wes's putt.
    s = _replay(
        _line(2, 1, 2, player=0) + "Selecting shot for player: 0\n" + NEXT
        + "* ------- Shot Fired! ------- *\n"                             # 1: Wes's putt
        + _line(2, 1, 2, player=1) + "Selecting shot for player: 1\n"
        + "Select Shot - active user ball is within Gimmie distance\n" + _line(2, 1, 3, player=1)
        + "* ------- Shot Fired! ------- *\n"                             # 2: Toby's tee shot
        + _line(3, 1, 0, player=0) + "Selecting shot for player: 0\n"
        + "* ------- Shot Fired! ------- *\n"                             # 3: the re-hit
        + _line(3, 1, 0, player=0)
    )
    assert s.mulligan_fires == {2: "repeat"}
    assert s.penalties(1) == 0 and s.penalties(0) == 0


def test_the_rounds_first_shot_is_credited_to_its_shooter():
    # The opening tee shot comes before any select block; its mulligan must still be found.
    s = _replay("* ------- Shot Fired! ------- *\n" + _line(0, 1, 0)
                + "Selecting shot for player: 0\n* ------- Shot Fired! ------- *\n" + _line(0, 1, 0))
    assert s.mulligan_fires == {1: "repeat"}


def test_material_records_where_each_shot_landed():
    s = GsproState()
    for line in ["ActivePlayer: 0  currentHole: 12  strokes: 1  Previous Score: 0",
                 " * ------- Shot Fired! ------- *", "LaunchExt - Regular Mode", _landing("concrete"),
                 "ActivePlayer: 0  currentHole: 12  strokes: 1  Previous Score: 1"]:
        for ev in parse_events(line):
            s.apply(ev)
    assert s.fire_info(s.fires)["landed"] == "concrete"


def test_a_kick_off_the_cart_path_is_a_fact():
    import asyncio
    from types import SimpleNamespace
    from commentator.engine import Engine

    s = GsproState()
    for line in [" * ------- Shot Fired! ------- *", _landing("concrete")]:
        for ev in parse_events(line):
            s.apply(ev)
    me = SimpleNamespace(gspro=s)
    facts = asyncio.run(Engine._kick_facts(me, s.fires, "rough", False, wait=0))
    assert facts and "cart path or rocks" in facts[0] and "rough" in facts[0]   # no round file: neither named
    assert asyncio.run(Engine._kick_facts(me, s.fires, "cart path", False, wait=0)) == []
    assert asyncio.run(Engine._kick_facts(me, s.fires, "rough", True, wait=0)) == []

    from commentator import round_file
    track = lambda kick: SimpleNamespace(landed_code=round_file.CONCRETE, rock_kick=kick)
    rocks = asyncio.run(Engine._kick_facts(me, s.fires, "rough", False, wait=0, track=track(True)))
    assert "rocks" in rocks[0] and "cart path" not in rocks[0]
    path = asyncio.run(Engine._kick_facts(me, s.fires, "rough", False, wait=0, track=track(False)))
    assert "the cart path" in path[0] and "rocks" not in path[0]


def test_a_4_0_out_of_bounds_is_called_on_its_own_shot():
    import asyncio
    from types import SimpleNamespace
    from commentator.engine import Engine
    from commentator.models import Shot

    # GSPro 4.0 (Josh, Paynes Valley 2): the penalty bump follows the shooter's own score line at once.
    s = GsproState()
    lines = ["ActivePlayer: 0  currentHole: 1  strokes: 0  Previous Score: 0",
             " * ------- Shot Fired! ------- *",
             "LaunchExt Vars: sp 142.37, el 13.66, az -0.42, ts 3968.65, sa 6.89, cy 222.29, id 15",
             "Physics Settings: Green Firmness 0     Fairway Firmness 0    Course Type 1",
             "LaunchExt - Regular Mode",
             'LM Type {"connectType":"Uneekor","LMType":"UNEEKOR EYEXO2"}',
             'LM Type {"connectType":"Uneekor","LMType":"UNEEKOREYEXO2"}',
             "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 0",
             "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 1"]
    for line in lines:
        for ev in parse_events(line):
            s.apply(ev)
    info = s.fire_info(s.fires)
    assert info["penalty_strokes"] == 1 and s.penalties(0) == 1
    assert info["physics"] == {"green_firmness": 0, "fairway_firmness": 0, "course_type": 1,
                               "launch_monitor": "UNEEKOR EYEXO2"}
    assert s.lm_connection == "Uneekor"
    me = SimpleNamespace(gspro=s)
    drive = Shot(ball_speed=142.4, vla=13.7, carry=222.3)
    facts, tag = asyncio.run(Engine._penalty_shot_facts(me, s.fires, drive, [], wait=0))
    assert tag == "out_of_bounds" and "out of bounds" in facts[0]
    assert asyncio.run(Engine._penalty_shot_facts(me, s.fires, drive, ["in_water"], wait=0)) == ([], None)
    s.fire_info(s.fires)["hazard"] = (1.0, 2.0, 3.0)
    facts, tag = asyncio.run(Engine._penalty_shot_facts(me, s.fires, drive, [], wait=0))
    assert tag == "in_hazard" and "penalty area" in facts[0]
    # Told only once a line saying it is on air.
    from commentator.models import Line, queue_line, settle_line
    me._pen_called = {}
    lines = [Line("a", "What a strike."), Line("b", "And that's out of bounds.")]
    Engine._hook_penalty_call(me, lines, s.fire_info(s.fires))
    assert me._pen_called == {} and not hasattr(lines[0], "_air_hooks")
    queue_line(lines[1])
    settle_line(lines[1], True)
    assert me._pen_called == {(0, 1): 1}
    # A clean shot: nothing to say.
    for ev in parse_events(" * ------- Shot Fired! ------- *\nActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 2"):
        s.apply(ev)
    assert asyncio.run(Engine._penalty_shot_facts(me, s.fires, drive, [], wait=0)) == ([], None)
    # GSPro's round file has the stroke's penalty entry: said with no wait on the log's.
    from commentator.round_file import Track
    import time
    oob = Track("x", 7, None, "Josh", 1, 2, 142.4, False, (0, 0, 0), None, None, penalty=True,
                penalty_kind="out of bounds")
    t0 = time.monotonic()
    facts, tag = asyncio.run(Engine._penalty_shot_facts(me, s.fires, drive, [], wait=5, track=oob))
    assert tag == "out_of_bounds" and time.monotonic() - t0 < 0.5
    # The log has the stroke counted but not where the ball went: the file's water entry says it.
    from dataclasses import replace as _re
    from types import SimpleNamespace as _NS
    counted = _NS(gspro=_NS(fire_info=lambda f: {"penalty_strokes": 1}))
    water = _re(oob, penalty_kind="water")
    facts, tag = asyncio.run(Engine._penalty_shot_facts(counted, 1, drive, [], wait=0, track=water))
    assert tag == "in_hazard" and "out of bounds" not in facts[0]


def test_a_tree_hit_is_logged_on_its_shot_and_called_by_its_height():
    from types import SimpleNamespace
    from commentator.engine import Engine
    from commentator.models import Shot

    # Dan's approach on Tobacco Road 9, then a topped ball that ran into a bush. The roll line can
    # come glued to a garbled one; it still marks the ball at rest.
    s = GsproState()
    for line in [" * ------- Shot Fired! ------- *", "LaunchExt - Regular Mode",
                 " ** Leaves hitTime, 1.53 , HitCount 1, Penalty 33.9% , Accumulated penalty 33.9% ",
                 "Using Material TVGdeeprough", "LM Type \ua212Roll dist ft9.689",
                 " * ------- Shot Fired! ------- *", " * Leaves pas thru at hit 1",
                 " ** Leaves hitTime, 1.84 , HitCount 1, Penalty 18.2% , Accumulated penalty 18.2% ",
                 " ** Leaves hitTime, 2.10 , HitCount 2, Penalty 10.0% , Accumulated penalty 26.4% "]:
        for ev in parse_events(line):
            s.apply(ev)
    first, second = s.fire_info(s.fires - 1), s.fire_info(s.fires)
    assert first["leaves"] == [(1.53, 1, 33.9, 33.9)] and "rest_at" in first
    assert len(second["leaves"]) == 2 and second["leaves_pass"] == 1 and "rest_at" not in second

    me = SimpleNamespace(gspro=s, _raw_yards=Engine._raw_yards)
    me._foliage_fact = lambda *a: Engine._foliage_fact(me, *a)
    approach = Shot(ball_speed=112.15, vla=18.43, total_spin=2992, spin_axis=-1.69, carry=171.77)
    fact = Engine._tree_facts(me, s.fires - 1, approach, 0.0)[0]
    assert "high up in a tree" in fact and "once" in fact and "34%" in fact
    topped = Shot(ball_speed=122, vla=-5.9, total_spin=1500, spin_axis=0, carry=1)
    fact = Engine._tree_facts(me, s.fires, topped, 0.0)[0]
    assert "as it came down" in fact and "2 times" in fact and "26%" in fact
    assert Engine._tree_facts(me, s.fires, Shot(putter=True), 0.0) == []



def test_the_pins_gspro_logs_setting_holes_up_are_kept_once_each():
    text = ("SCM_ShotWPPos0: (964.25, 118.86, 261.91) pinPos: (854.80, 113.04, 138.12)\n" * 2
            + "SCM_ShotWPPos0: (1.0, 2.0, 3.0) ShotWPPos1: (4.0, 5.0, 6.0) pinPos: (-12.50, 40.91, -1211.35)\n"
            + '[{"active":true,"played":true,"par":4,"pinPos":{"x":0.0,"y":1.0,"z":300.0}}]\n')
    assert build_state(text).pins == [(854.8, 113.04, 138.12), (-12.5, 40.91, -1211.35)]


def test_a_bush_gspro_names_is_called_a_bush_whatever_its_modelled_height():
    from types import SimpleNamespace
    from commentator.engine import TREE_LOW_CALLS, Engine
    from commentator.models import Shot

    # GSPro 4.0 (the sim, Nov 3): the bush line comes with the leaves line on the same shot.
    s = GsproState()
    for line in [" * ------- Shot Fired! ------- *", "LaunchExt - Regular Mode",
                 "Penalty Surface TVGrough, Spin80%, Speed 94%, VLA 100%", "Bush penalty applied",
                 " ** Leaves hitTime, 1.53 , HitCount 1, Penalty 34.0% , Accumulated penalty 34.0% "]:
        for ev in parse_events(line):
            s.apply(ev)
    assert s.fire_info(s.fires)["bush"] is True
    me = SimpleNamespace(gspro=s, _raw_yards=Engine._raw_yards, cfg=SimpleNamespace(
        commentary=SimpleNamespace(language="en")))
    me._foliage_fact = lambda *a: Engine._foliage_fact(me, *a)
    # Modelled high up (the tree test's approach): GSPro's word wins.
    approach = Shot(ball_speed=112.15, vla=18.43, total_spin=2992, spin_axis=-1.69, carry=171.77)
    fact = Engine._tree_facts(me, s.fires, approach, 0.0)[0]
    assert "a bush about" in fact and "high up in a tree" not in fact and "34%" in fact
    me.gspro.fire_of = lambda fires0, impact: s.fires
    assert Engine._tree_hit_logged(me, 0, 0.0, approach)[1] == TREE_LOW_CALLS


def test_the_cup_lines_say_how_each_ball_met_the_cup():
    # From the sim (Josh, Owl's Nest): a lip-out on 8, a putt holed dead centre, one that caught the
    # edge on the way in, one that burned the edge with too much pace, and a chip off the flagstick.
    fired = " * ------- Shot Fired! ------- *"
    s = GsproState()
    shots = [
        ["LaunchExt - Putting Mode", "Distance to cup = 46mm, time:281763.3", "Cup capture Lip Out", "Roll dist ft37.991"],
        ["LaunchExt - Putting Mode", "Distance to cup = 12mm, time:2522.16", "Hole out !!! ",
         "Lip In Launched. Source = 2", "Roll dist ft11.431"],
        ["LaunchExt - Putting Mode", "Distance to cup = 47mm, time:2522.16", "Hole out !!! ",
         "Lip In Launched. Source = 2", "Roll dist ft4.8"],
        ["LaunchExt - Putting Mode", "Distance to cup = 52mm, time:1.0",
         "Cup capture no action. Ball speed to high or Lip out active", "Roll dist ft11.677"],
        ["LaunchExt - Regular Mode", "Cup hit off Center 1330.143", "Distance to cup = 28mm, time:263091.3",
         "Flag hit & no capture, time:263091.3", "Roll dist ft48.470"],
        ["LaunchExt - Regular Mode", "Cup hit off Center 1539.6", "Roll dist ft20.0"],
    ]
    for shot in shots:
        for line in [fired, *shot]:
            for ev in parse_events(line):
                s.apply(ev)
    first = s.fires - len(shots) + 1
    assert [s.cup_of(first + i) for i in range(len(shots))] == \
        ["lip_out", None, "lip_in", "lip_out", "flagstick", None]
    assert s.cup_of(None) is None


def test_wood_is_a_tree_unless_met_at_ground_level_where_the_ball_came_down():
    import asyncio
    from types import SimpleNamespace
    from commentator.engine import Engine
    from commentator.models import Shot

    def bounce(descent):
        return (f"Force 19.23|| SurfMul 1.41|| BallSpeed 38.32|| AngleSpeedBounce 0.62|| descent angle {descent}"
                f"|| ExitAngle 45.7")

    # From the sim: a trunk; leaves then wood coming down; wood met where the ball came down.
    s = GsproState()
    for line in [" * ------- Shot Fired! ------- *", bounce("0.0"), _landing("wood"),
                 " * ------- Shot Fired! ------- *",
                 " ** Leaves hitTime, 1.05 , HitCount 1, Penalty 11.4% , Accumulated penalty 11.4% ",
                 bounce("36.8"), _landing("wood"),
                 " * ------- Shot Fired! ------- *", bounce("0.0"), _landing("wood")]:
        for ev in parse_events(line):
            s.apply(ev)
    trunk, leafy, bridge = s.fires - 2, s.fires - 1, s.fires
    assert s.fire_info(trunk)["descent"] == 0.0
    assert s.tree_wood(trunk, 9.2, 53.1) and s.tree_wood(trunk, 1.8, 20.5)   # a trunk, rising or at its base
    assert s.tree_wood(leafy, 42.5, 71.8) and s.tree_wood(leafy)
    assert not s.tree_wood(bridge, 86.9, 97.8)   # descent 0.0 too, but met where it came down: steps
    assert s.tree_wood(trunk) and s.tree_wood(bridge, None, 97.8)   # no carry read: wood is taken as a tree

    me = SimpleNamespace(gspro=s, _raw_yards=Engine._raw_yards)
    me._foliage_fact = lambda *a: Engine._foliage_fact(me, *a)
    shot = Shot(ball_speed=54.8, vla=36.4, total_spin=8499, spin_axis=-6.1, carry=53.1)
    assert asyncio.run(Engine._kick_facts(me, trunk, "rough", False, wait=0, wood_tree=True)) == []
    assert "bridge" in asyncio.run(Engine._kick_facts(me, bridge, "rough", False, wait=0, wood_tree=False))[0]
    fact = Engine._tree_facts(me, trunk, shot, 0.0, "", True)
    assert len(fact) == 1 and "wood of a tree" in fact[0]
    facts = Engine._tree_facts(me, leafy, shot, 0.0, "", True)
    assert len(facts) == 2 and "then struck the wood" in facts[1]
    assert Engine._tree_facts(me, bridge, shot, 0.0) == []


SCRAMBLE = "tests/data/gspro_scramble_sample.txt"


def test_a_scramble_pick_is_read_and_the_dropped_ball_takes_the_picked_one():
    # A real two-player scramble hole: player 1's drive (fairway) was picked over player 0's (deep
    # rough), then player 0's approach (green) over player 1's (fairway), then a putt inside the gimme.
    s = GsproState()
    text = _as_3_59(open(SCRAMBLE).read()).splitlines(keepends=True)
    for ev in parse_events("".join(text[:24])):    # through the first pick
        s.apply(ev)
    assert s.team_scores and s.pick == (1, 0) and s.teammates == {frozenset((0, 1))}
    assert s.pick_stroke() == 1
    assert s.dropped_by == {0: 1}
    assert s.lie_of(0) == "fairway" and s.to_pin_by[0] == s.to_pin_by[1] == 125.4661
    for ev in parse_events("".join(text[24:])):
        s.apply(ev)
    assert s.pick == (0, 0) and s.dropped_by == {0: 1, 1: 2}
    # Each stroke's ball the team played on, the last one the putt GSPro picked inside the circle.
    assert {n: s.fire_info(n).get("picked") for n in range(1, 7)} == {
        1: False, 2: True, 3: True, 4: False, 5: True, 6: False}
    # The team's final score copied onto the partner after the gimme is not a penalty stroke.
    assert s.penalties(1) == 0 and not s._penalties


def test_one_teams_finish_doesnt_hide_another_teams_penalty():
    s = GsproState()
    s.team_scores, s.teammates = True, {frozenset((0, 1)), frozenset((2, 3))}
    s.hole_scores[(0, 0)] = 4   # team 0-1 is done on the hole
    for ev in [LogEvent("state", player=2, hole=0, score=2, strokes=1),
               LogEvent("state", player=2, hole=0, score=3, strokes=1),   # water: a bump with no shot
               LogEvent("state", player=1, hole=0, score=4, strokes=1)]:  # the partner's final-score copy
        s.apply(ev)
    assert s.penalties(2) == 1 and s.penalties(1) == 0


def test_in_a_scramble_the_putt_that_holed_is_the_teams_and_the_partners_miss_is_not():
    s = GsproState()
    for ev in [LogEvent("shot_fired"), LogEvent("state", player=0, hole=0, score=1, strokes=1),
               LogEvent("shot_fired"), LogEvent("state", player=1, hole=0, score=1, strokes=1),
               LogEvent("select", player=1), LogEvent("team_copy", player=0),
               LogEvent("shot_fired"), LogEvent("state", player=0, hole=0, score=2, strokes=1),
               LogEvent("shot_fired"), LogEvent("hole_out"), LogEvent("state", player=1, hole=0, score=2, strokes=1)]:
        s.apply(ev)
    assert [s.fire_info(n).get("picked") for n in range(1, 5)] == [False, True, False, True]


def test_the_pick_screen_lists_the_teams_balls_until_the_pick():
    s = GsproState()
    events = parse_events("* ------- Shot Fired! ------- *\n"
                          "ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n"
                          "* ------- Shot Fired! ------- *\n"
                          "ActivePlayer: 1  currentHole: 0  strokes: 1  Previous Score: 0\n"
                          "SelectShotToUse\n")
    assert events[-1].kind == "pick_screen"
    for ev in events:
        s.apply(ev)
    assert s.pick_screens == 1 and s.pick_screen_up and s.pick_balls == {0: 1, 1: 2}
    s.apply(LogEvent("select", player=0))
    assert not s.pick_screen_up
    # A four-player team: the copies linked the picked player to each partner, never partner to partner.
    s.teammates = {frozenset((0, 1)), frozenset((0, 2)), frozenset((0, 3))}
    for p in range(4):
        s.apply(LogEvent("shot_fired"))
        s.apply(LogEvent("state", player=p, hole=0, score=2, strokes=1))
    s.apply(LogEvent("pick_screen"))
    assert s.pick_balls == {0: 3, 1: 4, 2: 5, 3: 6}


def test_a_solo_hole_out_is_not_a_pick():
    s = GsproState()
    for ev in [LogEvent("shot_fired"), LogEvent("hole_out"), LogEvent("state", player=0, hole=0, score=1, strokes=1)]:
        s.apply(ev)
    assert "picked" not in s.fire_info(1)


def test_a_solo_select_line_is_not_a_scramble():
    s = _replay("Selecting shot for player: 0\nLogging tdist: 100 and ActiveGameGimmieDistance: 1.22\n"
                + FIRE + _line(0, 1, 0))
    assert not s.team_scores and s.pick is None and not s.dropped_by


def _round_scores(path):
    """Each ended round's finished-hole scores, (course, {(index, 1-based hole): strokes})."""
    s, out = GsproState(), []
    for ev in parse_events(open(path, errors="replace").read()):
        s.apply(ev)
        if ev.kind == "end_round":
            out.append((s.course, {(i, h + 1): v for (i, h), v in s.last_hole_scores.items()}))
    return out


def test_finished_holes_are_scored_from_the_log_as_gspro_counts_them():
    # Real rounds (trimmed to the lines the parser reads), checked against GSPro's own final cards.
    # The scorecard OCR missed a cell on each of these: the conceded 6 on Riviera's 16 (and the
    # picked-up 9 on 17), and the 6 on Cabot's 11.
    riviera, pine, cabot = _round_scores("tests/data/gspro_log_hole_scores.txt")
    assert riviera[0] == "riviera_gsp"
    assert [riviera[1][(1, h)] for h in (16, 17, 18)] == [6, 9, 8]   # a gimmie, a pick-up, a gimmie
    assert [riviera[1][(0, h)] for h in (16, 17, 18)] == [4, 6, 8]
    # A scramble: the team score once the ball drops (not the teammate-check lines after it), on the
    # index whose line followed; the round takes the side's score from either partner.
    team = {h: v for (_, h), v in pine[1].items()}
    assert sorted(team) == list(range(1, 10)) and len(pine[1]) == 9 and sum(team.values()) == 36
    # Best ball, mulligans re-hit with the score line repeated.
    assert [cabot[1][(0, h)] for h in range(10, 19)] == [4, 6, 3, 4, 4, 6, 4, 4, 9]
    assert sum(v for (i, _), v in cabot[1].items() if i == 1) == 39


def test_a_stroke_taken_back_reopens_a_finished_hole():
    s = GsproState()
    for ev in [LogEvent("state", player=0, hole=0, score=0, strokes=0), LogEvent("shot_fired"),
               LogEvent("state", player=0, hole=0, score=1, strokes=1), LogEvent("shot_fired"),
               LogEvent("hole_out"), LogEvent("state", player=0, hole=0, score=2, strokes=1)]:
        s.apply(ev)
    assert s.hole_scores == {(0, 0): 2}
    s.apply(LogEvent("state", player=0, hole=0, score=1, strokes=-1))   # a mulligan of the holed putt
    assert s.hole_scores == {}
    for ev in [LogEvent("shot_fired"), LogEvent("state", player=0, hole=0, score=2, strokes=1),
               LogEvent("gimmie"), LogEvent("state", player=0, hole=0, score=3, strokes=1)]:
        s.apply(ev)
    assert s.hole_scores == {(0, 0): 3}
    s.apply(LogEvent("end_round"))
    assert s.hole_scores == {} and s.last_hole_scores == {(0, 0): 3}


def test_a_pick_up_on_the_last_hole_is_settled_when_the_round_completes():
    s = GsproState()
    for ev in [LogEvent("state", player=0, hole=8, score=0, strokes=0)] + [
            e for n in range(1, 9) for e in (LogEvent("shot_fired"), LogEvent("state", player=0, hole=8, score=n, strokes=1))] + [
            LogEvent("state", player=0, hole=8, score=0, strokes=-8), LogEvent("state", player=0, hole=8, score=8, strokes=8)]:
        s.apply(ev)
    # (no conceding stroke logged after the capped score)
    assert s.picked_up(0, 8) and s.hole_scores == {}
    s.apply(LogEvent("round_complete"))
    assert s.hole_scores == {(0, 8): 8}


def test_a_holed_shot_replayed_with_the_score_repeated_reopens_the_hole():
    s = GsproState()
    for ev in [LogEvent("state", player=0, hole=0, score=0, strokes=0), LogEvent("shot_fired"),
               LogEvent("state", player=0, hole=0, score=1, strokes=1), LogEvent("shot_fired"),
               LogEvent("hole_out"), LogEvent("state", player=0, hole=0, score=2, strokes=1),
               LogEvent("shot_fired"), LogEvent("state", player=0, hole=0, score=2, strokes=1)]:
        s.apply(ev)
    assert s.hole_scores == {}


def test_a_hole_finished_before_the_booth_started_can_still_reopen(tmp_path):
    path = tmp_path / "output_log.txt"
    path.write_text("Selected Course: x_gsp\nActivePlayer: 0  currentHole: 0  strokes: 0  Previous Score: 0\n"
                    " * ------- Shot Fired! ------- *\nActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 0\n"
                    " * ------- Shot Fired! ------- *\nHole out !!! \n"
                    "ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 1\n")
    f = GsproLogFollower(str(path))
    f._prime()
    assert f.state.hole_scores == {(0, 0): 2}
    for ev in [LogEvent("shot_fired"), LogEvent("state", player=0, hole=0, score=2, strokes=1)]:
        f.state.apply(ev)                                  # replayed with the score repeated
    assert f.state.hole_scores == {}
    f._prime()
    f.state.apply(LogEvent("state", player=0, hole=0, score=1, strokes=-1))   # or taken back explicitly
    assert f.state.hole_scores == {}


def test_a_scramble_pick_inside_the_gimme_circle_concedes_the_picked_balls_stroke():
    # Pine Valley, 10/20: both partners putt, then GSPro picks player 0's ball (the first putt), which
    # sits inside the circle. That putt's own watch had long since settled as a miss.
    s = _replay(
        _line(1, 1, 3, player=0) + "Putt Out Mode\n* ------- Shot Fired! ------- *\n"
        + _line(1, 1, 3, player=1)
        + "Selecting shot for player: 0\n"
        "Logging tdist: 0.2899483 and ActiveGameGimmieDistance: 1.22\n"
        "Select Shot - active user ball is within Gimmie distance\n"
        + _line(1, 1, 4, player=0)
        + "SelectShotCopyScoreToTeammates = true\nSelect Shot - Marking teamats as gimmie distance\n"
        + _line(1, 1, 4, player=1)
    )
    assert s.pick_gimmes == [(0, 1)]
    assert s.fire_info(1).get("left") is None   # player 1's putt: lifted
    s = _replay("* ------- Shot Fired! ------- *\n" + _line(1, 1, 3, player=0) + "Putt Out Mode\n"
                "* ------- Shot Fired! ------- *\n" + _line(1, 1, 3, player=1) + "Selecting shot for player: 0\n"
                "Logging tdist: 0.2899483 and ActiveGameGimmieDistance: 1.22\n"
                "Select Shot - active user ball is within Gimmie distance\n")
    assert s.fire_info(1).get("left") == 0.2899483 and "left" not in s.fire_info(2)   # the picked putt's 0.29 m


def test_an_ordinary_gimmie_is_not_a_pick():
    s = _replay(FIRE + _line(1, 1, 3) + "Logging tdist: 0.5 and ActiveGameGimmieDistance: 1.22\n"
                "Select Shot - active user ball is within Gimmie distance\n" + _line(1, 1, 4))
    assert s.gimmies_by == {0: 1} and s.pick_gimmes == []
    assert s.fire_info(1).get("left") == 0.5   # how far the conceded putt was


# ---- ball positions, aim clicks and the hole layout ------------------------------------------

SHOT = "* ------- Shot Fired! ------- *\n"
LAYOUT = ('[{"active":true,"played":true,"par":4,"pinPos":{"x":10.0,"y":1.0,"z":300.0},'
          '"teePos":{"x":0.0,"y":2.0,"z":0.0},"ShotWPPos0":{"x":5.0,"y":0.0,"z":200.0}},'
          '{"active":false,"played":false,"par":3,"pinPos":{"x":0.0,"y":0.0,"z":0.0},'
          '"teePos":{"x":50.0,"y":2.0,"z":0.0},"ShotWPPos0":{"x":0.0,"y":0.0,"z":0.0}}]\n')


def test_each_shot_takes_the_position_and_aim_logged_since_the_last():
    s = _replay(
        "(12.5, 100.0, 0.0)\n" + SHOT + _line(0, 1, 0)          # the tee shot: aimed, but no setup block
        + "Selecting shot for player: 0\nData for selected player: X 5.5 Y 1.25 Z 210.0\n"
        + "Logging tdist: 90.1 and ActiveGameGimmieDistance: 1.22\n" + SHOT + _line(0, 1, 1)
        + SHOT + _line(0, 1, 2)                                  # a stroke with no fresh setup block
        + "Data for selected player: X 9.0 Y 1.0 Z 299.0\nHole out !!! \n" + _line(0, 1, 3)
        + "(0.0, 50.0, 0.0)\n" + SHOT + _line(1, 1, 0) + "Round Is Complete\n" + LAYOUT)
    assert [s.fire_info(n).get("start") for n in (1, 2, 3, 4)] == [None, (5.5, 1.25, 210.0), None, None]
    assert [s.fire_info(n).get("aim") for n in (1, 2, 3, 4)] == [(12.5, 100.0), None, None, (0.0, 50.0)]
    assert s.layouts == 1 and s.layout_holes[0] == {
        "par": 4, "played": True, "tee": (0.0, 2.0, 0.0), "pin": (10.0, 1.0, 300.0), "waypoint": (5.0, 0.0, 200.0)}
    assert s.layout_holes[1]["pin"] is None and not s.layout_holes[1]["played"]


def test_a_shots_aim_is_known_at_impact_before_and_after_its_shot_fired_is_logged():
    import time

    s = _replay("(12.5, 100.0, 0.0)\n")
    assert s.aim_of(0, time.monotonic()) == (12.5, 100.0)     # the click still waiting for its shot
    s = _replay("(12.5, 100.0, 0.0)\n" + SHOT)
    assert s.aim_of(0, time.monotonic()) == (12.5, 100.0)     # on its Shot Fired
    assert s.aim_of(1, time.monotonic() + 10) is None          # the next shot wasn't aimed


def _rest(player, x, z, tdist):
    return (f"Selecting shot for player: {player}\nData for selected player: X {x} Y 1.0 Z {z}\n"
            f"Logging tdist: {tdist} and ActiveGameGimmieDistance: 1.22\n")


def test_in_a_group_each_shot_starts_where_its_own_players_ball_stopped():
    # Paynes Valley, 10/23, three players: GSPro logs where the shooter's ball stopped right after their
    # shot, so the block before a fire is usually someone else's ball.
    s = _replay(
        SHOT + _line(0, 1, 0, player=1) + _rest(1, 864.9, 237.2, 99.7)       # 1: Corey drives
        + SHOT + _line(0, 1, 0, player=2) + _rest(2, 944.6, 207.9, 113.8)    # 2: Paul drives
        + SHOT + _line(0, 1, 0, player=0) + _rest(0, 909.7, 239.5, 115.3)    # 3: Josh drives
        + "Next Player\n" + SHOT + _line(0, 1, 1, player=0) + _rest(0, 849.0, 136.9, 6.0)   # 4: Josh
        + "Next Player\n" + SHOT + _line(0, 1, 1, player=2) + _rest(2, 847.4, 151.0, 14.8)  # 5: Paul
        + SHOT + _line(1, 1, 0, player=0) + _line(1, -1, 1, player=0) + _rest(0, 868.2, 510.3, 7.1)  # 6: taken back
        + SHOT + _line(1, 1, 0, player=0))                                   # 7: the mulligan's re-hit
    starts = [s.fire_info(n).get("start") for n in range(1, 8)]
    assert starts == [None, None, None, (909.7, 1.0, 239.5), (944.6, 1.0, 207.9), None, (868.2, 1.0, 510.3)]
    assert s.fire_info(5).get("to_pin") == 113.8 and "to_pin" not in s.fire_info(1)


def test_aim_offset_scales_the_minimap_to_the_distance():
    assert aim_offset(0.0, -338.0, 150.0) == (0.0, 0.0)          # on the ball
    along, right = aim_offset(67.7, 339.0, 200.0)                # at the pin, a tenth of the span right
    assert abs(along - 200.0) < 1e-9 and abs(right - 20.0) < 1e-9


def _york_water_drive() -> GsproState:
    # GSPro 4.0 (York hole 2): a drive splashes ("Water splash effect played", 4.0's only splash line);
    # re-teed, GSPro scores no penalty for it.
    s = GsproState()
    for e in parse_events("ActivePlayer: 0  currentHole: 0  strokes: 1  Previous Score: 3\n"
                          " * ------- Shot Fired! ------- *\n"
                          "Water splash effect played at position: (1262.70, 41.96, 1345.45), impact speed 8.7\n"
                          "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 0\n"):
        s.apply(e)
    return s


def _play(s: GsproState, *lines: str) -> None:
    for line in lines:
        for e in parse_events(line):
            s.apply(e)


def test_a_penalty_gspro_left_out_counts_on_every_later_score_line():
    s = _york_water_drive()
    assert s.wet(0) and s.strokes_before(0) == 1 and s.penalties(0) == 0
    s.add_penalty(0, 1)
    assert (s.shot_number(0), s.penalties(0), s.stroke_shift(0, 2), s.stroke_shift(0, 1)) == (3, 1, 1, 0)
    _play(s, " * ------- Shot Fired! ------- *", "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 1",
          " * ------- Shot Fired! ------- *", "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 2")
    assert (s.strokes_before(0), s.penalties(0)) == (4, 1)


def test_an_added_penalty_goes_with_a_mulligan_of_the_wet_ball():
    s = _york_water_drive()
    s.add_penalty(0, 1)
    _play(s, "ActivePlayer: 0  currentHole: 1  strokes: -1  Previous Score: 1",
          " * ------- Shot Fired! ------- *", "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 0")
    assert (s.strokes_before(0), s.penalties(0), s.stroke_shift(0, 2)) == (1, 0, 0)


def test_an_added_penalty_isnt_counted_twice_when_gspro_scores_it_late():
    s = _york_water_drive()
    s.add_penalty(0, 1)
    _play(s, "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 1",   # GSPro's own bump after all
          " * ------- Shot Fired! ------- *", "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 2")
    assert (s.strokes_before(0), s.penalties(0), s.stroke_shift(0, 3)) == (3, 1, 0)
    assert s.stroke_shift(0, 2) == 1   # a read of GSPro's number from before it scored it


def test_an_added_penalty_goes_with_a_mulligan_logged_as_a_repeated_score():
    s = _york_water_drive()
    s.add_penalty(0, 1)
    _play(s, " * ------- Shot Fired! ------- *", "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 0")
    assert (s.strokes_before(0), s.penalties(0), s.stroke_shift(0, 2)) == (1, 0, 0)
    assert s.fire_info(s.fires)["score"] == 1


def test_a_replayed_hole_starts_without_the_penalty_the_booth_added():
    s = _york_water_drive()
    s.add_penalty(0, 1)
    _play(s, " * ------- Shot Fired! ------- *", "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 1",
          " * ------- Shot Fired! ------- *", "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 2",
          " * ------- Shot Fired! ------- *", "ActivePlayer: 0  currentHole: 1  strokes: 1  Previous Score: 0")
    assert (s.strokes_before(0), s.penalties(0), s.fire_info(s.fires)["score"]) == (1, 0, 1)


def test_the_player_menu_opened_partway_is_counted_once_and_not_at_the_setup():
    # Round 1692: the same block of Unity warnings at each player added or removed; the setup screen's
    # player list logs it too, before the first shot.
    burst = ("The referenced script on this Behaviour (Game Object '<null>') is missing!\n"
             + "The referenced script on this Behaviour (Game Object 'Item Label') is missing!\n" * 2) * 24
    s = GsproState()
    for ev in parse_events("Selected Course: riviera_gsp\n" + burst + "Loading course Riviera\n"
                           " * ------- Shot Fired! ------- *\n"
                           "ActivePlayer: 0  currentHole: 4  strokes: 1  Previous Score: 4\n" + burst[:900]):
        s.apply(ev)
    for ev in parse_events(burst[900:]):                    # the rest of it, read on the next poll
        s.apply(ev)
    assert (s.player_menus, s.menu_hole) == (1, 4)
    for ev in parse_events("ActivePlayer: 0  currentHole: 5  strokes: 1  Previous Score: 0\n" + burst):
        s.apply(ev)
    assert (s.player_menus, s.menu_hole) == (2, 5)
    for ev in parse_events("End Round Button Click\nSelected Course: bethpage_black_v2_gsp\n" + burst):
        s.apply(ev)
    assert s.player_menus == 2


def test_a_4x_launch_line_is_kept_on_its_shot_and_the_score_line_credits_it():
    # Real GSPro 4.1 lines: the launch is logged right after "Shot Fired", its shooter after the ball stops.
    s = _replay(FIRE + "LaunchExt Vars: sp 132.69, el 14.22, az 4.76, ts 2774.93, sa 4.05, cy 0, id 15\n"
                "LaunchExt - Regular Mode\n" + _line(0, 1, 0, player=1))
    info = s.fire_info(s.fires)
    assert info["launch"] == {"sp": 132.69, "el": 14.22, "az": 4.76, "ts": 2774.93, "sa": 4.05}
    assert info["player"] == 1 and info["putting"] is False and not s.unparsed


def test_a_rounds_log_excerpt_starts_at_its_courses_selection_or_load():
    from commentator.fixtures import last_round

    load = "Loading Course file C:/Courses/x_gsp/x_gsp.gkd"
    text = "\n".join(["Selected Course: old_gsp", "End Round Button Click", "Selected Course: x_gsp", load, "a",
                      load, "Round Is Complete", "End Round Button Click"])
    assert last_round(text)[0] == "Selected Course: x_gsp"
    text = "\n".join(["Selected Course: old_gsp", "End Round Button Click", load, "a", "End Round Button Click"])
    assert last_round(text)[0] == load   # a tournament: no selection logged
    other = "Loading Course file C:/Courses/y_gsp/y_gsp.gkd"
    text = "\n".join(["Selected Course: y_gsp", other, "Selected Course: x_gsp", load, "a", "End Round Button Click"])
    assert last_round(text)[0] == "Selected Course: x_gsp"   # not the course clicked and backed out of


def test_a_saved_log_excerpt_is_the_last_rounds_gspro_session_only():
    from commentator.fixtures import check_log, excerpt

    load = "Loading Course file C:/Courses/a_gsp/a_gsp.gkd"
    text = "\n".join(["GSPro Version: 3.1.6.20", "Selected Course: a_gsp", load, "SGT Sync()",   # GSPro crashed
                      "GSPro Version: 4.1.9", "Selected Course: a_gsp", load, "End Round Button Click", ""])
    out = excerpt(text)
    assert out.startswith("GSPro Version: 4.1.9\n") and "3.1.6" not in out and "SGT" not in out
    assert "Version" not in excerpt(text.split("GSPro Version: 4.1.9\n")[1] + "GSPro Version: 4.2\n")   # a later one's
    # A library path holding another line separator is one line, as GSPro's log has it.
    tour = "GSPro Version: 4.1.9\nLoading Course file D:/Library\u2028West/Courses/riviera/riviera.gkd\nEnd Round Button Click\n"
    assert "riviera/riviera.gkd" in excerpt(tour)
    assert not any("'course'" in p for p in check_log(tour))


def test_a_saved_log_excerpt_keeps_only_the_course_files_folder_and_name():
    from commentator.fixtures import check_log, excerpt

    line = "Loading Course file C:\\Users\\Jane Doe\\GSPro\\Courses/Riviera_GSP/Riviera_GSP.gsprou6"
    out = excerpt(line + "\nEnd Round Button Click\n")
    assert "Jane" not in out and "Doe" not in out
    assert "Doe" not in excerpt("  " + line + "\nEnd Round Button Click\n")   # indented
    for cut in ("C:\\Users\\Jane Doe\\GSPro", "D:\\Profiles\\Jane Doe\\GSPro"):   # a log cut off mid-path
        assert "Doe" not in excerpt(f"Loading Course file {cut}")
        assert [e for e in parse_events(f"Loading Course file {cut}") if e.kind == "course_file"] == []
    assert "Loading Course file C:/GSPro/Courses/Riviera_GSP/Riviera_GSP.gsprou6" in out
    assert [e.course for e in parse_events(out) if e.kind == "course_file"] == ["riviera_gsp"]
    # A tournament's load stands for the selection every fixture round has.
    assert not any("'course'" in p for p in check_log(line + "\nEnd Round Button Click\n"))
