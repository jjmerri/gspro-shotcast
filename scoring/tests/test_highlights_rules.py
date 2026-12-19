"""The shared highlight rules on plain dicts (roundlocker_scoring.highlights): what RoundLocker Cloud picks a
round's reel with. The app's own tests check the same rules pick as its highlights.py does."""
from roundlocker_scoring import highlights as H


def shot(i, player, hole, n, ts, **kw):
    base = {"id": i, "player": player, "hole": f"Hole {hole}, par 4", "shot_number": n, "ts": ts,
            "session_id": 1, "gimme_yards": 1.0, "tags": "[]"}
    return base | kw


ROUND = [
    shot(1, "a", 1, 1, 100.0, lie_before="tee", total_yards=250),
    shot(2, "a", 1, 2, 130.0, lie_before="fairway", to_pin_yards=150, finish_yards=1.5),   # stuffed: 8
    shot(3, "a", 1, 3, 160.0, is_putt=1, lie_before="green", to_pin_yards=1.5, outcome="holed"),
    shot(4, "b", 2, 1, 200.0, lie_before="tee", total_yards=240),
    shot(5, "b", 2, 2, 230.0, is_putt=1, lie_before="green", to_pin_yards=12, outcome="holed"),  # 36 ft, eagle
]


def test_a_rounds_moments_are_picked_and_named_by_whatever_names_the_player():
    got = H.pick(ROUND)
    assert [(m["shot"]["id"], m["what"], m["bad"]) for m in got] == [
        (2, "a stuffs it to 4 ft from 150 yd on 1 to set up birdie", False),
        (3, "a holes a 4 ft putt for birdie on 1", False),
        (5, "b holes a 36 ft putt for eagle on 2", False),
    ]
    assert [H.entry(m)["hole"] for m in got] == [1, 1, 2]


def test_a_clip_ends_by_the_booths_lines_and_the_streams_timing_is_a_parameter():
    rows = [(1, 2, 131.0, "shot", "What a shot " * 5, None, None), (1, None, 150.0, "banter", "So anyway", None, None)]
    talk = H.talk(rows, ROUND)
    stuffed = next(m for m in H.pick(ROUND, talk=talk) if m["shot"]["id"] == 2)
    assert stuffed["stop"] is not None and stuffed["post"] <= stuffed["stop"]
    later = H.Timing(shot_shows=7.0, talk_lag=8.0)
    slow = next(m for m in H.pick(ROUND, talk=H.talk(rows, ROUND, timing=later), timing=later) if m["shot"]["id"] == 2)
    assert slow["post"] != stuffed["post"]


def test_a_line_never_aired_is_dropped_or_placed_by_its_words():
    rows = [(1, 2, 131.0, "shot", "Lovely", 132.0, 1.0), (1, 2, 140.0, "reaction", "And again " * 8, None, None)]
    dropped = H.talk(rows, ROUND)[0][1]
    estimated = H.talk(rows, ROUND, unaired="estimate")[0][1]
    assert len(dropped) == 1 and len(estimated) == 2


def test_a_holes_swing_is_the_stroke_that_gained_or_lost_the_most():
    # Best ball: a's 3 counted (an approach to 4 ft, the putt in); b's 5 didn't (a 3 ft putt missed).
    hole = [
        shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=160),
        shot(2, "a", 1, 2, 110.0, lie_before="fairway", to_pin_yards=160, finish_yards=1.3),
        shot(3, "a", 1, 3, 120.0, is_putt=1, lie_before="green", to_pin_yards=1.3, outcome="holed"),
        shot(4, "b", 1, 1, 105.0, lie_before="tee", to_pin_yards=420, finish_yards=160),
        shot(5, "b", 1, 2, 115.0, lie_before="fairway", to_pin_yards=160, finish_yards=1.0),
        shot(6, "b", 1, 3, 125.0, is_putt=1, lie_before="green", to_pin_yards=1.0, finish_yards=2.0),
        shot(7, "b", 1, 4, 130.0, is_putt=1, lie_before="green", to_pin_yards=2.0, finish_yards=0.5),
        shot(8, "b", 1, 5, 135.0, is_putt=1, lie_before="green", to_pin_yards=0.5, outcome="holed"),
    ]
    hole = [s | {"fmt": "best_ball"} for s in hole]
    gain = H.swing_shot(hole, 1, "gain")
    assert (gain["id"], gain["bad"]) == (2, False) and gain["sg"] >= H.SWING_SG
    assert gain["what"] == "a hits it to 4 ft from 160 yd on 1"
    # b's miss doesn't count (best ball takes a's ball), so nothing on a's card lost a stroke.
    assert H.swing_shot(hole, 1, "cost") is None
    # Aggregate counts every ball: b's 3 ft miss is the cost.
    every = [s | {"fmt": "aggregate"} for s in hole]
    cost = H.swing_shot(every, 1, "cost")
    assert (cost["id"], cost["bad"], cost["what"]) == (6, True, "b misses from 3 ft on 1")
    assert H.turn_shot(every, 1, "cost") == cost
    # A holed ball with no stroke number: which counted can't be told, so no pick.
    unknown = [*hole[:3], *hole[3:7], hole[7] | {"shot_number": None, "to_pin_yards": 12}]
    assert H.swing_shot(unknown, 1, "gain") is None and H.counted_players(unknown, 1) == []
    # A best ball's miss is the counted ball's (b's 3 ft miss didn't cost them); aggregate, anyone's.
    assert H.turn_shot(hole, 1, "miss")["player"] == "a"
    assert H.turn_shot(every, 1, "miss")["id"] == 7
    # Whose ball counted: a's (its 3 beat b's 5); with b's tap-in conceded under its putt's number, still a's.
    assert H.counted_players(hole, 1) == ["a"] and H.counted_players(every, 1) is None
    tied = [*hole[:3], *hole[3:6], hole[6] | {"outcome": "gimme", "shot_number": 3}]
    assert H.counted_players(tied, 1) == ["a"]
    # b's ball not seen holed after 4: picked up over a's 3, a's; after 3 it may have tied a's (its tap-in
    # not logged, say, or GSPro's cap scoring it 3 where it lay): not known.
    assert H.counted_players(hole[:7], 1) == ["a"]
    assert H.counted_players(hole[:6], 1) == []
    # A ball picked up still counted in aggregate: its strokes are read.
    lifted = [s for s in every if s["id"] != 8]
    assert H.swing_shot(lifted, 1, "cost")["id"] == 6


def test_a_best_balls_card_by_net_says_whose_ball_counted():
    # a's 3 beat b's 5 gross, but b's handicap strokes made the 5 count (the card: hole -> players).
    hole = [
        shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=160),
        shot(2, "a", 1, 2, 110.0, lie_before="fairway", to_pin_yards=160, finish_yards=1.3),
        shot(3, "a", 1, 3, 120.0, is_putt=1, lie_before="green", to_pin_yards=1.3, outcome="holed"),
        shot(4, "b", 1, 1, 105.0, lie_before="tee", to_pin_yards=420, finish_yards=160),
        shot(5, "b", 1, 2, 115.0, lie_before="fairway", to_pin_yards=160, finish_yards=1.0),
        shot(6, "b", 1, 3, 125.0, is_putt=1, lie_before="green", to_pin_yards=1.0, finish_yards=2.0),
        shot(7, "b", 1, 4, 130.0, is_putt=1, lie_before="green", to_pin_yards=2.0, finish_yards=0.5),
        shot(8, "b", 1, 5, 135.0, is_putt=1, lie_before="green", to_pin_yards=0.5, outcome="holed"),
    ]
    hole = [s | {"fmt": "best_ball"} for s in hole]
    card = {1: ["b"]}
    assert H.counted_players(hole, 1) == ["a"] and H.counted_players(hole, 1, card) == ["b"]
    assert H.counted_players(hole, 1, {2: ["b"]}) == ["a"]   # (another hole's: by gross)
    # Its swing and its miss are b's ball's: the 3 ft putt missed, not a's.
    assert H.swing_shot(hole, 1, "cost") is None and H.swing_shot(hole, 1, "cost", card=card)["id"] == 6
    assert H.turn_shot(hole, 1, "cost", card=card)["id"] == 6
    assert H.turn_shot(hole, 1, "miss")["player"] == "a" and H.turn_shot(hole, 1, "miss", card=card)["player"] == "b"
    # Where gross can't tell (a holed ball with no stroke number), the card can.
    unknown = [*hole[:7], hole[7] | {"shot_number": None}]
    assert H.counted_players(unknown, 1) == [] and H.counted_players(unknown, 1, card) == ["b"]
    # A player the card names with no ball here: not known.
    assert H.counted_players(hole, 1, {1: ["b", "c"]}) == []
    # The round's finish is the counted ball's (b's, not a's better gross), and none if it wasn't seen holed.
    assert H.finish(hole)["shot"]["id"] == 3 and H.finish(hole, card=card)["shot"]["id"] == 8
    assert H.finish(hole[:7], card=card) is None and H.finish(hole[:7])["shot"]["id"] == 3
    # Both balls the same net: the last struck, b's, not a's better gross.
    assert H.finish(hole, card={1: ["a", "b"]})["shot"]["id"] == 8


def test_a_team_balls_swing_is_told_only_off_the_shots_it_played():
    # Scramble: both drives from the tee, the 2nd from where Bo's went. Unlogged picks: no telling whose
    # drive the ball was played from, so no swing on it rather than the wrong one.
    tees = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=200),
            shot(2, "b", 1, 1, 105.0, lie_before="tee", to_pin_yards=420, finish_yards=160),
            shot(3, "a", 1, 2, 110.0, lie_before="fairway", to_pin_yards=160, finish_yards=1.3),
            shot(4, "a", 1, 3, 120.0, is_putt=1, lie_before="green", to_pin_yards=1.3, outcome="holed")]
    tees = [s | {"fmt": "scramble", "shared_ball": 1} for s in tees]
    assert H.swing_shot(tees, 1, "gain") is None
    picked = [s | {"picked": 0 if s["id"] == 1 else 1} for s in tees]
    assert H.swing_shot(picked, 1, "gain")["id"] == 3
    # A tap-in conceded under its approach's number is the stroke after it, in every format.
    stuffed = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=150),
               shot(2, "a", 1, 2, 110.0, lie_before="fairway", to_pin_yards=150, finish_yards=0.5),
               shot(3, "a", 1, 2, 120.0, is_putt=1, lie_before="green", to_pin_yards=0.5, outcome="gimme")]
    for fmt in ("aggregate", "scramble", "alternate", "best_ball"):
        assert H.swing_shot([s | {"fmt": fmt, "picked": 1} for s in stuffed], 1, "gain")["id"] == 2, fmt
    # A stroke with no number: where it came in the ball's play isn't known, so no swing on it.
    assert H.swing_shot([s | {"shot_number": None} if s["id"] == 3 else s for s in picked], 1, "cost") is None


def test_a_stroke_the_sim_missed_isnt_a_penalty_but_a_ball_out_of_bounds_is():
    # Onto the green in 2, stroke 3 never recorded, holed from 30 ft: nothing to call a penalty.
    missed = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=400, finish_yards=130),
              shot(2, "a", 1, 2, 110.0, lie_before="fairway", to_pin_yards=130, finish_yards=10),
              shot(3, "a", 1, 4, 130.0, is_putt=1, lie_before="green", to_pin_yards=10, outcome="holed")]
    cost = H.swing_shot(missed, 1, "cost")
    assert cost is None or cost["id"] != 2
    # Out of bounds off the tee, re-teed as 3: the stroke and distance's cost, called as such.
    ob = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=400, finish_yards=None, tags='["out_of_bounds"]'),
          shot(2, "a", 1, 3, 110.0, lie_before="tee", to_pin_yards=400, finish_yards=130),
          shot(3, "a", 1, 4, 120.0, lie_before="fairway", to_pin_yards=130, finish_yards=2),
          shot(4, "a", 1, 5, 130.0, is_putt=1, lie_before="green", to_pin_yards=2, outcome="holed")]
    cost = H.swing_shot(ob, 1, "cost")
    assert (cost["id"], cost["what"]) == (1, "a goes out of bounds on 1, stroke and distance")


def test_a_shot_that_got_nowhere_from_the_sand_isnt_told_as_negative_yards():
    stuck = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=40),
             shot(2, "a", 1, 2, 110.0, lie_before="sand", to_pin_yards=40, finish_yards=40.2, total_yards=0.4),
             shot(3, "a", 1, 3, 120.0, lie_before="fairway", to_pin_yards=40.2, finish_yards=1.0),
             shot(4, "a", 1, 4, 130.0, is_putt=1, lie_before="green", to_pin_yards=1.0, outcome="holed")]
    assert H.swing_shot(stuck, 1, "cost")["what"] == "a gets nowhere from the sand, 40 yd left on 1"
    # How far it went not measured: not guessed from how much closer it got (it may have flown the green).
    stuck[1] = stuck[1] | {"total_yards": None, "finish_yards": 37.0}
    assert "out of the sand" not in H.swing_shot(stuck, 1, "cost")["what"]


def test_a_penalty_is_read_off_the_balls_own_strokes():
    # Alternate shot: a's drive crosses a hazard (an entry logged) and stays dry in the rough; b plays the
    # 2nd, a the 3rd. A's numbers jump by two, as they always do: no penalty.
    alt = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=260, hazard_x=5.0),
           shot(2, "b", 1, 2, 110.0, lie_before="rough", to_pin_yards=260, finish_yards=40),
           shot(3, "a", 1, 3, 120.0, lie_before="fairway", to_pin_yards=40, finish_yards=3),
           shot(4, "b", 1, 4, 130.0, is_putt=1, lie_before="green", to_pin_yards=3, outcome="holed")]
    cost = H.swing_shot([s | {"fmt": "alternate", "shared_ball": 1} for s in alt], 1, "cost")
    assert cost is None or "penalty" not in cost["what"]
    # GSPro saw it run into a penalty area (no entry logged): the drop's stroke is charged to it.
    wet = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=400, finish_yards=None, tags='["in_hazard"]'),
           shot(2, "a", 1, 3, 110.0, lie_before="rough", to_pin_yards=200, finish_yards=10),
           shot(3, "a", 1, 4, 120.0, is_putt=1, lie_before="green", to_pin_yards=10, finish_yards=0.5),
           shot(4, "a", 1, 5, 130.0, is_putt=1, lie_before="green", to_pin_yards=0.5, outcome="holed")]
    cost = H.swing_shot(wet, 1, "cost")
    assert (cost["id"], cost["what"]) == (1, "a finds a penalty area on 1, a stroke gone")


def test_a_lag_putt_that_gained_is_told_to_where_it_stopped():
    lag = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=150),
           shot(2, "a", 1, 2, 110.0, lie_before="fairway", to_pin_yards=150, finish_yards=40),
           shot(3, "a", 1, 3, 120.0, is_putt=1, lie_before="green", to_pin_yards=40, finish_yards=None),
           shot(4, "a", 1, 4, 130.0, is_putt=1, lie_before="green", to_pin_yards=1.0, outcome="holed")]
    gain = H.swing_shot(lag, 1, "gain")
    assert (gain["id"], gain["what"]) == (3, "a lags it to 3 ft from 120 ft on 1")
    # ...and to a gimme whose distance wasn't measured: rolled up for it, not missed.
    lag[3] = lag[3] | {"to_pin_yards": None, "outcome": "gimme"}
    assert H.swing_shot(lag, 1, "gain")["what"] == "a rolls it up for a gimme from 120 ft on 1"
    # ...and a full shot to one (its finish the store's gimme radius): inside it, not to the radius.
    dart = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=150),
            shot(2, "a", 1, 2, 110.0, lie_before="rough", to_pin_yards=150, finish_yards=2.0),
            shot(3, "a", 1, 3, 120.0, is_putt=1, lie_before="green", to_pin_yards=None, outcome="gimme")]
    assert H.swing_shot(dart, 1, "gain")["what"] == "a sets up a gimme from 150 yd on 1"


def test_a_bunker_shot_over_the_green_isnt_told_as_coming_up_short():
    over = [shot(1, "a", 1, 1, 100.0, lie_before="tee", to_pin_yards=420, finish_yards=12),
            shot(2, "a", 1, 2, 110.0, lie_before="sand", to_pin_yards=12, finish_yards=10, total_yards=22, lie_after="rough"),
            shot(3, "a", 1, 3, 120.0, lie_before="rough", to_pin_yards=10, finish_yards=3),
            shot(4, "a", 1, 4, 130.0, is_putt=1, lie_before="green", to_pin_yards=3, finish_yards=1.0),
            shot(5, "a", 1, 5, 140.0, is_putt=1, lie_before="green", to_pin_yards=1.0, outcome="holed")]
    cost = H.swing_shot(over, 1, "cost")
    assert (cost["id"], cost["what"]) == (2, "a finds the rough from 12 yd, 10 yd left on 1")
