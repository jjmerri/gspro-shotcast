"""The league's week results and season standings, live from Squabbit's leaderboards.

The rules (places, points, standings: Board) are roundlocker_scoring.board's, shared with
RoundLocker Cloud (scoring/); this is the Squabbit side: reading its leaderboards into a Board.

Squabbit scores the league: each week's leaderboard has every team's net to par once they've posted.
A week's places come from those nets (ties share a place), and the season's points from the league's
points table (`points_table` in the history file): a tie splits the points of the places it covers, so
two teams tied for 1st each get the average of the 1st and 2nd place points. Checked against the 2025
season's spreadsheet: the same points on 106 of 108 team-weeks (the other two were a tie the
spreadsheet recorded that Squabbit's nets don't show).

A week counts toward the standings once it's final: every team has posted, or its deadline has passed.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from roundlocker_scoring.board import ALL, Entry, flight_label, place, place_points
from roundlocker_scoring.board import Board as _Board

from .league import League

__all__ = ["ALL", "Board", "Entry", "flight_label", "place", "place_points", "squabbit_holes", "week_of"]

log = logging.getLogger(__name__)


def week_of(tournament: dict[str, Any]) -> int | None:
    m = re.search(r"week\s*(\d+)", tournament.get("name") or "", re.I)
    return int(m.group(1)) if m else None


def _thru(entry: dict[str, Any]) -> int:
    """The holes a leaderboard entry has scored, over its tournament rounds."""
    return sum(int(r.get("thru") or 0) for r in entry.get("tournamentRoundResults") or [])


def _posted_holes(r: dict[str, Any], card: dict[str, Any]) -> frozenset[int] | None:
    """A Squabbit round's holes, when it has a score on every one of them (from its starting hole,
    else the week card's, on round), else None."""
    n, start = r.get("numHoles"), r.get("startingHole") or card.get("start_hole")
    if not isinstance(n, int) or not isinstance(start, int) or not 0 < n <= 18:
        return None
    want = frozenset((start - 1 + i) % 18 + 1 for i in range(n))
    try:
        scored = frozenset(int(h) for h, v in (r.get("holeScoresV2") or {}).items() if v is not None)
    except (TypeError, ValueError):
        return None
    return want if scored == want else None


def _scored_enough(members: list[dict[str, Any]]) -> bool:
    """Each round has as many scores as holes: worth a look at the week card (_posted_all)."""
    return all(isinstance(n := m.get("numHoles"), int)
               and sum(v is not None for v in (m.get("holeScoresV2") or {}).values()) >= n for m in members)


def _posted_all(members: list[dict[str, Any]], card: dict[str, Any]) -> bool:
    """Every one of a team's Squabbit rounds has a score on each of its holes, and they're the same holes."""
    got = [_posted_holes(m, card) for m in members]
    return bool(got) and None not in got and len(set(got)) == 1


def _posted_net(tournament: dict[str, Any], card: dict[str, Any] | None,
                members: list[dict[str, Any]]) -> int | None:
    """A team's net to par from its posted Squabbit rounds (handicap.team_net), or None when they
    can't be scored."""
    from .handicap import _format, team_net, tournament_handicaps

    if not card or not _posted_all(members, card):
        return None
    # Just the holes checked (_posted_holes): a blank slot elsewhere on the card isn't a score.
    members = [{**m, "holeScoresV2": {h: v for h, v in m["holeScoresV2"].items() if v is not None}} for m in members]
    try:
        return team_net(card, tournament_handicaps(tournament, members), _format(tournament).get("formatType"))
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def squabbit_holes(tournament: dict[str, Any], rounds: list[dict[str, Any]], card: dict[str, Any],
                   league: League) -> dict[str, dict[int, int]]:
    """Each team's net to par hole by hole in a league week, from its players' Squabbit rounds the way
    the leaderboard scores them (handicap.team_holes): league team -> {hole number: net}. `rounds`:
    the league's player rounds (any week's); `card`: the week's (handicap.week_card). A team whose
    rounds can't be scored (one short of a score on a hole it played: its `numHoles`, else the card's; or
    its players' on different holes, or one's round missing) is left out."""
    from .handicap import _format, team_holes, tournament_handicaps

    fmt = _format(tournament)
    tid = tournament.get("id") or tournament.get("_id")
    by_user: dict[str, list[dict[str, Any]]] = {}
    for r in rounds:
        if r.get("tournamentId") == tid and r.get("userId"):
            by_user.setdefault(r["userId"], []).append(r)
    out: dict[str, dict[int, int]] = {}
    for team in (fmt.get("teams") or {}).values():
        # (one round for each of its players, as from_squabbit's: a player's missing, no telling)
        users = team.get("userIds") or []
        members = [by_user[u][0] for u in users if len(by_user.get(u, ())) == 1]
        if not members or len(members) != len(users):
            continue
        counts = [m["numHoles"] if isinstance(m.get("numHoles"), int) else card.get("holes") for m in members]
        # (18 holes: every one, wherever it started)
        played = [_posted_holes({**m, "numHoles": n, **({"startingHole": 1} if n == 18 else {})}, card)
                  for m, n in zip(members, counts) if isinstance(n, int)]
        scored = {frozenset(h for h, v in (m.get("holeScoresV2") or {}).items() if v is not None) for m in members}
        if None in played or len(scored) > 1:
            continue   # (a round short of a score on a hole it played, or partners on other holes: not scored)
        # A blank slot on a hole a round didn't play (the other nine) isn't a score (_posted_net's); where
        # its holes aren't known, it's left to fail team_holes, as ever.
        members = [{**m, "holeScoresV2": {h: v for h, v in (m.get("holeScoresV2") or {}).items() if v is not None}}
                   if isinstance(n, int) else m for m, n in zip(members, counts)]
        try:
            holes = team_holes(card, tournament_handicaps(tournament, members), fmt.get("formatType"))
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        if holes:
            out[Board._team(league, team, team.get("name"))] = holes
    return out


class Board(_Board):
    """roundlocker_scoring's Board over the app's League, read from Squabbit's leaderboards."""

    @classmethod
    def from_squabbit(cls, items: list[tuple[dict, dict | None]], league: League,
                      points_table: list[float] | None, rounds: list[dict[str, Any]] | None = None,
                      card: Callable[[dict], dict | None] | None = None) -> "Board":
        """`items`: each league tournament with its leaderboard document (or None).

        Squabbit only rescores its stored leaderboard when someone opens it, so a team that's posted
        every hole can still show there as part way through ("+1 thru 1"). Given the league's player
        rounds (`rounds`) and a tournament's week card (`card`: handicap.week_card), such a team's net
        is scored from its posted rounds instead, the way the leaderboard would (handicap.team_net)."""
        from .handicap import _format

        weeks: dict[int, list[Entry]] = {}
        for t, lb in items:
            week = week_of(t)
            boards = list(((lb or {}).get("leaderboards") or {}).values())
            if week is None or not boards:
                continue
            teams = _format(t).get("teams") or {}
            tid = t.get("id") or t.get("_id")
            by_user: dict[str, list[dict[str, Any]]] = {}
            for r in rounds or []:
                if r.get("tournamentId") == tid and r.get("userId"):
                    by_user.setdefault(r["userId"], []).append(r)
            week_card: list[dict | None] = []   # fetched once, and only for a team that needs it
            entries = []
            for e in boards[0].get("teamEntries") or []:
                total = e.get("total")
                squabbit_team = teams.get(e.get("entityId")) or {}
                team = cls._team(league, squabbit_team, e.get("entityName"))
                net = None if total is None or e.get("dnf") else int(total)
                # One round for each of the team's players, or (a player missing, or with two rounds
                # here) no telling what the leaderboard would make of it.
                users = squabbit_team.get("userIds") or []
                members = [by_user[u][0] for u in users if len(by_user.get(u, ())) == 1]
                if (not e.get("dnf") and card and users and len(members) == len(users) and _scored_enough(members)
                        and _thru(e) < members[0]["numHoles"]):
                    if not week_card:
                        week_card.append(card(t))
                    if (posted := _posted_net(t, week_card[0], members)) is not None:
                        log.info("Squabbit week %s: %s's leaderboard is behind (thru %s, %s); "
                                 "using net %+d from their posted rounds", week, team, _thru(e), total, posted)
                        net = posted
                entries.append(Entry(team=team, net=net))
            weeks[week] = entries
        return cls(weeks, league, points_table)

    @staticmethod
    def _team(league: League, squabbit_team: dict, name: str | None) -> str:
        """The league team behind a Squabbit team: by its players' Squabbit ids, else by its name."""
        teams = {league.player_team.get(p) for u in squabbit_team.get("userIds") or []
                 if (p := league.squabbit_ids.get(u))}
        if len(teams) == 1 and None not in teams:
            return teams.pop()
        return league.match_team(name) or name or "?"
