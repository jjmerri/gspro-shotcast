"""A league week's recap: the parts of the app's recap (commentator/recap.py) that need no database,
bucket, model or voice, shared with RoundLocker Cloud so both tell a week the same way. The app imports
them from here.

`week_facts` reads a week off a Board (its rows, the standings it leaves, who didn't post); with each
team's net to par per hole added as facts["holes"] (team -> {hole: net}), `race` tells the week as
one tournament. `choose` picks the clips from each team's moments (team -> {key, moments, finish?},
each moment {id, at, hole, what, level, bad, player}); `prompt` and `schema` ask a model for the
lines, and `script` reads what it wrote. `turn_moments` asks for the shots a lead turned on
(roundlocker_scoring.highlights.turn_shot of a team's round).

Names (teams, players, the course) go into the prompt as they are: a caller with untrusted ones
cleans them first.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from roundlocker_scoring.board import Board, place, place_points

RECAP_SECONDS = 180.0   # the whole recap, cards and clips (about three minutes: a highlights show segment)
INTRO_SECONDS = 22.0    # what the intro and outro take, for picking how many clips fit
OUTRO_SECONDS = 22.0
CLIP_SECONDS = 16.0     # what a clip takes, for picking how many fit
TRIM_CLIP_SECONDS = 15.0  # ...trimmed to its lines (a two line clip, with its lead in and tail)
PER_TEAM = 3            # moments a leading team (or a big mover) can get; any other, two
LEAD = 1.0              # a clip starts this long before the moment's mark in its reel (`at`, a second before the shot)
LINE_START = 1.5        # its first line this long after that, as the swing comes
LINE_GAP = 0.3
TAIL = 1.5              # the clip runs this long past its last line
CLIP_MIN = 8.0          # long enough to see where the ball went
CLIP_MAX = 25.0
CLIP_WORDS = 36         # a clip's lines, together: the shot set up, then how it went
CATCH_UP_WORDS = 16     # more for a clip that first catches up on turns no clip showed
CARD_WORDS = 35         # an intro or outro line
BOARD_ROWS = 5          # the TV-style net leaderboard over a clip: the top this many, and the clip's team
CARD_LEAD = 0.8         # a card's first line this long into it
SHOW_LEVEL = 7          # a moment's level (out of 10, with KEY_BONUS) worth a clip: a team outside the week's
                        # top three and the season's top two gets none without one
FINISH_TIES = 2         # winners tied for the win, up to this many, each end the recap on their finish
KEY_BONUS = 2           # a moment on a hole the team's story turned on counts this much more (a turn's shot, one more)
RETIRE_SECONDS = 3600.0  # a rebuild's leftovers stay this long (a player open on the last build still plays them)


def _net(n: int) -> str:
    return "E" if n == 0 else f"{n:+d}"


def week_facts(board: Board, week: int, today: str) -> dict[str, Any]:
    """The week's result and the standings it leaves, by the league file's team names (`team`) with
    their display names: rows best first {team, name, players, net, place, tied, points}, standings
    {team, name, points, place, was} (`was`: the place before this week; None for a first week)."""
    lg = board.league
    entry = lg.week_entry(week) or {}
    posted = board.posted(week)
    nets = [e.net for e in posted]
    rows = []
    for e in posted:
        pos, tied = place(e.net, nets)
        pts = place_points(pos, nets.count(e.net), board.points_table) if board.points_table else None
        rows.append({"team": e.team, "name": lg.team_name(e.team), "players": lg.team_players.get(e.team, []),
                     "net": e.net, "place": pos, "tied": tied, "points": None if pts is None else round(pts, 2)})
    # As the week left them: a later week (one due the same day) isn't in it yet.
    table, _ = Board({w: v for w, v in board.weeks.items() if w <= week}, lg, board.points_table, board.flights).standings(today)
    before, _ = Board({w: v for w, v in board.weeks.items() if w < week}, lg, board.points_table, board.flights).standings(today)
    was = {t: pl for t, _, pl in before}
    standings = [{"team": t, "name": lg.team_name(t), "points": round(p, 2), "place": pl, "was": was.get(t)}
                 for t, p, pl in table]
    return {"week": week, "course": entry.get("course"), "end_date": entry.get("end_date"), "rows": rows,
            "standings": standings, "missed": [lg.team_name(e.team) for e in board.weeks.get(week, []) if e.net is None]}


# ---- the story: the week as one leaderboard, hole by hole ------------------------------------

def _num(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def race(facts: dict) -> dict | None:
    """The week told as one tournament: every team's running net to par after each hole, as if
    they'd gone out together (they play on their own schedules), and the turns in it. From
    facts["holes"] (team -> {hole number: that hole's team net to par}). Every team in the results
    needs one, adding up to its result, all on the same holes: one left out could have led or tied,
    making the story's leads untrue. None otherwise, or with fewer than two teams.
    {holes, teams (best first), after: [{team: running net}] per hole, events: [{hole, teams, text}]
    (a lead changing hands or tied, also `gained`/`lost`: the teams that took it, and that lost it),
    key: team -> the holes its story turned on}."""
    nets = {r["team"]: r["net"] for r in facts["rows"]}
    cards: dict[str, dict[int, int]] = {}
    for t, hs in (facts.get("holes") or {}).items():
        card = {h: v for h, v in ((_num(h), _num(v)) for h, v in (hs or {}).items()) if h is not None and v is not None}
        if t in nets and card and sum(card.values()) == nets[t]:
            cards[t] = card
    if len(nets) < 2 or set(cards) != set(nets) or len({frozenset(c) for c in cards.values()}) != 1:
        return None
    teams = [r["team"] for r in facts["rows"]]
    holes = sorted(next(iter(cards.values())))
    name = {r["team"]: r["name"] for r in facts["rows"]}
    run = {t: 0 for t in teams}
    after = []
    for h in holes:
        for t in teams:
            run[t] += cards[t][h]
        after.append(dict(run))
    events: list[dict] = []
    key: dict[str, set[int]] = {t: set() for t in teams}

    def note(hole: int, who: list[str], text: str, gained: list[str] | None = None, lost_: list[str] | None = None) -> None:
        events.append({"hole": hole, "teams": who, "text": text,
                       **({"gained": gained, "lost": lost_ or []} if gained is not None else {})})
        for t in who:
            key[t].add(hole)

    def names(ts) -> str:   # team names have "and" in them: a list is by commas
        return ", ".join(name[t] for t in ts)

    prev: set[str] = set()
    for i, h in enumerate(holes):
        best = min(after[i].values())
        leaders = {t for t in teams if after[i][t] == best}
        lost = [t for t in teams if t in prev - leaders]
        if len(leaders) == 1 and leaders != prev:
            (t,) = leaders
            verb = "lead" if i == 0 else "pull clear alone" if t in prev else "take the lead"
            note(h, [t] + lost, f"{name[t]} {verb} after hole {h} at {_net(best)}"
                 + (f" (falling back: {names(lost)})" if lost else ""), [t] if i else None, lost)
        elif len(leaders) > 1 and leaders - prev:
            caught = [t for t in teams if t in prev] if len(prev) == 1 else []   # a lone lead gone
            joined = [t for t in teams if t in leaders - prev]
            note(h, joined + caught + lost,
                 f"Tied for the lead after hole {h} at {_net(best)}: {names([t for t in teams if t in leaders])}"
                 + (f" (falling back: {names(lost)})" if lost else ""), joined if i else None, caught + lost)
        prev = leaders

    def margin(i: int) -> tuple[str | None, int]:
        order = sorted(teams, key=lambda t: after[i][t])
        gap = after[i][order[1]] - after[i][order[0]]
        return (order[0], gap) if gap > 0 else (None, 0)

    half = (len(holes) + 1) // 2 - 1
    if len(holes) >= 4:
        top, gap = margin(half)
        if top:
            note(holes[half], [top], f"Halfway, after hole {holes[half]}: {name[top]} lead by {gap} at {_net(after[half][top])}")
    widest = max(range(len(holes)), key=lambda i: (margin(i)[1], -i))
    top, gap = margin(widest)
    if top and gap >= 2 and not (len(holes) >= 4 and widest == half):
        note(holes[widest], [top], f"{name[top]}'s biggest lead: {gap} after hole {holes[widest]}")

    winners = [r["team"] for r in facts["rows"] if r["place"] == 1 and r["team"] in run]
    if len(winners) == 1:
        w = winners[0]
        alone = [i for i in range(len(holes)) if margin(i)[0] == w]
        since = len(holes) - 1
        while since > 0 and since - 1 in alone:
            since -= 1
        if alone and alone[-1] == len(holes) - 1:
            if since == 0:
                note(holes[0], [w], f"{name[w]} led alone after every hole: wire to wire")
            elif since == len(holes) - 1:
                note(holes[since], [w], f"{name[w]} won it on the last hole")
            else:
                note(holes[since], [w], f"{name[w]} led alone from hole {holes[since]} to the finish")
        behind = max(range(len(holes)), key=lambda i: (after[i][w] - min(after[i].values()), -i))
        down = after[behind][w] - min(after[behind].values())
        if down >= 2:
            note(holes[behind], [w], f"{name[w]} were {down} back after hole {holes[behind]} and came back to win")

    swings = []
    for i, h in enumerate(holes):
        for t in teams:
            v = cards[t][h]
            if v <= -2 or v >= 3:
                was = 1 + sum(1 for o in teams if (after[i - 1][o] if i else 0) < (after[i - 1][t] if i else 0))
                now = 1 + sum(1 for o in teams if after[i][o] < after[i][t])
                swings.append((abs(v), h, t, v, was, now))
    for _, h, t, v, was, now in sorted(swings, key=lambda x: (-x[0], x[1]))[:6]:
        move = f", {_ordinal(was)} to {_ordinal(now)}" if was != now else ""
        note(h, [t], f"{name[t]}: {_hole_net(v)} as a team on hole {h}, net{move}")
    events.sort(key=lambda e: holes.index(e["hole"]))
    return {"holes": holes, "teams": teams, "after": after, "events": events, "key": key}


def turn_moments(story: dict, find: Callable[[str, int, str], dict | None]) -> dict[str, list[dict]]:
    """The shots each lead change or tie turned on, cut from the rounds' streams for the clips that show
    it (the reels' picks are a round's best shots, not the race's): the miss of a team that lost the
    lead going over par on the hole; the long putt or hole-out of one that took it (not its tap-in);
    and with neither, the shot that set up a team's birdie that took it. `find(team, hole, want)`:
    highlights.turn_shot of that team's round. Returns team -> moments, `turn`: True."""
    out: dict[str, list[dict]] = {}

    def add(team: str, m: dict | None) -> bool:
        if m is None:
            return False
        have = out.setdefault(team, [])
        if all(x["id"] != m["id"] for x in have):
            have.append({**m, "turn": True})
        return True

    for e in story["events"]:
        if "gained" not in e:
            continue
        i = story["holes"].index(e["hole"])
        v = {t: story["after"][i][t] - (story["after"][i - 1][t] if i else 0) for t in story["teams"]}
        shown = False
        for t in e["lost"]:
            if v[t] > 0:
                shown |= add(t, find(t, e["hole"], "miss"))
        for t in e["gained"]:
            shown |= add(t, find(t, e["hole"], "made"))
        if not shown:
            for t in e["gained"]:
                if v[t] < 0:
                    add(t, find(t, e["hole"], "setup"))
    return out


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# ---- the storylines: what a broadcast follows through the week -------------------------------

SHARES = {"lead": 0.3, "chase": 0.45, "pack": 0.25}   # of the clips, each storyline's (what's left over: the chase's first)
BEAT_DEV = 0.75           # a hole a team played this much better or worse than the field's average is a beat of its story
BEAT_MOVE = 3             # ...as is one that moved it this many places
GREAT_LEVEL = 9           # a storyline's team's shot off its beats this good (a hole-out) is a beat too
BEATS_CUT = 6             # the beats a storyline asks a shot for (cut from the streams), its best first...
TEAM_BEATS = 2            # ...and each of its teams' best this many


def storylines(facts: dict, story: dict) -> list[dict]:
    """The week's storylines (race()'s `story`), as a broadcast follows them: `lead`, how the winners won
    it; `chase`, the fight for the next place (the teams that finished there, and any that were in it
    late in the round, there or better, and fell back); `pack`, the rest of the field fighting for position. Each {kind, title,
    teams, beats}; a beat, a hole that swung a team's week against the field's, or where it took (or
    pulled clear in) the lead or lost (or had to share) it: {team, hole, dir (gain or
    cost), v (the team's net on it), was, now (its place before and after), text, weight}, best first;
    `finished`, the teams that finished in its place (the lead's: its winners)."""
    teams, holes, after = story["teams"], story["holes"], story["after"]
    name = {r["team"]: r["name"] for r in facts["rows"]}
    place_of = {r["team"]: r["place"] for r in facts["rows"]}
    winners = [t for t in teams if place_of[t] == 1]
    rest = [t for t in teams if t not in winners]
    final = after[-1]

    def where(i: int, t: str) -> str:
        if i < 0:
            return "level with the field"
        pos, tied = place(after[i][t], list(after[i].values()))
        return f"{'T' if tied else ''}{_ordinal(pos)}"

    def pos(i: int, t: str) -> int:
        return 1 + sum(1 for o in teams if after[i][o] < after[i][t]) if i >= 0 else 1

    chase = [t for t in rest if final[t] == min(final[o] for o in rest)] if rest else []
    chase_place = place_of[chase[0]] if chase else 0
    fell = [t for t in rest if t not in chase and any(pos(i, t) <= chase_place for i in range(len(holes) // 2, len(holes) - 1))]
    pack = [t for t in rest if t not in chase and t not in fell]
    key = story.get("key") or {}
    turned: dict[tuple[str, int], str] = {}   # (team, hole) -> "gain"/"cost": it took (or pulled clear in) the lead there, or lost it
    prev: set[str] = set()
    for i, h in enumerate(holes):
        lead = {t for t in teams if after[i][t] == min(after[i].values())}
        if i or len(lead) < len(teams):
            for t in lead:
                if t not in prev or (len(lead) == 1 and len(prev) > 1):
                    turned[(t, h)] = "gain"
        gave = prev - lead or (prev if len(prev) == 1 and len(lead) > 1 else set())   # (a sole lead shared: given up)
        for t in gave:
            turned[(t, h)] = "cost"
        prev = lead

    def beats(group: list[str], falling: list[str]) -> list[dict]:
        out = []
        for i, h in enumerate(holes):
            v = {t: after[i][t] - (after[i - 1][t] if i else 0) for t in teams}
            mean = sum(v.values()) / len(v)
            for t in group:
                dev, move, turn = v[t] - mean, pos(i - 1, t) - pos(i, t), turned.get((t, h))
                if abs(dev) < BEAT_DEV and abs(move) < BEAT_MOVE and not turn:
                    continue
                weight = abs(dev) + 0.25 * abs(move) + (1.0 if t in falling and dev > 0 else 0.0) \
                    + (0.5 if h in (key.get(t) or ()) else 0.0) + (1.0 if turn else 0.0)
                # (one the places it moved made a beat, on a hole the field played about as it did: their way)
                way = ("gain" if move > 0 else "cost") if abs(dev) < BEAT_DEV else ("gain" if dev < 0 else "cost")
                out.append({"team": t, "hole": h, "dir": turn or way, "v": v[t],
                            "was": where(i - 1, t), "now": where(i, t), "weight": round(weight, 2),
                            "text": f"{name[t]}: {_hole_net(v[t])} as a team on hole {h} (the field averaged "
                                    f"{mean:+.1f}), {where(i - 1, t)} to {where(i, t)}"})
        return sorted(out, key=lambda b: (-b["weight"], holes.index(b["hole"])))

    def names(ts: list[str]) -> str:
        return ", ".join(name[t] for t in ts)

    out = [{"kind": "lead", "teams": winners, "finished": winners, "beats": beats(winners, []),
            "title": (f"The lead: {names(winners)} won it at {_net(final[winners[0]])}" if len(winners) == 1 else
                      f"The lead: {names(winners)} tied for the win at {_net(final[winners[0]])}")}]
    if chase:
        out.append({"kind": "chase", "teams": chase + fell, "finished": chase, "beats": beats(chase + fell, fell),
                    "title": f"The race for {_ordinal(chase_place)}: " + (
                        f"{names(chase)} finished tied there at {_net(final[chase[0]])}" if len(chase) > 1 else
                        f"{names(chase)} took it alone at {_net(final[chase[0]])}")
                    + (f"; {names(fell)}: in it late in the round, then fell back" if fell else "")})
    if pack:
        lo, hi = min(final[t] for t in pack), max(final[t] for t in pack)
        out.append({"kind": "pack", "teams": pack, "beats": beats(pack, []),
                    "title": f"The pack: {names(pack)}, fighting for position, "
                             + (f"all at {_net(lo)}" if lo == hi else f"between {_net(lo)} and {_net(hi)}")})
    return out


def beat_moments(lines: list[dict], find: Callable[[str, int, str], dict | None]) -> dict[str, list[dict]]:
    """The shot each storyline's best beats (storylines()) swung on, its BEATS_CUT best and each of its
    teams' TEAM_BEATS best: the one that gained
    the most strokes on a hole a team gained on the field, the one that lost the most where it lost
    (highlights.swing_shot, by `find(team, hole, "gain"/"cost")`). Team -> moments, `beat`: the beat's dir."""
    out: dict[str, list[dict]] = {}
    for sl in lines:
        ask = sl["beats"][:BEATS_CUT]
        for t in sl["teams"]:
            ask += [b for b in sl["beats"] if b["team"] == t and b not in ask][:max(0, TEAM_BEATS - sum(b["team"] == t for b in ask))]
        for b in ask:
            m = find(b["team"], b["hole"], b["dir"])
            if m is None:
                continue
            have = out.setdefault(b["team"], [])
            if all(x["id"] != m["id"] for x in have):
                have.append({**m, "turn": True, "beat": b["dir"]})
    return out


def beat_players(lines: list[dict], counted: Callable[[str, int], list[str] | None]) -> dict[str, dict[int, list[str]]]:
    """Whose balls counted on each storyline gain's hole, its team's (best ball; `counted(team, hole)`:
    highlights.counted_players of that team's round), team -> hole -> players (none: it can't be told
    whose, so none's shown for it): a reel's shot by another isn't shown for the beat, its own cut or not."""
    out: dict[str, dict[int, list[str]]] = {}
    for sl in lines:
        for b in sl["beats"]:
            if b["dir"] == "gain" and b["hole"] not in out.get(b["team"], {}) and \
                    (ps := counted(b["team"], b["hole"])) is not None:
                out.setdefault(b["team"], {})[b["hole"]] = list(ps)
    return out


def with_beats(turns: dict[str, list[dict]], beats: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """turn_moments' shots with beat_moments' added: a shot both asked for, once, marked with its beat
    and told as the beat's (strokes gained knows a team ball's penalty; turn_shot's miss doesn't)."""
    out = {t: [dict(m) for m in ms] for t, ms in turns.items()}
    for t, ms in beats.items():
        have = out.setdefault(t, [])
        for m in ms:
            if (x := next((x for x in have if x["id"] == m["id"]), None)) is not None:
                x.update({k: m[k] for k in ("beat", "what", "bad") if k in m})
            else:
                have.append(m)
    return out


def _hole_net(v: int) -> str:
    # Not "birdie": an aggregate team's -2 can be two players' birdies.
    return "even" if v == 0 else f"{abs(v)} {'under' if v < 0 else 'over'}"


def standing(story: dict, team: str, i: int) -> str:
    """Where `team` stood after the race's i-th hole (i -1: before the first): its running net and
    place, "leading by 2" / "tied for the lead" / "3rd, 2 back"."""
    run = story["after"][i] if i >= 0 else {t: 0 for t in story["teams"]}
    mine = run[team]
    best_other = min(v for t, v in run.items() if t != team)
    if mine < best_other:
        where = f"leading by {best_other - mine}"
    elif mine == best_other:
        where = "tied for the lead"
    else:
        pos = 1 + sum(1 for v in run.values() if v < mine)
        where = f"{_ordinal(pos)}, {mine - min(run.values())} back"
    return f"{_net(mine)}, {where}"


def board(story: dict, i: int, team: str, rows: dict[str, dict]) -> dict:
    """The net leaderboard after the race's i-th hole, as a broadcast puts it up going to the next:
    {thru, rows: [{place, tied, name, net, on}]}, the top BOARD_ROWS and `team` (`on`) wherever it is."""
    run = story["after"][i]
    nets = list(run.values())
    out = []
    for n, t in enumerate(sorted(run, key=lambda t: (run[t], story["teams"].index(t)))):
        if n < BOARD_ROWS or t == team:
            pos, tied = place(run[t], nets)
            out.append({"place": pos, "tied": tied, "name": rows.get(t, {}).get("name", t), "net": run[t],
                        **({"on": True} if t == team else {})})
    return {"thru": story["holes"][i], "rows": out}


def _score(m: dict, key: set[int] | None = None) -> float:
    """How much a moment's worth a clip: its level (a reel's from before levels, SHOW_LEVEL), KEY_BONUS more
    on a hole the team's story turned on (`key`), one more for the shot it turned on."""
    on_key = _num(m.get("hole")) in (key or ())
    return (m.get("level") or SHOW_LEVEL) + (KEY_BONUS if on_key else 0) + (1 if m.get("turn") else 0)


def _ranked(moments: list[dict], key: set[int] | None = None) -> list[dict]:
    """A team's moments, the best first (_score): a great shot ahead of a par save on a hole the story
    turned on, but that ahead of one as good elsewhere. A rough one only on such a hole (it may be how
    a lead went), else after the good."""
    key = key or set()
    return sorted(moments, key=lambda m: (bool(m.get("bad")) and _num(m.get("hole")) not in key,
                                          -_score(m, key), m["at"]))


def choose(facts: dict, footage: dict[str, dict], budget: float = RECAP_SECONDS,
           clip_seconds: float = CLIP_SECONDS) -> list[dict]:
    """The recap's clips in the order they play. With the week's story (race()), its storylines
    (_story_clips). Without (or when no storyline has a shot to show: then on the race's holes, played in
    hole order), every team with footage and a moment worth showing
    (SHOW_LEVEL, KEY_BONUS more on a hole the race turned on for it, a bad one there too; any, for the
    week's top three and the season's top two) gets its best (a bad one only when it has nothing good)
    while they fit; then, a round at a time, another worth showing, the
    leaders and big movers first, up to PER_TEAM for them and two for the rest, the teams from last
    place to the winner, each team's in the order they were hit. Either way, the winners' round finishes
    end it (_finish: a winner alone's, or each co-winner's), their room kept first (`finish`: True).
    Each: {team, key, **moment}.
    `clip_seconds`: what a clip's taken to take (less when they're trimmed to their lines)."""
    story = race(facts)
    holes = story["holes"] if story else _winners_holes(facts)
    if holes:   # (a finish off the week's last hole didn't end it: a reel that played on past it)
        footage = {t: f if _num((f.get("finish") or {}).get("hole")) == holes[-1] else
                   {k: v for k, v in f.items() if k != "finish"} for t, f in footage.items()}
    told = _story_clips(facts, footage, story, budget, clip_seconds) if story else []
    if any(not c.get("finish") for c in told):
        return told
    if holes:   # (no storyline had a shot: the week's holes' best moments, in hole order as a race's prompt tells them)
        footage = {t: {**f, "moments": [m for m in f.get("moments") or [] if _num(m.get("hole")) in holes]}
                   for t, f in footage.items()}
    order = [r["team"] for r in facts["rows"] if footage.get(r["team"], {}).get("moments")]
    if not order and not any(f.get("finish") for f in footage.values()):
        return []
    place_of = {r["team"]: r["place"] for r in facts["rows"]}
    moved = {s["team"]: (s["was"] - s["place"]) if s.get("was") else 0 for s in facts.get("standings") or []}
    lead = {s["team"] for s in facts.get("standings") or [] if s["place"] <= 2}
    key = story["key"] if story else {}   # (a race's: a team's moment on a hole it turned on counts for more)
    told = {t for t, hs in key.items() if hs}
    cap = {t: PER_TEAM if (t in lead or place_of[t] == 1 or moved.get(t, 0) >= 2 or t in told) else 2
           for t in order}
    ranked = {t: _ranked(footage[t]["moments"], key.get(t)) for t in order}

    def worth(t: str, m: dict) -> bool:
        return _score(m, key.get(t)) >= SHOW_LEVEL and (not m.get("bad") or _num(m.get("hole")) in (key.get(t) or ()))
    # (none worth it, and no finish to end on: the one with the best shot still, for a week told over something)
    lasts, room = _finish(facts, footage, budget - INTRO_SECONDS - OUTRO_SECONDS, clip_seconds)
    kept = [t for t in order if place_of[t] <= 3 or t in lead or worth(t, ranked[t][0])]
    if not kept and not lasts:
        kept = sorted(order, key=lambda t: (not worth(t, ranked[t][0]) and bool(ranked[t][0].get("bad")),
                                            -_score(ranked[t][0], key.get(t))))[:1]
    order = kept
    for last in lasts:   # (the same shot in its reel isn't shown twice)
        w = last["team"]
        if w in ranked:
            ranked[w] = [m for m in ranked[w] if m.get("id") is None or m.get("id") != last.get("id")]
            if not ranked[w] and w in order:
                order.remove(w)
    picked: dict[str, list[dict]] = {t: [] for t in order}
    for t in order:
        if room >= clip_seconds:
            picked[t].append(ranked[t][0])
            room -= clip_seconds
    priority = sorted(order, key=lambda t: (-len(key.get(t) or ()), place_of[t] - 2 * max(0, moved.get(t, 0))))
    while room >= clip_seconds:
        added = False
        for t in priority:
            more = [m for m in ranked[t] if m not in picked[t] and worth(t, m)]
            if more and len(picked[t]) < cap[t] and room >= clip_seconds:
                picked[t].append(more[0])
                room -= clip_seconds
                added = True
        if not added:
            break
    out = [{"team": t, "key": footage[t]["key"], **m}
           for t in reversed(order) for m in sorted(picked[t], key=lambda m: m["at"])]
    if story:
        out.sort(key=lambda c: (story["holes"].index(_num(c.get("hole"))), c["at"]))
        return _catch_up(out + lasts, story, lambda c: True)
    return out + lasts


WHOLE_ROUNDS = (set(range(1, 10)), set(range(10, 19)), set(range(1, 19)))


def _winners_holes(facts: dict) -> list[int] | None:
    """The week's holes by the winners' own cards (facts["holes"]: those that are the front nine, the back
    nine or all eighteen, adding up to their nets, all on the same holes), for a week race() can't tell
    (a card missing). None without one, or when they disagree."""
    nets = {r["team"]: r["net"] for r in facts["rows"] if r["place"] == 1}
    sets = set()
    for t, net in nets.items():
        card = {h: v for h, v in ((_num(h), _num(v)) for h, v in ((facts.get("holes") or {}).get(t) or {}).items())
                if h is not None and v is not None}
        if set(card) in WHOLE_ROUNDS and sum(card.values()) == net:
            sets.add(frozenset(card))
    return sorted(next(iter(sets))) if len(sets) == 1 else None


def _finish(facts: dict, footage: dict[str, dict], room: float, clip_seconds: float) -> tuple[list[dict], float]:
    """The winners' round finishes, to end the recap on (`finish`: True), and the room left after them:
    a winner alone's, or each of up to FINISH_TIES tied for the win (every one's, or none: a tie isn't
    ended on one side of it, nor on different holes)."""
    winners = [r["team"] for r in facts["rows"] if r["place"] == 1]
    fs = [(footage.get(w) or {}).get("finish") for w in winners]
    if not winners or len(winners) > FINISH_TIES or not all(fs) or room < clip_seconds * len(winners) \
            or len({_num(f.get("hole")) for f in fs}) > 1:   # (one played on past the week: which isn't known)
        return [], room
    return ([{"team": w, "key": footage[w]["key"], **f, "finish": True} for w, f in zip(winners, fs)],
            room - clip_seconds * len(winners))


def _story_clips(facts: dict, footage: dict[str, dict], story: dict, budget: float, clip_seconds: float) -> list[dict]:
    """A broadcast of the week, storyline by storyline (storylines()): the lead, the race for the next
    place, the pack, each its beats' shots in hole order, then the winners' finishes. A beat's clip: the
    shot that gained the most on a hole a team gained on the field (or the best of its reel there), the
    one that cost the most where it lost; a storyline's team's great shot off its beats (GREAT_LEVEL: a
    hole-out) a beat too. Each storyline gets its SHARES of the clips (one at least, while it has
    any to show, and one for each team that finished in its place), the chase what the others can't
    fill, a team that finished in its place its best first; a team at most PER_TEAM, one in the pack one.
    Each clip: `story` (the storyline's index) and `beat` (its text). A lead clip after lead changes no
    clip showed carries them (`since`: their texts), for the booth to catch up on before its shot."""
    holes = story["holes"]
    lines = storylines(facts, story)
    moments = {t: [m for m in f["moments"] if _num(m.get("hole")) in holes] for t, f in footage.items()}
    lasts, room = _finish(facts, footage, budget - INTRO_SECONDS - OUTRO_SECONDS, clip_seconds)
    slots = int(room // clip_seconds)
    used = {(f["team"], f.get("id")) for f in lasts if f.get("id") is not None}   # (team, moment id): shown

    def candidates(sl: dict) -> list[tuple[float, dict, dict]]:
        out = []
        seen = {(b["team"], b["hole"]) for b in sl["beats"]}   # (a beat's hole, shown or not, isn't a great shot's)
        for b in sl["beats"]:
            want_bad = b["dir"] == "cost"
            on = [m for m in moments.get(b["team"], []) if _num(m.get("hole")) == b["hole"] and bool(m.get("bad")) == want_bad]
            # (the beat's own shot, strokes gained's pick; a gain, the reel's better one on the hole by the
            # beat shot's player, if it has one, none by another: best ball, their ball didn't count)
            counted = None if want_bad else ((footage.get(b["team"]) or {}).get("beat_by") or {}).get(b["hole"])
            if counted == []:   # (best ball, whose ball counted unknown: no shot's told as its gain)
                continue
            # (best ball, only the balls that counted; else strokes gained's pick's player's first)
            by = {m.get("player") for m in on if m.get("beat") == b["dir"]}
            on = [m for m in on if (b["team"], m.get("id")) not in used and (not counted or m.get("player") in counted)]
            if not on:
                continue
            m = max(on, key=lambda m: (bool(counted) or not by or m.get("player") in by,
                                       (m.get("level") or 0) + (0.5 if m.get("beat") == b["dir"] else 0)) if not want_bad
                    else (m.get("beat") == b["dir"], m.get("level") or 0))
            out.append((b["weight"], b, m))
        for t in sl["teams"]:
            for m in moments.get(t, []):
                h = _num(m.get("hole"))
                if not m.get("bad") and (m.get("level") or 0) >= GREAT_LEVEL and (t, h) not in seen and (t, m.get("id")) not in used:
                    out.append(((m.get("level") or 0) - SHOW_LEVEL, {"team": t, "hole": h, "dir": "gain",
                                                                     "text": f"{m.get('what')}"}, m))
                    seen.add((t, h))
        return sorted(out, key=lambda x: (-x[0], holes.index(x[1]["hole"]) if x[1]["hole"] in holes else 0))

    cands = [candidates(sl) for sl in lines]
    for n, sl in enumerate(lines):   # (the teams that finished in a storyline's place: each its best first)
        firsts = [next(x for x in cands[n] if x[1]["team"] == t and (t, x[2].get("id")) not in used) for t in sl.get("finished") or []
                  if any(x[1]["team"] == t and (t, x[2].get("id")) not in used for x in cands[n])]
        firsts.sort(key=lambda x: -x[0])
        cands[n] = firsts + [x for x in cands[n] if not any(x is f for f in firsts)]
    share = {n: SHARES[sl["kind"]] for n, sl in enumerate(lines) if cands[n]}
    total = sum(share.values()) or 1.0
    # (at least a clip each for the teams that finished in its place: co-winners, say)
    least = {n: max(1, len({x[1]["team"] for x in cands[n]} & set(lines[n].get("finished") or []))) for n in share}
    quota = {n: min(len(cands[n]), max(least[n], round(slots * s / total))) for n, s in share.items()}
    while sum(quota.values()) > slots and any(quota[n] > least[n] for n in quota):
        n = max((n for n in quota if quota[n] > least[n]), key=lambda n: (quota[n], -n))
        quota[n] -= 1
    for n in sorted(quota, key=lambda n: (lines[n]["kind"] != "chase", n)):   # (room left: the chase's first)
        quota[n] = min(len(cands[n]), quota[n] + max(0, slots - sum(quota.values())))
    per_team: dict[str, int] = {}
    took: dict[int, list[dict]] = {n: [] for n in range(len(lines))}

    def pick(n: int, upto: int) -> None:
        for _, b, m in cands[n]:
            if len(took[n]) >= upto or sum(map(len, took.values())) >= slots:   # (minimums too: the budget's)
                break
            cap = 1 if lines[n]["kind"] == "pack" else PER_TEAM
            if (b["team"], m.get("id")) in used or per_team.get(b["team"], 0) >= cap \
                    or any(c["team"] == b["team"] and _num(c.get("hole")) == b["hole"] for c in took[n]):
                continue
            used.add((b["team"], m.get("id")))
            per_team[b["team"]] = per_team.get(b["team"], 0) + 1
            took[n].append({"team": b["team"], "key": footage[b["team"]]["key"], **m, "story": n, "beat": b["text"]})
    for n in range(len(lines)):
        pick(n, quota.get(n, 0))
    for n in sorted(range(len(lines)), key=lambda n: (lines[n]["kind"] != "chase", n)):   # (a quota a cap left short: the rest's)
        pick(n, slots)
    out = [c for n in range(len(lines)) for c in sorted(took[n], key=lambda c: (holes.index(_num(c.get("hole"))), c["at"]))]
    out += [{**f, "story": 0} for f in lasts]
    return _catch_up(out, story, lambda c: c["story"] == 0)


def _catch_up(clips: list[dict], story: dict, follows: Callable[[dict], bool]) -> list[dict]:
    """`clips` with the lead changes no clip showed on each clip that `follows` the race (`since`: their
    texts, for the booth to catch up on before its shot): since the last such clip's hole, on a hole no
    clip played before it was on."""
    holes, shown, played = story["holes"], -1, set()   # (shown: the index of the last hole such a clip was on)
    for c in clips:
        h = _num(c.get("hole"))
        if follows(c) and h in holes:
            n = holes.index(h)
            if since := [e["text"] for e in story["events"]
                         if "gained" in e and shown < holes.index(e["hole"]) < n and e["hole"] not in played]:
                c["since"] = since
            shown = max(shown, n)
        played.add(h)
    return clips



# ---- the lines -----------------------------------------------------------------------------

def schema(speakers: list[str]) -> dict[str, Any]:
    line = {"type": "object", "properties": {"speaker": {"type": "string", "enum": speakers}, "text": {"type": "string"}},
            "required": ["speaker", "text"], "additionalProperties": False}
    lines = {"type": "array", "items": line}
    return {"type": "object", "properties": {
        "intro": lines,
        "clips": {"type": "array", "items": {"type": "object", "properties": {"clip": {"type": "integer"}, "lines": lines},
                                             "required": ["clip", "lines"], "additionalProperties": False}},
        "outro": lines}, "required": ["intro", "clips", "outro"], "additionalProperties": False}


def prompt(facts: dict, clips: list[dict], names: dict[str, str]) -> tuple[str, str]:
    """The request for the recap's lines, and its facts (what the lines are checked against).
    `names`: speaker key -> commentator's name."""
    out = [f"League week {facts['week']}" + (f" at {facts['course']}" if facts.get("course") else "") + " is final."]
    out.append("The week's results, best first (team net to par" + (", points earned" if any(
        r["points"] is not None for r in facts["rows"]) else "") + "):")
    for r in facts["rows"]:
        pts = f", {r['points']:g} points" if r["points"] is not None else ""
        out.append(f"- {'T' if r['tied'] else ''}{r['place']}. {r['name']} ({' & '.join(r['players'])}): "
                   f"{_net(r['net'])}{pts}")
    if facts.get("missed"):
        out.append("No score posted: " + ", ".join(facts["missed"]) + ".")
    if facts.get("standings"):
        out.append("The season standings after it:")
        for s in facts["standings"]:
            move = ""
            if s.get("was"):
                d = s["was"] - s["place"]
                move = f" (up {d} from {s['was']})" if d > 0 else f" (down {-d} from {s['was']})" if d < 0 else " (same place)"
            out.append(f"- {s['place']}. {s['name']}: {s['points']:g} points{move}")
    by_team = {r["team"]: r["name"] for r in facts["rows"]}
    tied = sum(1 for c in clips if c.get("finish"))
    story = race(facts)
    if story:
        out.append("How the week played out hole by hole: each team's running net to par after every hole, "
                   "the leader first. The teams played at different times, so this is the leaderboard as if "
                   "they'd gone out together" + (" (left off: " + ", ".join(
                       by_team[r["team"]] for r in facts["rows"] if r["team"] not in story["teams"]) + ", "
                       "no hole by hole card)" if len(story["teams"]) < len(facts["rows"]) else "") + ":")
        for h, run in zip(story["holes"], story["after"]):
            out.append(f"- after hole {h}: " + ", ".join(f"{by_team[t]} {_net(v)}" for t, v in
                                                          sorted(run.items(), key=lambda tv: tv[1])))
        out.append("The turns in it:")
        out += [f"- {e['text']}" for e in story["events"]]
    told = storylines(facts, story) if story and any("story" in c for c in clips) else []
    if told:
        out.append("The week's storylines, in the order the recap tells them, each with the holes that "
                   "swung it (a team's net on the hole against the field's average, and where that took it):")
        for n, sl in enumerate(told):
            out.append(f"- storyline {n} ({sl['kind']}): {sl['title']}")
            out += [f"  - {b['text']}" for b in sl["beats"][:BEATS_CUT]]
    out.append("The clips, in the order they play:")
    for i, c in enumerate(clips):
        line = (f"- clip {i}: {by_team.get(c['team'], c['team'])}, {c.get('player') or 'a player'}"
                + (f" on hole {c['hole']}" if c.get("hole") else "") + f": {c.get('what') or 'a shot'}"
                + (" (holed)" if re.search(r"\bholes (?:a|an|out)\b", c.get("what") or "") else "")
                + (" (a rough moment)" if c.get("bad") else ""))
        if told and isinstance(c.get("story"), int) and c["story"] < len(told):
            line += f" [storyline {c['story']}, {told[c['story']]['kind']}" + (
                f"; the beat: {c['beat']}" if c.get("beat") and c["beat"] != c.get("what") else "") + "]"
        h = _num(c.get("hole"))
        if story and c["team"] in story["teams"] and h in story["holes"]:
            n = story["holes"].index(h)
            v = story["after"][n][c["team"]] - (story["after"][n - 1][c["team"]] if n else 0)
            line += (f". Going to the hole: {standing(story, c['team'], n - 1)}. "
                     + ("The hole, finished with this shot: " if c.get("finish") else
                        "How the hole ends (still to come as this shot's hit): ")
                     + f"{_hole_net(v)} as a team, net, leaving them {standing(story, c['team'], n)}")
        if c.get("since"):
            line += ". Before it, off camera (no clip showed these): " + "; ".join(c["since"])
        if c.get("finish"):
            line += (". THE WINNING FINISH: the shot that ended the winners' week" if tied == 1 else
                     f". A WINNING FINISH: the shot that ended {by_team.get(c['team'], c['team'])}'s week, "
                     "tied for the win")
        out.append(line)
    facts_text = "\n".join(out)
    who = " and ".join(names.values()) or "the booth"
    ask = (
        f"\n\nWrite the week's recap package, voiced by {who}, as they would on a highlights show the day "
        "after. It plays as a short video: an intro over the results, then the clips, then an outro over "
        "the standings.\n"
        + (f"- intro: two or three lines, at most {CARD_WORDS} words each, the cold open of a highlights "
           "show: the week, the course, and the hook, who won it and how in a phrase that sticks (a wire to "
           "wire runaway, a comeback, a lead that changed hands late); then tee up the other storylines the "
           "clips follow (the fight for the next place, the pack). Only promise what a clip shows.\n"
           f"- clips: for every clip listed, by its number, two lines, at most {CLIP_WORDS} words "
           "between them. The clips play storyline by storyline, as each is labelled, each storyline's in "
           "hole order. The first line plays as the clip opens, before the ball's struck: on a storyline's "
           "first clip, turn to it the way a broadcast does (\"Behind them, three teams were scrapping for "
           "second...\") and say who's in it; on every clip, set the shot up (who, where the team stands, "
           "what's at stake). The second calls it the way the clip says it went and what it did to that "
           "storyline: who it lifted into the fight, who it cost, how the fight ended. A rough moment (a "
           "short putt missed, a chunk out of the rough, a penalty) is part of a team's story: say what it "
           "cost them, kindly, these are friends. Every line carries the story: no praise of a shot without "
           "what it meant. Where a clip has turns off camera before it, catch the viewer up on them first "
           f"(\"Meanwhile on seven...\"); such a clip can take {CATCH_UP_WORDS} more words.\n"
           if told else
           f"- intro: two or three lines, at most {CARD_WORDS} words each: the week, the course, who won "
           "it, and the story of how (a wire to wire win, a comeback, a lead that changed hands late), told "
           "as the hook that the clips will play out. Only promise what a clip shows.\n"
           f"- clips: for every clip listed, by its number, two lines, at most {CLIP_WORDS} words "
           "between them. The clips run in hole order, the way a tournament broadcast follows the "
           "leaderboard through the round. The first line plays as the clip opens, before the ball's "
           "struck: set it up (who, where the team stands, what the shot's for). The second calls it the "
           "way the clip says it went and what it did to the board. Carry the story "
           "from clip to clip: who led early, where the lead changed, who pulled away or fell back, and "
           "how it was decided, back to the intro's hook. Don't call a clip in isolation. Where a clip has turns off camera before it, "
           "catch the viewer up on them first (\"Meanwhile on seven...\"): every lead change and tie gets "
           f"told; such a clip can take {CATCH_UP_WORDS} more words.\n"
           if story else
           f"- intro: two or three lines, at most {CARD_WORDS} words each: the week, the course, who won it "
           "and by what, and how the field finished.\n"
           f"- clips: for every clip listed, by its number, two lines, at most {CLIP_WORDS} words "
           "between them. The first plays as the clip opens, before the ball's struck: set it up (who, and "
           "what the team's week was). The second calls it the way the clip says it went. Go through the "
           "teams as the clips run, last place to the winner, building to the win.\n")
        + f"- outro: two or three lines, at most {CARD_WORDS} words each, on the season standings now: who "
        "leads, who moved, what's ahead.\n"
        + ("- The last clip is the winners' finish: call the win there, over that shot, and nowhere "
           "before it. " if tied == 1 else
           f"- The last {tied} clips are the co-winners' finishes, one each: call the tie for the win over "
           "them, each team's share of it over its own, and nowhere before them. " if tied else "- ")
        + "On a clip whose shot didn't finish its hole, the hole's result is still to come: don't call it as done.\n"
        + "- Never tease or promise a shot or moment no clip shows. A team with no clip gets a word only "
        "where the story needs it: the intro, the outro, or catching up on what happened off camera.\n"
        + "Trade lines between the commentators, as they do live. Use only the facts here: no other scores, "
        "points or shots. Say nets the way golf does (\"four under\", \"even par\").")
    return facts_text + ask, facts_text


def script(raw: str, clips: list[dict], speakers: list[str]) -> tuple[dict, list[str]]:
    """The model's lines, {intro, clips: {n: lines}, outro} as [(speaker, text)], and what's wrong with
    them: no intro or outro, an intro of one line, a clip with no lines or just one, or one with too many words."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}

    def lines(items) -> list[tuple[str, str]]:
        return [(str(i["speaker"]), " ".join(str(i.get("text") or "").split())) for i in items or []
                if isinstance(i, dict) and i.get("speaker") in speakers and str(i.get("text") or "").strip()]

    out = {"intro": lines(data.get("intro")), "outro": lines(data.get("outro")), "clips": {}}
    for c in data.get("clips") or []:
        if isinstance(c, dict) and isinstance(c.get("clip"), int) and 0 <= c["clip"] < len(clips):
            out["clips"][c["clip"]] = lines(c.get("lines"))[:2]
    problems = []
    if not out["intro"]:
        problems.append("write the intro")
    elif len(out["intro"]) < 2:
        problems.append("give the intro two or three lines: the hook, then the storylines")
    if not out["outro"]:
        problems.append("write the outro")
    if missing := [str(i) for i in range(len(clips)) if not out["clips"].get(i)]:
        problems.append("write lines for clip " + ", ".join(missing))
    if one := [str(i) for i, ls in sorted(out["clips"].items()) if len(ls) == 1]:
        problems.append("give each clip two lines, the shot set up then called (clip " + ", ".join(one) + ")")
    def room(i: int) -> int:
        return CLIP_WORDS + (CATCH_UP_WORDS if clips[i].get("since") else 0)
    if long := [str(i) for i, ls in out["clips"].items() if sum(len(t.split()) for _, t in ls) > room(i) + 4]:
        problems.append(f"keep each clip's lines to {CLIP_WORDS} words between them, {CLIP_WORDS + CATCH_UP_WORDS} "
                        f"catching up off camera (clip {', '.join(long)})")
    if long := [t[:30] for _, t in out["intro"] + out["outro"] if len(t.split()) > CARD_WORDS + 5]:
        problems.append(f"keep each intro and outro line to {CARD_WORDS} words")
    return out, problems
