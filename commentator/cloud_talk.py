"""A paired booth's league talk: the week board and standings, closest to the pin, the league's longest
drive and how the league has scored a hole, from the league's pack (roundlocker-cloud's
docs/dev/league-cloud.md, A3), with this bay's own rounds the pack doesn't have yet.

The pack's talk section is there only when the account has the Booth as well as league play
(`CloudLeague.talk`). Without it, or with no pack, there is no `Talk` and these facts are silent:
never Squabbit, never a league file or the season file's own league reads, which in cloud mode would
be another league's, or nobody's. A part the server trimmed for size (`trimmed`: `holes`, then `ctp`,
left empty) is unknown, not empty: silent too.

**This bay's rounds** (cloud_league.unlisted): a round the booth decided for the league (and, for
closest to the pin, the week) counts as the pack says once the pack lists it, the pack's figure only;
one it doesn't list yet is added from the season file while the worker may not have run for it
(unsent, sent today, refused within cloud_league.REFUSED_DAYS), for the longest drive and the holes
only if it's of the season (the pack's `season_start`, else the last SEASON_DAYS). The longest drive
adds a round the pack counts whose stats it hasn't yet (`CloudLeague.drive_waits`) the same way.

**The board** is the pack's, the official record only: each week's nets and the flight the server
says each team played it in, places and points within that flight (Board.week_places, Board.season)
as the league's page shows them, the setup's points table, and a week final when the server has
closed it or its due date has passed by the league's day (its time zone's date, else UTC's, as the
results page: results.today_for). This bay's own finished rounds the pack doesn't have yet
(`sim_nets`: unsent or sent today, never refused) only say where tonight's net would place for the
week; they're never posted, final or in the standings.

**Names** are the pack's (a linked roster person by name, else, at home, the booth's name for a slot;
at a venue an unnamed slot's closest to the pin goes to its team) and, for this bay's own rounds, the
round's players (every player in a league round is named, at a venue too)."""
from __future__ import annotations

import datetime
import time
from typing import Any, Callable

from .board import Board, Entry
from .cloud_league import CloudLeague, unlisted


def _int(x: Any) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) else None


def _num(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _at(rows: Any, i: int) -> list:
    return rows[i] if isinstance(rows, list) and i < len(rows) and isinstance(rows[i], list) else []


# The pack's parts the server empties when it's over its size cap (roundlocker-cloud's league_pack.TRIM).
TRIMMED = ("holes", "ctp")
# The season's records and hole scoring without a schedule's first day (league_pack.SEASON_DAYS).
SEASON_DAYS = 365


class PackBoard(Board):
    """The league's board from its pack, the official record only (never this bay's own count): a week
    is final once the server has closed it, as well as by Board's rules (every team posted, or its due
    date passed by `today`, the league's day)."""

    def __init__(self, weeks: dict[int, list[Entry]], league: Any, points_table: list[float] | None,
                 flights: dict[str, str] | None = None, closed: set[int] | frozenset[int] = frozenset(),
                 today: str = "") -> None:
        super().__init__(weeks, league, points_table, flights)
        self.closed, self.today = frozenset(closed), today

    def final(self, week: int, today: str) -> bool:
        if week in self.closed and any(e.net is not None for e in self.weeks.get(week, [])):
            return True
        return super().final(week, today)


class Talk:
    """One league's talk facts as they stand now (made for each read: cheap, and never stale)."""

    def __init__(self, league: CloudLeague, store: Any, now: float | None = None) -> None:
        self.league, self.store = league, store
        self.pack: dict[str, Any] = league.pack or {}
        self.now = time.time() if now is None else now
        # The league's day as its results page has it (results.today_for): its time zone's date, else UTC's.
        self.today = league.day(self.now) if league.timezone else \
            datetime.datetime.fromtimestamp(self.now, datetime.timezone.utc).date().isoformat()
        start = self.pack.get("season_start")
        self.since = start if isinstance(start, str) and start else \
            time.strftime("%Y-%m-%d", time.localtime(self.now - SEASON_DAYS * 86400))
        self._unlisted: dict[tuple, list[tuple[str, str | None, dict]]] = {}

    def known(self, part: str) -> bool:
        """The pack has this part of its talk section, and the server didn't trim it away (an empty
        `holes` or `ctp` in a trimmed pack is unknown; `longest_drive` null is none yet)."""
        return part in self.pack and not (part in TRIMMED and self.pack.get("trimmed") and not self.pack.get(part))

    def _rounds(self, week_id: str | None = None, but: str | None = None, drive: bool = False,
                refused: bool = True, season: bool = False) -> list[tuple[str, str | None, dict]]:
        key = (week_id, but, drive, refused, season)
        if key not in self._unlisted:
            self._unlisted[key] = unlisted(self.store.db, self.league, week_id, but, self.now, drive, refused,
                                           self.since if season else None)
        return self._unlisted[key]

    def _local(self, week_id: str | None = None, but: str | None = None, drive: bool = False,
               season: bool = False) -> list[str]:
        """This bay's rounds the pack doesn't have yet (cloud_league.unlisted): their record UUIDs."""
        return [u for u, _, _ in self._rounds(week_id, but, drive, season=season)]

    # ---- the board --------------------------------------------------------------------------------

    def board(self) -> PackBoard | None:
        """The pack's week board: the official nets, each team in the flight the server says it plays
        the week in (null: no flight that week; the pack's cell missing, the team's flight now). None
        without its nets."""
        lg, weeks = self.league, self.pack.get("weeks") or {}
        ids, numbers = weeks.get("id") or [], weeks.get("week") or []
        if not isinstance(ids, list) or "net" not in weeks:
            return None
        names = {tid: name for name, tid in lg.team_ids.items()}
        teams = [names.get(t) for t in self.pack.get("teams") or []]
        out: dict[int, list[Entry]] = {}
        closed: set[int] = set()
        for i, week_id in enumerate(ids):
            number = _int(numbers[i]) if i < len(numbers) else None
            if number is None:
                continue
            nets, flights = _at(weeks.get("net"), i), _at(weeks.get("flight"), i)
            entries = []
            for j, team in enumerate(teams):
                if team is None:
                    continue
                net = _int(nets[j]) if j < len(nets) else None
                # The flight the server says it plays the week in, null for none (posted or not); a pack
                # without the cell (or with something else in it) has the team in its flight now.
                if j < len(flights) and (flights[j] is None or isinstance(flights[j], str)):
                    flight = flights[j]
                else:
                    flight = (lg.flight(team) or (None,))[0]
                entries.append(Entry(team, net, False, flight))
            out[number] = entries
            if i < len(weeks.get("closed") or []) and weeks["closed"][i]:
                closed.add(number)
        names_of = {f[0]: f[1] for f in lg.flights.values()}
        names_of |= {k: str(v) for k, v in (self.pack.get("flights") or {}).items() if isinstance(k, str)}
        table = lg.setup.get("points_table")
        table = [float(p) for p in table if _num(p) is not None] if isinstance(table, list) else None
        return PackBoard(out, lg, table or None, names_of, closed, self.today)

    def week_number(self, week_id: str) -> int | None:
        """The pack's number for the week `week_id`; None when the pack hasn't it."""
        weeks = self.pack.get("weeks") or {}
        ids, numbers = weeks.get("id") or [], weeks.get("week") or []
        at = ids.index(week_id) if isinstance(ids, list) and week_id in ids else None
        return _int(numbers[at]) if at is not None and isinstance(numbers, list) and at < len(numbers) else None

    def sim_nets(self, week_id: str, but: str | None = None) -> dict[str, tuple[int, bool, str | None]]:
        """This bay's finished rounds of the week the pack doesn't have yet (unsent or sent today; never
        a refused one): team ID -> (net, scored gross, the flight it played in), the booth's count
        (week_results), the latest of a team's week; a result kept without its team ID (before they
        were) under "?" + its team's name, with flight None, as it can't be placed. Never on the board:
        only for where tonight's net would place for the week."""
        local = {u: w for u, w, _ in self._rounds(week_id, but, refused=False)}
        if not local:
            return {}
        out: dict[str, tuple[int, bool, str | None]] = {}
        marks = ", ".join("?" * len(local))
        for team, net, kept_gross, tid, flight in self.store.db.execute(
                "SELECT w.team, w.net, w.gross, w.team_id, w.flight FROM week_results w JOIN rounds r ON r.id = w.round_id"
                f" WHERE r.excluded = 0 AND r.is_league = 1 AND r.round_uuid IN ({marks}) ORDER BY w.ended_at, w.id",
                tuple(local)):
            if _int(net) is not None:
                out[tid or f"?{team}"] = (net, bool(kept_gross), flight)
        return out

    # ---- closest to the pin, the longest drive, the holes -------------------------------------------

    def week_ctp(self, week_id: str, holes: list[int], but: str | None = None,
                 team_of: Callable[[str], str | None] | None = None) -> dict[int, tuple[str, float]] | None:
        """The week's closest tee shot on the green on each of `holes`: hole -> (who, yards). The pack's
        (every counted round of the week, every bay's), with this bay's rounds of the week it doesn't
        have yet (`but`, a round's record, left out). None when the pack can't say."""
        if not self.known("ctp"):
            return None
        marks = []
        for got in (self.pack.get("ctp") or {}).get(week_id) or []:
            if isinstance(got, list) and len(got) == 3 and _int(got[0]) is not None and got[1] \
                    and _num(got[2]) is not None:
                marks.append((got[0], str(got[1]), float(got[2])))
        from roundlocker_scoring import ctp

        marks += self.store.records_ctp_marks(self._local(week_id, but), None, team_of)
        return ctp.closest(marks, holes)

    def longest_drive(self) -> tuple[str, float] | None:
        """The league's longest drive this season: (who, yards): the pack's, or one of this bay's league
        rounds it doesn't have yet (this round's drives so far included). A tie stands with the pack's."""
        if not self.known("longest_drive"):
            return None
        got, best = self.pack.get("longest_drive"), None
        if isinstance(got, list) and len(got) >= 2 and got[0] and _num(got[1]) is not None:
            best = (str(got[0]), float(got[1]))
        local = self.store.records_longest_drive(self._local(drive=True, season=True))
        return max(filter(None, (best, local)), key=lambda b: b[1], default=None)

    def hole_scoring(self, course: str | None, hole: int | None) -> list[int]:
        """Every gross the league's sides have had on this hole of this course this season: the pack's,
        with this bay's league rounds it doesn't have yet. [] when the pack can't say."""
        if not course or hole is None or not self.known("holes"):
            return []
        out: list[int] = []
        holes = self.pack.get("holes") or {}
        for name, by_hole in holes.items():
            if isinstance(name, str) and name.casefold() == course.casefold() and isinstance(by_hole, dict):
                for gross, n in (by_hole.get(str(hole)) or {}).items():
                    try:
                        out += [int(gross)] * max(0, int(n))
                    except (TypeError, ValueError):
                        continue
        return out + self.store.records_hole_scores(self._local(season=True), course, hole)
