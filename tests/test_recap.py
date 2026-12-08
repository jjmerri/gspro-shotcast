import asyncio
import json

import numpy as np
import pytest

from commentator import recap
from commentator.board import Board, Entry
from commentator.league import League
from commentator.tts.base import Audio
from tests.test_board import LEAGUE_DATA, POINTS, _engine
from tests.test_record_clips import FakeS3

ROOT = "live/"
FOUR = {**LEAGUE_DATA, "teams": LEAGUE_DATA["teams"] + [
    {"name": "Yips", "players": [{"name": "Gus", "squabbit_id": "g"}, {"name": "Bea", "squabbit_id": "h"}]}]}


def _board(nets=None, before=None):
    league = League(FOUR)
    nets = nets or {"Aces": -5, "Duffers": -2, "Hackers": 1, "Yips": 3}
    weeks = {6: [Entry(t, n) for t, n in nets.items()]}
    if before:
        weeks[5] = [Entry(t, n) for t, n in before.items()]
    return Board(weeks, league, POINTS + [40.0])


def _moments(*specs):
    """(player, at, level, bad) each: the level over 5 (the reels' least is 5)."""
    return [{"id": i + 1, "player": p, "at": at, "level": lv + 5, "bad": bad, "what": f"shot {i + 1}", "hole": i + 1}
            for i, (p, at, lv, bad) in enumerate(specs)]


def test_every_team_with_footage_gets_a_moment_and_the_leaders_more_within_the_budget():
    facts = recap.week_facts(_board(before={"Aces": 4, "Duffers": -3, "Hackers": 0, "Yips": 2}), 6, "2026-12-07")
    assert [(r["team"], r["place"], r["points"]) for r in facts["rows"]] == \
        [("Aces", 1, 70.0), ("Duffers", 2, 60.0), ("Hackers", 3, 50.0), ("Yips", 4, 40.0)]
    # Aces were last after week 5: a big mover.
    assert {s["team"]: s["was"] for s in facts["standings"]}["Aces"] == 4
    # Week 5's recap, with week 6 also final: the standings week 5 left, none of week 6's points.
    five = recap.week_facts(_board(before={"Aces": 4, "Duffers": -3, "Hackers": 0, "Yips": 2}), 5, "2026-12-07")
    assert [(s["team"], s["points"], s["place"], s["was"]) for s in five["standings"]] == \
        [("Duffers", 70.0, 1, None), ("Hackers", 60.0, 2, None), ("Yips", 50.0, 3, None), ("Aces", 40.0, 4, None)]
    found = {
        "Aces": {"key": "1", "moments": _moments(("Mike", 0, 2, False), ("Sarah", 30, 4, False), ("Mike", 60, 3, False),
                                                 ("Sarah", 90, 2, False)), "ats": [0, 30, 60, 90]},
        "Duffers": {"key": "2", "moments": _moments(("Tony", 0, 2, False), ("Priya", 30, 3, False), ("Tony", 60, 4, False)),
                    "ats": [0, 30, 60]},
        "Hackers": {"key": "3", "moments": _moments(("Lou", 0, 3, True), ("Dee", 30, 2, False), ("Dee", 60, 2, False)),
                    "ats": [0, 30, 60]},
        "Yips": {"key": "4", "moments": _moments(("Gus", 0, 3, True)), "ats": [0]},
    }
    clips = recap.choose(facts, found)
    by = {t: [c["at"] for c in clips if c["team"] == t] for t in found}
    # Last place to the winner, each team's in the order hit; the best first in, a bad one only
    # for a team with nothing else; three for the leaders, two for the rest. Yips, out of the top
    # three with only a rough shot, none.
    assert [c["team"] for c in clips] == ["Hackers"] * 2 + ["Duffers"] * 3 + ["Aces"] * 3
    assert by == {"Aces": [0, 30, 60], "Duffers": [0, 30, 60], "Hackers": [30, 60], "Yips": []}
    assert 8 * recap.CLIP_SECONDS <= recap.RECAP_SECONDS - recap.INTRO_SECONDS - recap.OUTRO_SECONDS
    # A shot worth showing gets them one; a run-of-the-mill one, a lesser second shot, doesn't.
    found["Yips"]["moments"] = _moments(("Gus", 0, 3, False))
    assert [c["team"] for c in recap.choose(facts, found)][0] == "Yips"
    found["Yips"]["moments"] = _moments(("Gus", 0, 1, False))
    assert "Yips" not in [c["team"] for c in recap.choose(facts, found)]
    # ...unless no team's is: the best of them, for something to tell the week over.
    assert [c["team"] for c in recap.choose(facts, {"Yips": found["Yips"]})] == ["Yips"]
    rough = {"key": "3", "moments": _moments(("Lou", 0, 2, True)), "ats": [0]}
    assert [c["team"] for c in recap.choose({**facts, "rows": [{**r, "place": r["place"] + 3} for r in facts["rows"]],
                                                    "standings": []}, {"Yips": found["Yips"], "Hackers": rough})] == ["Yips"]
    # (but a winner's finish is enough to end on)
    fin = {"key": "1", "moments": [], "ats": [], "finish": {"at": 5.0, "id": 9, "player": "Mike", "hole": 9, "what": "f"}}
    assert [c["team"] for c in recap.choose(facts, {"Aces": fin, "Yips": found["Yips"]})] == ["Aces"]
    found["Aces"]["moments"][2]["level"] = 6
    assert [c["at"] for c in recap.choose(facts, found) if c["team"] == "Aces"] == [0, 30, 90]
    # A shorter budget: one each first, then the leaders.
    small = recap.choose(facts, found, budget=recap.INTRO_SECONDS + recap.OUTRO_SECONDS + 5 * recap.CLIP_SECONDS)
    assert sorted(c["team"] for c in small) == ["Aces", "Aces", "Duffers", "Duffers", "Hackers"]


def test_the_week_is_told_as_one_tournament_hole_by_hole():
    facts = recap.week_facts(_board(nets={"Aces": -3, "Duffers": -2, "Hackers": 1, "Yips": 3}), 6, "2026-12-07")
    facts["holes"] = {"Aces": {1: 0, 2: 0, 3: -1, 4: -1, 5: -1}, "Duffers": {1: -1, 2: -1, 3: 0, 4: 0, 5: 0},
                      "Hackers": {1: 0, 2: 0, 3: 0, 4: 0, 5: 0},
                      "Yips": {1: 1, 2: 1, 3: 1, 4: 0, 5: 0}}
    # A team's card that doesn't add up to its net (or is missing, or on other holes): no story, as
    # it might have led.
    assert recap.race(facts) is None
    facts["holes"]["Hackers"] = {1: 0, 2: 0, 3: 1, 4: 0, 5: 0}
    story = recap.race(facts)
    assert story["teams"] == ["Aces", "Duffers", "Hackers", "Yips"] and story["holes"] == [1, 2, 3, 4, 5]
    texts = [e["text"] for e in story["events"]]
    for want in ("Duffers lead after hole 1 at -1", "Aces were 2 back after hole 2 and came back to win",
                 "Tied for the lead after hole 4 at -2: Aces, Duffers",
                 "Aces pull clear alone after hole 5 at -3 (falling back: Duffers)", "Aces won it on the last hole"):
        assert want in texts
    assert story["key"]["Duffers"] >= {1, 4} and 5 in story["key"]["Aces"]
    assert [(e["hole"], e["gained"], e["lost"]) for e in story["events"] if "gained" in e] == \
        [(4, ["Aces"], ["Duffers"]), (5, ["Aces"], ["Duffers"])]
    # The shots the lead turned on: a team losing it over par on the hole, its miss; one taking it,
    # its long putt, else what set up its birdie.
    asked = []

    def find(team, hole, want):
        asked.append((team, hole, want))
        return {"id": hole, "hole": hole, "what": want} if (hole, want) in {(4, "setup"), (5, "made")} else None
    assert recap.turn_moments(story, find) == {"Aces": [{"id": 4, "hole": 4, "what": "setup", "turn": True},
                                                        {"id": 5, "hole": 5, "what": "made", "turn": True}]}
    assert asked == [("Aces", 4, "made"), ("Aces", 4, "setup"), ("Aces", 5, "made")]   # Duffers made par: no miss
    over = {**story, "after": [*story["after"][:3], {**story["after"][3], "Duffers": -1}, *story["after"][4:]]}
    asked.clear()
    recap.turn_moments(over, lambda t, h, w: asked.append((t, h, w)) or ({"id": 9} if w == "miss" else None))
    assert ("Duffers", 4, "miss") in asked and ("Aces", 4, "setup") not in asked   # their bogey shown: no setup
    assert recap.standing(story, "Duffers", 1) == "-2, leading by 2" and recap.standing(story, "Aces", 3) == "-2, tied for the lead"

    moments = {"Aces": [{"id": 1, "player": "Mike", "at": 0, "level": 9, "bad": False, "what": "a", "hole": 1},
                        {"id": 2, "player": "Mike", "at": 20, "level": 6, "bad": False, "what": "b", "hole": 5},
                        {"id": 3, "player": "Mike", "at": 40, "level": 9, "bad": False, "what": "c", "hole": 12}],
               "Duffers": [{"id": 1, "player": "Tony", "at": 0, "level": 9, "bad": False, "what": "d", "hole": 2},
                           {"id": 2, "player": "Tony", "at": 30, "level": 6, "bad": True, "what": "e", "hole": 4}],
               "Hackers": [{"id": 1, "player": "Lou", "at": 0, "level": 7, "bad": False, "what": "f", "hole": 3}]}
    found = {t: {"key": t, "moments": ms, "ats": [m["at"] for m in ms]} for t, ms in moments.items()}
    clips = recap.choose(facts, found)
    # Storyline by storyline: the lead (the winners' great shot on 1, and 5, where they took it alone),
    # then the chase (Duffers' 2nd, the hole they pulled clear on, and their rough 4th, even with the
    # field but where Aces caught them: a lead shared is given up). None off the week's holes; none on
    # a hole that didn't swing a team's week, nor a good shot on a hole that cost its team (Hackers' 3rd).
    assert [(c["team"], c["hole"], c["story"]) for c in clips] == \
        [("Aces", 1, 0), ("Aces", 5, 0), ("Duffers", 2, 1), ("Duffers", 4, 1)]
    assert clips[1]["beat"] == "Aces: 1 under as a team on hole 5 (the field averaged -0.2), T1st to 1st"
    # The winners' finish, cut on its own: last, its shot not shown again from their reel.
    found["Aces"]["finish"] = {"at": 2.0, "id": 2, "player": "Mike", "hole": 5, "what": "Mike holes a 6 ft putt on 5 to finish"}
    fin = recap.choose(facts, found)
    assert [(c["team"], c["hole"], bool(c.get("finish"))) for c in fin] == \
        [("Aces", 1, False), ("Duffers", 2, False), ("Duffers", 4, False), ("Aces", 5, True)]
    finish_facts = recap.prompt(facts, fin, {"pbp": "Ann"})[1]
    assert "THE WINNING FINISH" in finish_facts and "putt on 5 to finish (holed)" in finish_facts
    # The board's on every clip from the second hole on, two on a hole each with it.
    two = [fin[0], fin[1], {**fin[1], "team": "Hackers", "hole": 3}, {**fin[1], "hole": 3}, {**fin[1], "hole": 4}, fin[-1]]
    body, _, _ = recap.timeline(facts, two, {"intro": [], "outro": [], "clips": {i: [("pbp", "x")] for i in range(6)}},
                                {("clip", i, 0): (1.0, f"{i}.wav") for i in range(6)}, [([("s.ts", 4.0)], 0.0, 4.0)] * 6)
    assert [(c["hole"], c.get("board", {}).get("thru")) for c in body["clips"]] == \
        [(1, None), (2, 1), (3, 2), (3, 2), (4, 3), (5, 4)]
    user, facts_text = recap.prompt(facts, clips, {"pbp": "Ann"})
    assert "- after hole 4: Aces -2, Duffers -2, Hackers +1, Yips +3" in facts_text
    assert "[storyline 1, chase; the beat: Duffers: 1 under as a team on hole 2" in facts_text
    assert "Going to the hole: -1, leading by 1. How the hole ends (still to come as this shot's hit): 1 under as a team, net, leaving them -2, leading by 2" in facts_text
    assert "broadcast" in user
    # A lead change no clip showed: the next lead clip catches up on it, with the words to.
    assert "Before it, off camera (no clip showed these): Tied for the lead after hole 4 at -2: Aces, Duffers" in facts_text
    gap = recap.choose(facts, {t: {**f, "moments": [m for m in f["moments"] if m["hole"] in (1, 5)]} for t, f in found.items()})
    assert [(c["hole"], c.get("since")) for c in gap] == [(1, None), (5, ["Tied for the lead after hole 4 at -2: Aces, Duffers"])]
    say = lambda n: json.dumps({"intro": [{"speaker": "pbp", "text": "i"}, {"speaker": "pbp", "text": "j"}],
                                "outro": [{"speaker": "pbp", "text": "o"}],
                                "clips": [{"clip": i, "lines": [{"speaker": "pbp", "text": "w " * n}, {"speaker": "pbp", "text": "w"}]} for i in (0, 1)]})
    assert recap.script(say(recap.CLIP_WORDS + 10), gap, ["pbp"])[1] == ["keep each clip's lines to 36 words between them, 52 catching up off camera (clip 0)"]
    # The net leaderboard going to a hole, the clip's team marked.
    assert recap.board(story, 3, "Yips", {r["team"]: r for r in facts["rows"]}) == {"thru": 4, "rows": [
        {"place": 1, "tied": True, "name": "Aces", "net": -2}, {"place": 1, "tied": True, "name": "Duffers", "net": -2},
        {"place": 3, "tied": False, "name": "Hackers", "net": 1}, {"place": 4, "tied": False, "name": "Yips", "net": 3, "on": True}]}


def test_a_tie_for_the_win_shows_each_winner_and_ends_on_both_finishes():
    facts = recap.week_facts(_board(nets={"Aces": -2, "Duffers": -2, "Hackers": 1, "Yips": 3}), 6, "2026-12-07")
    facts["holes"] = {"Aces": {1: -1, 2: 0, 3: -1}, "Duffers": {1: 0, 2: -1, 3: -1},
                      "Hackers": {1: 0, 2: 1, 3: 0}, "Yips": {1: 1, 2: 1, 3: 1}}
    good = lambda i, p, h: {"id": i, "player": p, "at": float(i), "level": 7, "bad": False, "what": f"{p} on {h}", "hole": h}
    found = {"Aces": {"key": "a", "moments": [good(1, "Mike", 1), good(2, "Mike", 3)], "ats": [1.0, 2.0]},
             "Duffers": {"key": "d", "moments": [good(3, "Tony", 2), good(4, "Tony", 3)], "ats": [3.0, 4.0]},
             "Hackers": {"key": "h", "moments": [{**good(5, "Lou", 2), "bad": True}], "ats": [5.0]}}
    fin = lambda i, p: {"at": 9.0, "id": i, "player": p, "hole": 3, "what": f"{p} holes a 6 ft putt on 3 for birdie to finish"}
    # Each winner its own clip, though the lead's share of the three left is one; then the chase (Hackers'
    # rough 2nd); then each winner's finish, its shot not shown twice.
    found["Aces"]["finish"], found["Duffers"]["finish"] = fin(2, "Mike"), fin(4, "Tony")
    clips = recap.choose(facts, found, budget=recap.INTRO_SECONDS + recap.OUTRO_SECONDS + 5 * recap.CLIP_SECONDS)
    assert [(c["team"], c["hole"], bool(c.get("finish"))) for c in clips] == \
        [("Aces", 1, False), ("Duffers", 2, False), ("Hackers", 2, False), ("Aces", 3, True), ("Duffers", 3, True)]
    user, facts_text = recap.prompt(facts, clips, {"pbp": "Ann"})
    assert "A WINNING FINISH: the shot that ended Duffers's week, tied for the win" in facts_text
    assert "The last 2 clips are the co-winners' finishes" in user
    # No room past the finishes: the winners' clips wait, the budget's the budget.
    tight = recap.choose(facts, found, budget=recap.INTRO_SECONDS + recap.OUTRO_SECONDS + 3 * recap.CLIP_SECONDS)
    assert [(c["story"], bool(c.get("finish"))) for c in tight] == [(0, False), (0, True), (0, True)]
    # One finish that won't play (its cut gone, or its lines): neither ends the video.
    said = {"intro": [], "outro": [], "clips": {i: [("pbp", "x")] for i in range(5)}}
    voices = {("clip", i, 0): (1.0, f"{i}.wav") for i in range(5)}
    body, _, _ = recap.timeline(facts, clips, said, voices, [([("s.ts", 4.0)], 0.0, 4.0)] * 4 + [None])
    assert [c["hole"] for c in body["clips"]] == [1, 2, 2]
    # The finish's own shot held back for the end, the approach on that beat shows instead.
    approach = {**found, "Aces": {**found["Aces"], "moments": found["Aces"]["moments"] + [{**good(6, "Mike", 3), "level": 6}]}}
    assert ("Aces", 3, False) in [(c["team"], c["hole"], bool(c.get("finish"))) for c in recap.choose(facts, approach)]
    # ...strokes gained's pick there first, over a partner's bigger shot.
    approach["Aces"]["moments"] += [{**good(6, "Mike", 3), "beat": "gain"}, {**good(7, "Rob", 3), "level": 10}]
    approach["Aces"]["moments"].pop(-3)
    assert [c["id"] for c in recap.choose(facts, approach) if c["team"] == "Aces" and not c.get("finish")] == [1, 6]
    # ...the pick the finish itself: still its player's approach, not the partner's.
    approach["Aces"]["moments"] = [good(1, "Mike", 1), {**good(2, "Mike", 3), "beat": "gain"},
                                   {**good(6, "Mike", 3), "level": 6}, {**good(7, "Rob", 3), "level": 10}]
    assert [c["id"] for c in recap.choose(facts, approach) if c["team"] == "Aces" and not c.get("finish")] == [1, 6]
    # ...and with none of Mike's left there, the partner's (aggregate: every ball counted); best ball, not
    # when the partner's ball didn't count.
    approach["Aces"]["moments"].pop(2)
    assert 7 in [c["id"] for c in recap.choose(facts, approach)]
    approach["Aces"]["beat_by"] = {3: ["Mike"]}
    assert 7 not in [c["id"] for c in recap.choose(facts, approach)]
    # ...nor when Mike's own shot there couldn't be cut at all: whose ball counted is still known.
    uncut = {**approach, "Aces": {**approach["Aces"], "beat_by": {3: ["Mike"]},
                                  "moments": [good(1, "Mike", 1), {**good(7, "Rob", 3), "level": 10}]}}
    assert 7 not in [c["id"] for c in recap.choose(facts, uncut)]
    # Both balls counted there (they tied): the bigger shot of the two, not just strokes gained's player's.
    both = {**approach, "Aces": {**approach["Aces"], "beat_by": {3: ["Mike", "Rob"]},
                                 "moments": [good(1, "Mike", 1), {**good(6, "Mike", 3), "beat": "gain"},
                                             {**good(7, "Rob", 3), "level": 10}]}}
    assert [c["id"] for c in recap.choose(facts, both) if c["team"] == "Aces" and not c.get("finish")] == [1, 7]
    # Whose ball counted unknown: no shot's told as the hole's gain.
    blind = {**both, "Aces": {**both["Aces"], "beat_by": {3: []}}}
    assert [c["id"] for c in recap.choose(facts, blind) if c["team"] == "Aces" and not c.get("finish")] == [1]
    # A hole that cost a team, with no bad shot of it to show: not told as a gain off its great shot.
    great = {**found, "Hackers": {**found["Hackers"], "moments": [{**good(5, "Lou", 2), "level": 9}]}}
    assert 5 not in [c["id"] for c in recap.choose(facts, great)]
    # A finish off the race's last hole (a reel that played on past the league's holes) didn't end the week.
    off = {**found, "Duffers": {**found["Duffers"], "finish": {**fin(4, "Tony"), "hole": 18}}}
    assert not any(c.get("finish") for c in recap.choose(facts, off))
    # ...nor with no race to tell (a card missing, not a winner's): the winners' own cards end on 3.
    nine = {t: {**h, **{n: 0 for n in range(4, 10)}} for t, h in facts["holes"].items() if t != "Yips"}
    carded = {**facts, "holes": nine}
    on9 = {t: {**f, "finish": {**f["finish"], "hole": 9}} for t, f in found.items() if "finish" in f}
    past = {**found, **on9, "Duffers": {**on9["Duffers"], "finish": {**on9["Duffers"]["finish"], "hole": 18}}}
    assert recap.race(carded) is None and not any(c.get("finish") for c in recap.choose(carded, past))
    assert sum(bool(c.get("finish")) for c in recap.choose(carded, {**found, **on9})) == 2
    # ...the winners' cards short a hole (adding up all the same) don't say where the week ended.
    short = {**carded, "holes": {t: {h: v for h, v in c.items() if h != 9} for t, c in nine.items()}}
    assert sum(bool(c.get("finish")) for c in recap.choose(short, {**found, **on9})) == 2
    # ...nor nine in a row that aren't a nine (2 to 10).
    slid = {**carded, "holes": {t: {h + 1: v for h, v in c.items()} for t, c in nine.items()}}
    assert sum(bool(c.get("finish")) for c in recap.choose(slid, {**found, **on9})) == 2
    # ...nor with one winner's card to say so, the other's missing: both played on, the week ended on 9.
    one = {**carded, "holes": {t: c for t, c in nine.items() if t != "Duffers"}}
    on18 = {t: {**f, "finish": {**f["finish"], "hole": 18}} for t, f in on9.items()}
    assert not any(c.get("finish") for c in recap.choose(one, {**found, **on18}))
    # ...though finishes on different holes, with no cards to say which ended the week, end neither.
    assert not any(c.get("finish") for c in recap.choose(slid, past))
    # ...and a shot off the winners' nine isn't the week's moment either.
    played_on = {**on9, "Aces": {**on9["Aces"], "moments": on9["Aces"]["moments"] + [{**good(8, "Mike", 18), "level": 10}]}}
    assert 8 not in [c["id"] for c in recap.choose(carded, played_on)]
    # One winner with no finish: neither ends it (a tie isn't closed on one side of it).
    del found["Duffers"]["finish"]
    assert not any(c.get("finish") for c in recap.choose(facts, found))


def test_a_week_no_storyline_has_a_shot_for_is_told_by_its_best_moments():
    # Level all the way, so no hole is a beat; good shots, short of a great one, still make a recap.
    facts = recap.week_facts(_board(nets={"Aces": -1, "Duffers": -1, "Hackers": -1, "Yips": -1}), 6, "2026-12-07")
    facts["holes"] = {t: {1: 0, 2: -1} for t in ("Aces", "Duffers", "Hackers", "Yips")}
    m = lambda i, h, at: {"id": i, "player": "x", "at": at, "level": 8, "bad": False, "what": "w", "hole": h}
    found = {"Aces": {"key": "a", "moments": [m(1, 2, 1.0), m(2, 7, 2.0)], "ats": [1.0, 2.0]},
             "Duffers": {"key": "d", "moments": [m(3, 1, 5.0)], "ats": [5.0]}}
    # In hole order, as its prompt tells the race; none off the race's holes (the round's other nine).
    assert recap.race(facts) and [(c["team"], c["hole"]) for c in recap.choose(facts, found)] == [("Duffers", 1), ("Aces", 2)]
    # A lead change before a clip, no clip on it: caught up on over that clip.
    facts = recap.week_facts(_board(nets={"Aces": -2, "Duffers": -1, "Hackers": 0, "Yips": 1}), 6, "2026-12-07")
    facts["holes"] = {"Aces": {1: 0, 2: -2, 3: 0}, "Duffers": {1: -1, 2: 0, 3: 0}, "Hackers": {1: 0, 2: 0, 3: 0},
                      "Yips": {1: 0, 2: 0, 3: 1}}
    [clip] = recap.choose(facts, {"Aces": {"key": "a", "moments": [{**m(1, 3, 1.0), "level": 7}], "ats": [1.0]}})
    assert clip["hole"] == 3 and any("Aces" in t for t in clip["since"])
    # Yips, last, led alone after 1: a lesser shot on a hole their story turned on (2) is still worth one.
    facts = recap.week_facts(_board(nets={"Aces": -2, "Duffers": -1, "Hackers": 0, "Yips": 1}), 6, "2026-12-07")
    facts["holes"] = {"Aces": {1: 0, 2: 0, 3: -1, 4: -1}, "Duffers": {1: 0, 2: 0, 3: 0, 4: -1},
                      "Hackers": {1: 0, 2: 0, 3: 0, 4: 0}, "Yips": {1: -1, 2: 0, 3: 1, 4: 1}}
    found = {"Aces": {"key": "a", "moments": [m(1, 2, 1.0)], "ats": []},
             "Yips": {"key": "y", "moments": [{**m(2, 2, 2.0), "level": 5}], "ats": []}}
    assert 2 in recap.race(facts)["key"]["Yips"]
    assert [(c["team"], c["hole"], c.get("story")) for c in recap.choose(facts, found)] == \
        [("Aces", 2, None), ("Yips", 2, None)]


def test_a_lead_change_a_chase_clip_showed_isnt_caught_up_on_again():
    # Duffers take the lead on 2 and lose it on 3, both shown in the chase; the winners' finish follows.
    facts = recap.week_facts(_board(nets={"Aces": -2, "Duffers": 0, "Hackers": 0, "Yips": 1}), 6, "2026-12-07")
    facts["holes"] = {"Aces": {1: 0, 2: 0, 3: -2, 4: 0}, "Duffers": {1: 0, 2: -1, 3: 1, 4: 0},
                      "Hackers": {1: 0, 2: 0, 3: 0, 4: 0}, "Yips": {1: 1, 2: 0, 3: 0, 4: 0}}
    m = lambda i, h, bad: {"id": i, "player": "Tony", "at": float(i), "level": 7, "bad": bad, "what": "w", "hole": h}
    found = {"Aces": {"key": "a", "moments": [], "ats": [],
                      "finish": {"at": 9.0, "id": 9, "player": "Mike", "hole": 4, "what": "Mike holes a 6 ft putt on 4 to finish"}},
             "Duffers": {"key": "d", "moments": [m(1, 2, False), m(2, 3, True)], "ats": []}}
    clips = recap.choose(facts, found)
    assert [(c["team"], c["hole"], c.get("since")) for c in clips] == [("Duffers", 2, None), ("Duffers", 3, None), ("Aces", 4, None)]


def test_a_storyline_short_of_its_share_leaves_its_clips_to_the_others():
    facts = recap.week_facts(_board(nets={"Aces": -3, "Duffers": -1, "Hackers": -1, "Yips": 2}), 6, "2026-12-07")
    facts["holes"] = {"Aces": {h: -1 if h <= 3 else 0 for h in range(1, 10)},
                      "Duffers": {h: -1 if h in (2, 5) else 1 if h == 8 else 0 for h in range(1, 10)},
                      "Hackers": {h: -1 if h in (4, 6) else 1 if h == 9 else 0 for h in range(1, 10)},
                      "Yips": {h: 1 if h in (1, 3) else 0 for h in range(1, 10)}}
    great = lambda t: [{"id": h, "player": t, "at": float(h), "level": 9, "bad": False, "what": f"{t} on {h}", "hole": h}
                       for h in range(1, 10)]
    found = {t: {"key": t, "moments": great(t), "ats": []} for t in ("Aces", "Duffers", "Hackers", "Yips")}
    clips = recap.choose(facts, found, budget=recap.INTRO_SECONDS + recap.OUTRO_SECONDS + 9 * recap.CLIP_SECONDS)
    # The pack's one team takes one, however big its share; every slot's still filled, each team's cap kept.
    assert len(clips) == 9 and sum(c["team"] == "Yips" for c in clips) == 1
    assert max(sum(c["team"] == t for c in clips) for t in found) <= recap.PER_TEAM


def test_a_beat_its_reel_already_has_plays_from_the_reel_told_as_the_beat():
    # The reel praised the 310 yd drive; it went out of bounds and cost the lead: that's what it's told as.
    found = {"Aces": {"key": "a", "moments": [{"id": 1, "at": 5.0, "hole": 4, "what": "Mike bombs it 310 yd", "bad": False,
                                               "level": 7}], "ats": [5.0]}}
    turns = {"Aces": [{"id": 1, "hole": 4, "what": "Mike goes out of bounds on 4", "bad": True, "beat": "cost"},
                      {"id": 2, "hole": 5, "what": "Mike makes it", "bad": False, "turn": True}],
             "Duffers": [{"id": 3, "hole": 4, "what": "Tony misses", "bad": True, "turn": True}]}
    out = recap.with_turns(found, turns, {2: (["p"], 1.0)}, {"Aces": "a", "Duffers": "d"})
    assert [(m["id"], m["at"], m["what"], m["bad"], m.get("beat")) for m in out["Aces"]["moments"]] == \
        [(1, 5.0, "Mike goes out of bounds on 4", True, "cost"), (2, 1.0, "Mike makes it", False, None)]
    assert "Duffers" not in out and found["Aces"]["moments"][0]["bad"] is False   # (nothing cut: no footage)


def test_a_finish_plays_from_its_own_playlist():
    s3 = FakeS3({ROOT + "reels/7/finish/finish.m3u8": b"#EXTM3U\n#EXTINF:4.000,\ns1/stream36.ts\n#EXT-X-ENDLIST\n"})
    assert recap.reel_playlist(s3, "b", "", "7", finish=True) == [[("finish/s1/stream36.ts", 4.0)]]


def test_a_reel_two_teams_share_gives_each_its_own_players_shots():
    reels = {"7": {"moments": _moments(("Mike", 0, 2, False), ("tony", 20, 2, False), ("Ghost", 40, 2, False))},
             "8": {"moments": _moments(("Lou B", 0, 2, False), ("Mike", 20, 2, False))}}
    found = recap.footage(reels, {"Aces": "7", "Duffers": "7", "Hackers": "8", "Yips": "9"},
                          League(FOUR).team_players)
    # Hackers' reel is theirs alone, but Mike's shot in it an Ace's (a round shared, the Aces since on another).
    assert {t: [m["player"] for m in f["moments"]] for t, f in found.items()} == \
        {"Aces": ["Mike"], "Duffers": ["tony"], "Hackers": ["Lou B"]}
    assert found["Aces"]["ats"] == [0, 20, 40]
    # The Duffers' finish in it, though none of its highlights are theirs, is still theirs to end on.
    reels["7"]["moments"] = reels["7"]["moments"][:1]
    reels["7"]["finish"] = {"at": 60.0, "id": 9, "player": "Tony", "hole": 9, "what": "Tony holes out to finish"}
    found = recap.footage(reels, {"Aces": "7", "Duffers": "7"}, League(FOUR).team_players)
    assert (found["Duffers"]["moments"], found["Duffers"]["finish"]["id"]) == ([], 9)
    assert "finish" not in found["Aces"]


def test_each_team_ends_on_its_own_finish_cut_on_its_own_where_the_reels_isnt_it():
    found = {"Aces": {"key": "7", "moments": [], "ats": [], "finish": {"at": 60.0, "id": 9, "player": "Mike"}},
             "Duffers": {"key": "7", "moments": _moments(("tony", 0, 2, False)), "ats": [0]},
             "Yips": {"key": "8", "moments": _moments(("Gus", 0, 2, False)), "ats": [0],
                      "finish": {"at": 30.0, "id": 4, "player": "Gus"}}}
    mine = lambda i, who: {"id": i, "ts": 100.0, "player": who, "hole": 9, "what": f"{who} to finish", "bad": False,
                           "level": 5, "post": 9.0, "stop": None, "must": 0.0, **({"rest": 12.0} if i == 11 else {})}
    # The Aces': the reel's (one shot); the Duffers' (a shared reel's, theirs not in it) and the Yips' (best
    # ball by net: Bea's ball, not Gus's) to cut; the Hackers' none: a team with nothing.
    got = recap.with_finishes(found, {"Aces": mine(9, "Mike"), "Duffers": mine(10, "Tony"), "Yips": mine(11, "Bea"),
                                      "Hackers": None}, {"Aces": "7", "Duffers": "7", "Yips": "8", "Hackers": "9"})
    assert got["Aces"]["finish"] == found["Aces"]["finish"] and "Hackers" not in got
    assert (got["Duffers"]["finish"]["at"], got["Yips"]["finish"]["player"]) == (None, "Bea")
    assert [m["id"] for m in recap.finishes_to_cut(got)] == [10, 11]
    facts = recap.week_facts(_board(), 6, "2026-12-07")
    assert recap.digest(facts, got) != recap.digest(facts, found)
    # Cut: where each is in its own playlist, settling where it was logged; one that couldn't be, out.
    cut = recap.cut_finishes(got, {11: ([[("s2/x.ts", 4.0)]], 3.0)})
    assert cut["Yips"]["finish"] == {"at": 3.0, "id": 11, "player": "Bea", "hole": 9, "what": "Bea to finish", "bad": False,
                                     "level": 5, "parts": [[("s2/x.ts", 4.0)]], "src": "s", "settled": 8.0}
    assert "finish" not in cut["Duffers"] and cut["Aces"] == got["Aces"]
    # The reel's finish not the team's own (none of its players' balls seen holed): none.
    assert "finish" not in recap.with_finishes(found, {"Yips": None}, {"Yips": "8"})["Yips"]
    # A team with nothing else, its finish not cut: out.
    got = recap.with_finishes({}, {"Aces": mine(9, "Mike")}, {"Aces": "7"})
    assert got["Aces"]["moments"] == [] and recap.cut_finishes(got, {}) == {}


def test_a_best_balls_card_by_net_is_the_sims():
    card = {"par": {str(h): 4 for h in range(1, 10)}, "index": {str(h): h for h in range(1, 10)},
            "handicap": {"max_hole_score": {"amountOverPar": 4}}}
    # Bo's two strokes fall on 1 and 2 (the hardest): his 5 on 1 nets 4, as Al's 4 does; on 2 his 5 nets
    # par and beats Al's 5. Al's 9 on 3 counts as 8 (par + 4): Bo's 8 there's no better.
    al = {"players": json.dumps(["Al"]), "scores": json.dumps({"1": 4, "2": 5, "3": 9}), "strokes": 0}
    bo = {"players": json.dumps(["Bo"]), "scores": json.dumps({"1": 5, "2": 5, "3": 8}), "strokes": 2}
    sim = {1: 0, 2: 0, 3: 4}
    assert recap.net_card([al, bo], card, sim) == {1: ["Al", "Bo"], 2: ["Bo"], 3: ["Al", "Bo"]}
    # A hole the sim scored otherwise (strokes placed some other way): not told.
    assert recap.net_card([al, bo], card, {**sim, 2: 1}) == {1: ["Al", "Bo"], 3: ["Al", "Bo"]}
    # No card, a handicap missing, or one side: none.
    assert recap.net_card([al, bo], None, sim) == {}
    assert recap.net_card([al, {**bo, "strokes": None}], card, sim) == {}
    assert recap.net_card([al], card, sim) == {}
    assert recap.net_card([al, bo], {**card, "index": {**card["index"], "2": None}}, sim) == {}
    assert recap.net_card([al, bo], {**card, "index": {**card["index"], "2": 0}}, sim) == {}


def test_a_best_ball_teams_net_card_is_of_its_reels_round(tmp_path):
    e = _engine(tmp_path, League(FOUR))
    e.league.week_cards[6] = {"par": {str(h): 4 for h in range(10, 19)}, "index": {str(h): h - 9 for h in range(10, 19)},
                              "handicap": {"max_hole_score": {"amountOverPar": 4}}}

    def row(team, who, scores, strokes, uuid, fmt="best_ball"):
        return e.store.db.execute(
            "INSERT INTO rounds (session_id, ended_at, date, side, holes, is_league, players, team, format, scores,"
            " strokes, round_uuid) VALUES (?, 1000, '2026-12-01', 'x', 9, 1, ?, ?, ?, ?, ?, ?)",
            (e.store.session_id, json.dumps([who]), team, fmt, json.dumps(scores), strokes, uuid)).lastrowid
    aces = row("Aces", "Mike", {"10": 4, "11": 5}, 0, "u1")
    row("Aces", "Sarah", {"10": 5, "11": 5}, 1, "u1")              # her stroke on 10: a net par, as Mike's
    row("Aces", "Sarah", {"10": 9, "11": 3}, 0, "u0")              # another round of theirs: not this one
    yips = row("Yips", "Gus", {"10": 4}, 0, "u2", fmt=None)       # no format kept: by gross
    row("Yips", "Bea", {"10": 3}, 0, "u2", fmt=None)
    e.store.record_week_result(6, "2026-12-06", "Aces", 0, aces, {10: 0, 11: 1})
    e.store.record_week_result(6, "2026-12-06", "Yips", -1, yips, {10: -1})
    assert e._net_cards(6, {"Aces": str(aces), "Yips": str(yips)}) == {"Aces": {10: ["Mike", "Sarah"], 11: ["Mike", "Sarah"]}}
    assert e._net_cards(7, {"Aces": str(aces)}) == {}            # no card that week


def test_a_paired_moment_is_told_by_its_approach_alone():
    reels = {"7": {"moments": [{"at": 4.0, "then_at": 16.0, "id": 1, "player": "Mike", "hole": 18, "level": 9, "bad": False,
                                "what": "Mike stuffs it to 10 ft from 192 yd, and holes the 10 ft putt for eagle on 18",
                                "alone": "Mike stuffs it to 10 ft from 192 yd on 18 to set up eagle"}]}}
    found = recap.footage(reels, {"Aces": "7"}, {})["Aces"]
    (m,) = found["moments"]
    assert m["what"] == "Mike stuffs it to 10 ft from 192 yd on 18 to set up eagle"   # (its clip's the approach)
    assert found["ats"] == [4.0, 16.0]   # ...stopping before the putt


def test_a_moment_moved_or_rescored_in_its_reel_rebuilds_the_recap():
    facts = recap.week_facts(_board(), 6, "2026-12-07")
    reels = {"7": {"cuts": [[1, 12.0, None, None]], "moments": _moments(("Mike", 0, 2, False))}}
    one = recap.digest(facts, recap.footage(reels, {"Aces": "7"}, {}))
    reels["7"]["moments"][0]["at"] = 3.0
    two = recap.digest(facts, recap.footage(reels, {"Aces": "7"}, {}))
    reels["7"]["moments"][0]["hole"] = 9
    assert len({one, two, recap.digest(facts, recap.footage(reels, {"Aces": "7"}, {}))}) == 3


def test_a_change_to_how_a_card_is_drawn_rebuilds_the_recap(monkeypatch):
    from commentator import burn

    facts = recap.week_facts(_board(), 6, "2026-12-07")
    one = recap.digest(facts, {})
    monkeypatch.setattr(burn, "CARD_LOOK", burn.CARD_LOOK + 1)
    assert recap.digest(facts, {}) != one
    # ...as does a change to whose ball counted on a hole (a card corrected): another's shot can show.
    assert recap.digest(facts, {}, None, {"Aces": {3: ["Mike"]}}) != recap.digest(facts, {}, None, {"Aces": {3: ["Rob"]}})
    # ...or to how good a turn's shot was (it's picked between by that).
    turn = {"id": 1, "what": "x", "level": 7}
    assert recap.digest(facts, {}, {"Aces": [turn]}) != recap.digest(facts, {}, {"Aces": [{**turn, "level": 8}]})
    # ...or to ffmpeg's coming (clips trimmed, more of them fitting).
    assert recap.digest(facts, {}, trim=True) != recap.digest(facts, {})


def test_a_clip_runs_for_its_lines_but_not_into_the_next_moment_or_past_its_part():
    reel = [[(f"s1/a{i}.ts", 4.0) for i in range(10)], [(f"s2/b{i}.ts", 4.0) for i in range(10)]]
    # 1 s in the first part: from 0 (a second before, clamped to the part) for its 6 s of lines.
    segs, skew, _ = recap.cut({"at": 1.0}, reel, [1.0, 50.0], 6.0)
    assert [u for u, _ in segs] == ["s1/a0.ts", "s1/a1.ts", "s1/a2.ts"] and skew == 0.0
    # Long lines: stopped short of the next moment a few seconds on.
    segs, skew, _ = recap.cut({"at": 9.0}, reel, [9.0, 21.0], 30.0)
    assert [u for u, _ in segs] == ["s1/a2.ts", "s1/a3.ts", "s1/a4.ts"] and skew == 0.0
    # The end of its part.
    # The next moment's mark under a second on: still a second past this one's swing (its mark's a second before it).
    segs, skew, length = recap.cut({"at": 6.0}, reel, [6.0, 6.8], 30.0)
    assert (skew, skew + length) == (1.0, 4.0) and [u for u, _ in segs] == ["s1/a1.ts"]
    segs, _, _ = recap.cut({"at": 33.0}, reel, [33.0], 30.0)
    assert segs[-1][0] == "s1/a9.ts"
    assert recap.cut({"at": 500.0}, reel, [500.0], 5.0) is None


def test_a_clip_runs_on_till_its_ball_is_seen_at_rest():
    reel = [[(f"s1/a{i}.ts", 4.0) for i in range(10)]]
    # A long putt with little said: past CLIP_MIN, till it's at rest (12 s after its mark)...
    _, _, length = recap.cut({"at": 9.0, "settled": 12.0}, reel, [9.0, 40.0], 2.0)
    assert length == recap.LEAD + 12.0 > recap.CLIP_MIN
    _, _, length = recap.cut({"at": 9.0, "settled": 3.0}, reel, [9.0, 40.0], 2.0)
    assert length == recap.CLIP_MIN   # (a quick one: the clip's own length)
    # ...but still not into the next moment.
    _, _, length = recap.cut({"at": 9.0, "settled": 12.0}, reel, [9.0, 18.0], 2.0)
    assert length == 18.0 - recap.LEAD - (9.0 - recap.LEAD)


def test_the_script_says_what_is_missing():
    clips = [{"team": "Aces"}, {"team": "Yips"}]
    raw = json.dumps({"intro": [{"speaker": "pbp", "text": "Week six is in."}],
                      "clips": [{"clip": 0, "lines": [{"speaker": "color", "text": "Mike stuck it."}]},
                                {"clip": 5, "lines": [{"speaker": "pbp", "text": "No such clip."}]}],
                      "outro": []})
    lines, problems = recap.script(raw, clips, ["pbp", "color"])
    assert lines["intro"] == [("pbp", "Week six is in.")] and lines["clips"] == {0: [("color", "Mike stuck it.")]}
    assert problems == ["give the intro two or three lines: the hook, then the storylines", "write the outro",
                        "write lines for clip 1", "give each clip two lines, the shot set up then called (clip 0)"]


def _reel_objects(key, session, n):
    names = [f"seg{i}.ts" for i in range(n)]
    pl = "\n".join(["#EXTM3U"] + [f"#EXTINF:4.000,\n{session}/{x}" for x in names] + ["#EXT-X-ENDLIST"])
    objs = {f"{ROOT}reels/{key}/{session}/{x}": x.encode() for x in names}
    objs[f"{ROOT}reels/{key}/reel.m3u8"] = pl.encode()
    return objs


def test_a_final_week_gets_its_recap_built_once(tmp_path, monkeypatch):
    league = League(FOUR)
    e = _engine(tmp_path, league)
    p = e.cfg.publish
    p.enabled, p.bucket, p.season_start = True, "b", "10-01"
    e._league_page_on = True

    def row(players):
        return e.store.db.execute("INSERT INTO rounds (session_id, ended_at, date, side, holes, is_league, players)"
                                  " VALUES (?, ?, '2026-12-01', 'x', 9, 1, ?)",
                                  (e.store.session_id, 1000 + 3600 * row.n, json.dumps(players))).lastrowid
    row.n = 0
    aces = row(["Mike", "Sarah"])
    row.n = 1
    yips = row(["Gus", "Bea"])
    e.store.record_week_result(6, "2026-12-06", "Aces", -5, aces)
    e.store.record_week_result(6, "2026-12-06", "Yips", 3, yips)
    e.board = _board()
    old = {f"{ROOT}recaps/2025-11-01-w2/recap.json": b"{}"}
    s3 = FakeS3({**_reel_objects(str(aces), "s1", 20), **_reel_objects(str(yips), "s2", 10), **old,
                 f"{ROOT}recaps.json": json.dumps({"recaps": {"2025-11-01-w2": {"week": 2, "end_date": "2025-11-01"}}}).encode(),
                 f"{ROOT}reels.json": json.dumps({"reels": {
                     str(aces): {"moments": _moments(("Mike", 2.0, 3, False), ("Sarah", 40.0, 2, False))},
                     str(yips): {"moments": _moments(("Gus", 6.0, 2, False)),
                                 "finish": {"at": 30.0, "id": 9, "player": "Gus", "hole": 9, "what": "Gus holes out"}}}}).encode()})
    e._s3 = lambda: s3
    calls = []
    built_from, digest = [], recap.digest
    monkeypatch.setattr(recap, "digest", lambda facts, found, *a, **k: built_from.append(found) or digest(facts, found, *a, **k))

    async def complete(kind, llm, user, images, schema=None, system=None):
        calls.append(user)
        return json.dumps({"intro": [{"speaker": "pbp", "text": "The Aces won week six."},
                                     {"speaker": "color", "text": "And the Yips brought up the rear."}],
                           "clips": [{"clip": i, "lines": [{"speaker": "pbp", "text": "Here it comes."},
                                                           {"speaker": "color", "text": "And there it is."}]} for i in range(3)],
                           "outro": [{"speaker": "color", "text": "The Aces lead the standings."}]})
    e._complete = complete

    async def synth(line, **_):
        return True, Audio(np.zeros(24000 * 2, dtype="float32"), 24000)
    e.speech._synthesize = synth
    asyncio.run(e._build_recap())
    index = json.loads(s3.objects[ROOT + "recaps.json"])["recaps"]
    assert list(index) == ["2026-12-06-w6"]                       # last season's gone
    assert built_from[0]["Yips"]["finish"]["id"] == 9             # its shots not kept: its reel's finish as it is
    assert not any(k.startswith(f"{ROOT}recaps/2025-11-01-w2/") for k in s3.objects)
    assert index["2026-12-06-w6"]["winner"] == "Aces" and index["2026-12-06-w6"]["clips"] == 3
    built = index["2026-12-06-w6"]["built"]
    body = json.loads(s3.objects[f"{ROOT}recaps/2026-12-06-w6/recap-{built}.json"])
    assert [c["team"] for c in body["clips"]] == ["Yips", "Aces", "Aces"]
    # Each clip's line 1.5 s after a second before its moment: Gus's at 6 s (its segment from 4 s),
    # Mike's at 2 s (from 0), Sarah's at 40 s (from 36 s); each clip three segments, the 10 s it runs at least.
    assert [(c["at"], c["lines"][0]["at"]) for c in body["clips"]] == [(0.0, 2.5), (12.0, 14.5), (24.0, 28.5)]
    assert all(s3.objects[f"{ROOT}recaps/2026-12-06-w6/{l['audio']}"][:4] == b"RIFF"
               for part in [body["intro"], body["outro"]] + [c["lines"] for c in body["clips"]] for l in part)
    pl = s3.objects[f"{ROOT}recaps/2026-12-06-w6/recap-{built}.m3u8"].decode()
    assert pl.count("#EXT-X-DISCONTINUITY") == 2 and "s2/seg1.ts" in pl and f"{ROOT}recaps/2026-12-06-w6/s2/seg1.ts" in s3.objects
    # Nothing new: not built again; a changed net: built again.
    asyncio.run(e._build_recap())
    assert len(calls) == 1
    e.board = _board(nets={"Aces": -6, "Duffers": -2, "Hackers": 1, "Yips": 3})
    asyncio.run(e._build_recap())
    assert len(calls) == 2 and "-6" in calls[-1]
    # A team's own finish not its reel's (Bea's ball the card took): cut on its own, apart from any turns.
    from commentator import highlights
    turn_finder, cuts = e._turn_finder, []
    bea = {"id": 10, "ts": 50.0, "player": "Bea", "hole": 9, "what": "Bea holes out to finish", "bad": False,
           "level": 5, "post": 9.0, "stop": None, "must": 0.0, "rest": 11.0}

    def finder(team_reel, cards=None):
        find = turn_finder(team_reel, cards)
        find.played, find.finish = (lambda t: t == "Yips"), (lambda t: bea)
        return find
    monkeypatch.setattr(e, "_turn_finder", finder)
    cut_finishes, ended = recap.cut_finishes, []
    monkeypatch.setattr(recap, "cut_finishes", lambda found, got: ended.append(cut_finishes(found, got)) or ended[-1])
    monkeypatch.setattr(highlights, "cut_alone", lambda c, b, p, ms: cuts.append(ms) or {m["id"]: ([[("s2/seg1.ts", 4.0)]], 2.0) for m in ms})
    e.board = _board(nets={"Aces": -7, "Duffers": -2, "Hackers": 1, "Yips": 3})
    asyncio.run(e._build_recap())
    assert built_from[-1]["Yips"]["finish"] == {"at": None, **{k: bea[k] for k in ("id", "player", "hole", "what", "bad", "level")},
                                                "alone": bea}
    assert cuts == [[], [bea]] and ended[-1]["Yips"]["finish"]["parts"] == [[("s2/seg1.ts", 4.0)]]


def test_a_retry_that_comes_back_empty_keeps_the_first_tries_lines(tmp_path, monkeypatch):
    e = _engine(tmp_path, League(FOUR))
    monkeypatch.setattr(recap, "prompt", lambda facts, clips, names: ("write it", "facts"))
    calls = []
    first = {"intro": [{"speaker": "pbp", "text": "The Aces won week six."}],
             "clips": [{"clip": 0, "lines": [{"speaker": "pbp", "text": "Here it comes."}]}], "outro": []}

    async def complete(kind, llm, user, images, schema=None, system=None):
        calls.append(user)
        return json.dumps(first) if len(calls) == 1 else "{}"   # the retry cut off
    e._complete = complete
    lines = asyncio.run(e._write_recap({"week": 6}, [{"team": "Aces"}]))
    assert len(calls) == 2
    assert lines["intro"] == [("pbp", "The Aces won week six.")] and lines["clips"] == {0: [("pbp", "Here it comes.")]}


def test_both_weeks_due_together_get_their_recaps_even_when_one_fails(tmp_path):
    league = League(FOUR)
    e = _engine(tmp_path, league)
    nets = {"Aces": -5, "Duffers": -2, "Hackers": 1, "Yips": 3}
    e.board = Board({w: [Entry(t, n) for t, n in nets.items()] for w in (5, 6, 7)}, league, POINTS + [40.0])
    built = []

    async def build(board, week, today, season):
        built.append(week)
        if week == 6:
            raise RuntimeError("no voice")
    e._build_week_recap = build
    asyncio.run(e._build_recap())
    assert built == [6, 7]   # (week 5, due another day, was the last due date's)


def test_a_rebuilds_leftovers_stay_an_hour_for_a_page_still_playing_the_last():
    s3 = FakeS3({})
    body = {"week": 6, "duration": 30.0, "clips": [], "rows": []}
    base = f"{ROOT}recaps/w6/a/"

    def build(name, at):
        recap.publish(s3, "b", "", "w6", body, [], [], [(f"a/{name}.wav", b"RIFF")], name, clock=lambda: at)
    build("one", 1000)
    build("two", 1060)                      # a minute on: "one" stays for a page still on it
    assert {base + "one.wav", base + "two.wav"} <= set(s3.objects)
    build("three", 1060 + recap.RETIRE_SECONDS)
    assert base + "one.wav" not in s3.objects and {base + "two.wav", base + "three.wav"} <= set(s3.objects)
    # Another week's build later on clears this one's too.
    recap.publish(s3, "b", "", "w7", {**body, "week": 7}, [], [], [], "w7", clock=lambda: 1060 + 3 * recap.RETIRE_SECONDS)
    assert base + "two.wav" not in s3.objects and base + "three.wav" in s3.objects
    assert "retired" not in json.loads(s3.objects[f"{ROOT}recaps.json"])["recaps"]["w6"]


def test_a_clips_leaderboard_is_drawn_into_its_video(monkeypatch):
    from commentator import burn

    s3 = FakeS3({ROOT + "reels/7/s1/a.ts": b"A", ROOT + "reels/7/s1/b.ts": b"B", ROOT + "reels/8/s2/c.ts": b"C"})
    board = {"thru": 1, "rows": [{"place": 1, "tied": False, "name": "Aces", "net": -1, "on": True}]}
    body = {"week": 6, "duration": 12.0, "rows": [], "clips": [{"at": 0.0, "lines": []}, {"at": 4.0, "board": board, "lines": []}]}
    video, sources = [[("s2/c.ts", 4.0)], [("s1/a.ts", 4.0), ("s1/b.ts", 4.0)]], ["reels/8", "reels/7"]
    drawn = []
    monkeypatch.setattr(burn, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(burn, "clip", lambda ff, segs, b: drawn.append(segs) or [x + b"+board" for x in segs])
    parts, srcs, made = recap.make_clips(s3, "b", "", "w6", body, video, sources)
    assert drawn == [[b"A", b"B"]] and parts[0] == video[0] and [d for _, d in parts[1]] == [4.0, 4.0]
    assert srcs == ["reels/8", "recaps/w6"]
    assert sorted(made.values()) == [b"A+board", b"B+board"] and body["clips"][1]["burned"] and "burned" not in body["clips"][0]
    recap.publish(s3, "b", "", "w6", body, parts, srcs, [], "h", clock=lambda: 1000, made=made)
    assert {s3.objects[f"{ROOT}recaps/w6/{u}"] for u, _ in parts[1]} == {b"A+board", b"B+board"}
    assert s3.objects[f"{ROOT}recaps/w6/s2/c.ts"] == b"C"
    # Built again: the clip already drawn isn't drawn again. Without ffmpeg, the page draws the board.
    again = {**body, "clips": [{"at": 4.0, "board": board, "lines": []}]}
    assert recap.make_clips(s3, "b", "", "w6", again, video[1:], ["reels/7"])[2] == {}
    assert len(drawn) == 1
    monkeypatch.setattr(burn, "ffmpeg", lambda: None)
    plain = {**body, "clips": [{"at": 4.0, "board": board, "lines": []}]}
    assert recap.make_clips(s3, "b", "", "w6", plain, video[1:], ["reels/7"]) == (video[1:], ["reels/7"], {})
    assert "burned" not in plain["clips"][0]


def test_a_clip_is_trimmed_to_its_moment_and_its_lines_timed_to_it(monkeypatch):
    from commentator import burn

    reel = [[(f"s1/a{i}.ts", 4.0) for i in range(10)]]
    # From 1 s before its moment at 6 s (2 s into a1), for its lines and a tail: 8 s, not the 12 of its segments.
    segs, skew, length = recap.cut({"at": 6.0}, reel, [6.0, 40.0], 4.0)
    assert ([u for u, _ in segs], skew, length) == (["s1/a1.ts", "s1/a2.ts", "s1/a3.ts"], 1.0, 8.0)
    facts = recap.week_facts(_board(), 6, "2026-12-07")
    clips = [{"team": "Aces", "key": "7", "at": 6.0}, {"team": "Yips", "key": "7", "at": 30.0}]
    lines = {"intro": [], "outro": [], "clips": {0: [("pbp", "a"), ("color", "b")], 1: [("pbp", "c")]}}
    voices = {("clip", 0, 0): (2.0, "a.wav"), ("clip", 0, 1): (7.0, "b.wav"), ("clip", 1, 0): (1.0, "c.wav")}
    cuts = [(segs, skew, length), ([("s1/a7.ts", 4.0), ("s1/a8.ts", 4.0)], 1.0, 8.0)]
    body, video, sources = recap.timeline(facts, clips, lines, voices, cuts, trim=True)
    # Timed trimmed: the second clip from 8 s, its line 1.5 s in (the page holds the video for a line running long).
    assert [(c["at"], [ln["at"] for ln in c["lines"]], c["_cut"]) for c in body["clips"]] == \
        [(0.0, [1.5, 3.8], [1.0, 8.0]), (8.0, [9.5], [1.0, 8.0])]
    s3 = FakeS3({ROOT + f"reels/7/s1/a{i}.ts": b"%d" % i for i in range(10)})
    trimmed = []

    def trim(ff, data, start, seconds, board):
        trimmed.append((data, start, seconds))
        if data[0] == b"7":
            raise RuntimeError("bad segment")
        return [(b"t%d" % n, d) for n, d in enumerate(burn.trim_plan(seconds))]
    monkeypatch.setattr(burn, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(burn, "trim", trim)
    out, srcs, made = recap.make_clips(s3, "b", "", "w6", body, video, sources)
    assert trimmed == [([b"1", b"2", b"3"], 1.0, 8.0), ([b"7", b"8"], 1.0, 8.0)]
    assert [[d for _, d in p] for p in out] == [[4.0, 4.0], [4.0, 4.0]] and sorted(made.values()) == [b"t0", b"t1"]
    assert srcs == ["recaps/w6", "reels/7"] and all(u.startswith("b/") for u, _ in out[0])
    # The one it couldn't trim plays its whole segments, its line on from its moment in them.
    assert [(c["at"], [ln["at"] for ln in c["lines"]]) for c in body["clips"]] == [(0.0, [1.5, 3.8]), (8.0, [10.5])]
    assert burn.trim_plan(8.21) == [4.0, 4.21] and burn.trim_plan(6.5) == [4.0, 2.5] and burn.trim_plan(0.3) == [0.3]
    assert "_cut" not in body["clips"][0] and body["duration"] == 16.0


@pytest.mark.parametrize("fps", [25, 30])
def test_a_clip_is_trimmed_to_the_second_with_its_board(tmp_path, fps):
    from commentator import burn

    ff = burn.ffmpeg()
    if not ff:
        pytest.skip("needs ffmpeg")
    import re
    import subprocess

    # 12 s of reel in three segments, timestamps on from 100 s: 6.5 s from 1.5 s in, its board drawn in.
    segs = []
    for i in range(3):
        seg = tmp_path / f"s{i}.ts"
        subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", f"testsrc=s=320x180:d=4:r={fps}", "-f", "lavfi", "-i",
                        "sine=r=44100:d=4", "-c:v", "libx264", "-c:a", "aac", "-output_ts_offset", str(100 + 4 * i),
                        "-f", "mpegts", str(seg)], check=True)
        segs.append(seg.read_bytes())
    board = {"thru": 3, "rows": [{"place": 1, "tied": False, "name": "Aces", "net": -2, "on": True}]}
    out = burn.trim(ff, segs, 1.5, 6.5, board)
    assert [d for _, d in out] == [4.0, 2.5]
    for n, (data, d) in enumerate(out):
        f = tmp_path / f"o{n}.ts"
        f.write_bytes(data)
        info = subprocess.run([ff, "-hide_banner", "-i", str(f)], capture_output=True, text=True).stderr
        assert "Video:" in info and "Audio:" in info
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info)
        assert abs(int(m.group(2)) * 60 + float(m.group(3)) - d) < 0.15
        frames = subprocess.run([ff, "-hide_banner", "-i", str(f), "-map", "0:v", "-f", "null", "-"],
                                capture_output=True, text=True).stderr
        assert abs(int(re.findall(r"frame=\s*(\d+)", frames)[-1]) - fps * d) <= 2   # its picture all there
    # Played on from one to the next: their timestamps never go back across the join.
    joined = tmp_path / "joined.ts"
    joined.write_bytes(b"".join(data for data, _ in out))
    md5 = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-i", str(joined), "-map", "0:v", "-c", "copy",
                          "-f", "framemd5", "-"], capture_output=True, text=True, check=True).stdout
    dts = [int(ln.split(",")[1]) for ln in md5.splitlines() if ln and not ln.startswith("#")]
    assert len(dts) > 150 and all(a < b for a, b in zip(dts, dts[1:]))


def test_the_leaderboard_drawn_in_keeps_off_the_recordings_bars(tmp_path):
    from commentator import burn

    ff = burn.ffmpeg()
    if not ff:
        pytest.skip("needs ffmpeg")
    import re
    import subprocess

    # 2 s of a grey 4:3 picture in a 16:9 frame, black either side, timestamps from 100 s.
    seg = tmp_path / "in.ts"
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=240x180:d=2:r=10", "-vf", "pad=320:180:40:0:black",
                    "-c:v", "libx264", "-output_ts_offset", "100", "-f", "mpegts", str(seg)], check=True)
    board = {"thru": 3, "rows": [{"place": 1, "tied": False, "name": "Aces", "net": -2, "on": True}]}
    out = tmp_path / "out.ts"
    out.write_bytes(burn.clip(ff, [seg.read_bytes()], board)[0])
    assert burn.frame(ff, seg)[2] == 40 / 320
    raw = subprocess.run([ff, "-v", "error", "-i", str(out), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True).stdout
    img = np.frombuffer(raw, np.uint8).reshape(180, 320)
    dark = np.argwhere(img[:, 40:280] < 60)   # the board, on the grey picture
    assert len(dark) and dark[:, 1].max() + 40 < 280 and img[:, 282:].max() < 30   # inside the picture, the bar still black
    start = lambda f: re.search(r"start: ([\d.]+)", subprocess.run([ff, "-hide_banner", "-i", str(f)], capture_output=True,
                                                                   text=True).stderr).group(1)
    assert float(start(seg)) > 100 and start(out) == start(seg)   # its timestamps as they were


def test_the_opening_and_closing_cards_are_made_into_the_video(monkeypatch):
    from commentator import burn

    s3 = FakeS3({ROOT + "reels/7/s1/a.ts": b"A"})
    body = {"week": 6, "course": "X", "rows": [], "standings": [], "duration": 4.0,
            "intro": [{"text": "i1", "seconds": 2.0}, {"text": "i2", "seconds": 3.0}],
            "clips": [{"at": 0.0, "lines": [{"text": "c", "at": 1.5}]}], "outro": [{"text": "o", "seconds": 1.0}]}
    made = []
    monkeypatch.setattr(burn, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(burn, "probe", lambda ff, seg: {"width": 32, "height": 18, "fps": 30.0, "audio": None})
    monkeypatch.setattr(burn, "card_png", lambda kind, b, w, h: kind.encode())
    monkeypatch.setattr(burn, "card", lambda ff, png, s, like: made.append((png, s)) or [(png + b"%d" % i, d) for i, d in enumerate(burn.card_plan(s))])
    video, sources, segs = recap.burn_cards(s3, "b", "", "w6", json.loads(json.dumps(body)) | {}, [[("s1/a.ts", 4.0)]], ["reels/7"])
    assert made == [(b"intro", 7.6), (b"outro", 3.3)]   # its lines, from CARD_LEAD in, and a TAIL after
    assert sources == ["card", "reels/7", "card"] and [[d for _, d in p] for p in video] == [[4.0, 3.6], [4.0], [3.3]]
    assert sorted(segs.values()) == [b"intro0", b"intro1", b"outro0"]
    out = dict(body)
    video, sources, segs = recap.burn_cards(s3, "b", "", "w6", out, [[("s1/a.ts", 4.0)]], ["reels/7"])
    assert out["cards"] and out["intro"] == out["outro"] == [] and out["duration"] == 14.9
    assert [(c.get("card"), c["at"], [ln["at"] for ln in c["lines"]]) for c in out["clips"]] == \
        [("intro", 0.0, [0.8, 3.1]), (None, 7.6, [9.1]), ("outro", 11.6, [12.4])]
    # Up already: not made again. Without ffmpeg, as it was.
    s3.objects.update({ROOT + "recaps/w6/" + u: b"x" for p in (video[0], video[2]) for u, _ in p})
    made.clear()
    assert recap.burn_cards(s3, "b", "", "w6", dict(body), [[("s1/a.ts", 4.0)]], ["reels/7"])[2] == {} and made == []
    monkeypatch.setattr(burn, "ffmpeg", lambda: None)
    assert recap.burn_cards(s3, "b", "", "w6", dict(body), [[("s1/a.ts", 4.0)]], ["reels/7"]) == ([[("s1/a.ts", 4.0)]], ["reels/7"], {})


def test_a_card_is_made_as_segments_like_the_clips(tmp_path):
    from commentator import burn

    ff = burn.ffmpeg()
    if not ff:
        pytest.skip("needs ffmpeg")
    import subprocess

    clip = tmp_path / "clip.ts"
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:d=1:r=25", "-f", "lavfi", "-i",
                    "sine=r=44100:d=1", "-c:v", "libx264", "-c:a", "aac", "-f", "mpegts", str(clip)], check=True)
    like = burn.probe(ff, clip)
    assert like == {"width": 320, "height": 180, "fps": 25.0, "audio": (44100, "mono")}
    body = {"week": 6, "course": "X", "rows": [{"place": 1, "tied": False, "name": "Aces", "net": -2, "points": 10}],
            "standings": [{"place": 1, "name": "Aces", "points": 10, "was": 2}]}
    segs = burn.card(ff, burn.card_png("outro", body, 320, 180), 5.0, like)
    assert [d for _, d in segs] == [4.0, 1.0]
    for i, (data, _) in enumerate(segs):
        (tmp_path / f"c{i}.ts").write_bytes(data)
        info = subprocess.run([ff, "-hide_banner", "-i", str(tmp_path / f"c{i}.ts")], capture_output=True, text=True).stderr
        assert "320x180" in info and "44100 Hz, mono" in info
