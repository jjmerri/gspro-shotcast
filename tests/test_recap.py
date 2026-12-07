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
    # The holes the story turned on first (Duffers' rough 4th, where the lead went), none off the
    # week's holes, and the whole field in hole order.
    assert [(c["team"], c["hole"]) for c in clips] == [("Aces", 1), ("Duffers", 2), ("Hackers", 3), ("Duffers", 4), ("Aces", 5)]
    # The winners' finish, cut on its own: last, its shot not shown again from their reel.
    found["Aces"]["finish"] = {"at": 2.0, "id": 2, "player": "Mike", "hole": 5, "what": "Mike holes a 6 ft putt on 5 to finish"}
    fin = recap.choose(facts, found)
    assert [(c["team"], c["hole"], bool(c.get("finish"))) for c in fin] == \
        [("Aces", 1, False), ("Duffers", 2, False), ("Hackers", 3, False), ("Duffers", 4, False), ("Aces", 5, True)]
    assert "THE WINNING FINISH" in recap.prompt(facts, fin, {"pbp": "Ann"})[1]
    # The board's on every clip from the second hole on, two on a hole each with it.
    two = [*fin[:3], {**fin[2], "team": "Duffers"}, *fin[3:]]
    body, _, _ = recap.timeline(facts, two, {"intro": [], "outro": [], "clips": {i: [("pbp", "x")] for i in range(6)}},
                                {("clip", i, 0): (1.0, f"{i}.wav") for i in range(6)}, [([("s.ts", 4.0)], 0.0, 4.0)] * 6)
    assert [(c["hole"], c.get("board", {}).get("thru")) for c in body["clips"]] == \
        [(1, None), (2, 1), (3, 2), (3, 2), (4, 3), (5, 4)]
    user, facts_text = recap.prompt(facts, clips, {"pbp": "Ann"})
    assert "- after hole 4: Aces -2, Duffers -2, Hackers +1, Yips +3" in facts_text
    assert "Going to the hole: -2, leading by 1. How the hole ends (still to come as this shot's hit): even as a team, net, leaving them -2, tied for the lead" in facts_text
    assert "broadcast" in user and "off camera" not in facts_text   # every hole shown
    # Holes no clip showed: the next clip catches up on their turns (the lead changing hands), with
    # the words to.
    gap = recap.choose(facts, {t: {**f, "moments": [m for m in f["moments"] if m["hole"] in (1, 5)]} for t, f in found.items()})
    assert [(c["hole"], c.get("since")) for c in gap] == [(1, None), (5, [
        "Duffers's biggest lead: 2 after hole 2", "Aces were 2 back after hole 2 and came back to win",
        "Halfway, after hole 3: Duffers lead by 1 at -2", "Tied for the lead after hole 4 at -2: Aces, Duffers"])]
    assert "Before it, off camera (no clip showed these): Duffers's biggest lead" in recap.prompt(facts, gap, {"pbp": "Ann"})[1]
    say = lambda n: json.dumps({"intro": [{"speaker": "pbp", "text": "i"}], "outro": [{"speaker": "pbp", "text": "o"}],
                                "clips": [{"clip": i, "lines": [{"speaker": "pbp", "text": "w " * n}, {"speaker": "pbp", "text": "w"}]} for i in (0, 1)]})
    assert recap.script(say(recap.CLIP_WORDS + 10), gap, ["pbp"])[1] == ["keep each clip's lines to 36 words between them, 52 catching up off camera (clip 0)"]
    # The net leaderboard going to a hole, the clip's team marked.
    assert recap.board(story, 3, "Yips", {r["team"]: r for r in facts["rows"]}) == {"thru": 4, "rows": [
        {"place": 1, "tied": True, "name": "Aces", "net": -2}, {"place": 1, "tied": True, "name": "Duffers", "net": -2},
        {"place": 3, "tied": False, "name": "Hackers", "net": 1}, {"place": 4, "tied": False, "name": "Yips", "net": 3, "on": True}]}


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


def test_the_script_says_what_is_missing():
    clips = [{"team": "Aces"}, {"team": "Yips"}]
    raw = json.dumps({"intro": [{"speaker": "pbp", "text": "Week six is in."}],
                      "clips": [{"clip": 0, "lines": [{"speaker": "color", "text": "Mike stuck it."}]},
                                {"clip": 5, "lines": [{"speaker": "pbp", "text": "No such clip."}]}],
                      "outro": []})
    lines, problems = recap.script(raw, clips, ["pbp", "color"])
    assert lines["intro"] == [("pbp", "Week six is in.")] and lines["clips"] == {0: [("color", "Mike stuck it.")]}
    assert problems == ["write the outro", "write lines for clip 1", "give each clip two lines, the shot set up then called (clip 0)"]


def _reel_objects(key, session, n):
    names = [f"seg{i}.ts" for i in range(n)]
    pl = "\n".join(["#EXTM3U"] + [f"#EXTINF:4.000,\n{session}/{x}" for x in names] + ["#EXT-X-ENDLIST"])
    objs = {f"{ROOT}reels/{key}/{session}/{x}": x.encode() for x in names}
    objs[f"{ROOT}reels/{key}/reel.m3u8"] = pl.encode()
    return objs


def test_a_final_week_gets_its_recap_built_once(tmp_path):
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
                     str(yips): {"moments": _moments(("Gus", 6.0, 2, False))}}}).encode()})
    e._s3 = lambda: s3
    calls = []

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
