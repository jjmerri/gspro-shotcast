"""League history from earlier seasons (and this season's standings), as facts for the booth.

Built by `python -m commentator import-league`; everything here is counted in code so the
model only phrases it.
"""

import json
import re
from pathlib import Path
from typing import Any

from .league_import import ordinal
from .round import FORMAT_NAMES


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _place(n: int | None, tied: bool = False) -> str:
    return ("tied " if tied else "") + ordinal(n) if n else "unknown"


def ctp_wins(season: dict[str, Any], player: str) -> int:
    """Closest-to-the-pin prizes a player won in a season. The Results sheet holds money, one row
    per player per week, so a $40 week at $20 a pin is two. The prize is the season's "CTP - $N"
    payout, else (an early season with no payout line) its smallest CTP amount."""
    awards = [a for a in season.get("awards", []) if a["kind"] == "ctp" and (a.get("amount") or 0) > 0]
    prize = next((float(m.group(1)) for line in season.get("payouts", [])
                  if (m := re.match(r"ctp\s*-\s*\$(\d+(?:\.\d+)?)", line, re.I))), None)
    prize = prize or min((a["amount"] for a in awards), default=None)
    return sum(max(1, round(a["amount"] / prize)) for a in awards if a["player"] == player)


class History:
    # Hooks a cloud booth's History turns (cloud_league.CloudHistory, from the league's seasons part):
    # `flights`, a season's flights read (a title per flight, the field the team's flight); `newcomers`
    # off, no "new pairing" or "new to the league" line (earlier seasons may be missing, or a name not
    # linked); `unknowns` off, an unknown place, course, week or format left out, not said as "unknown"
    # or "None". A history file has none of these: it reads as it always has.
    flights = False
    newcomers = True
    unknowns = True

    def __init__(self, data: dict[str, Any]) -> None:
        self.current_year = data.get("current_year")
        self.seasons = data.get("seasons", [])

    @classmethod
    def load(cls, path: str | Path | None) -> "History":
        if path and Path(path).exists():
            return cls(json.loads(Path(path).read_text(encoding="utf-8-sig")))
        return cls({})

    def past(self) -> list[dict]:
        return [s for s in self.seasons if s.get("year") != self.current_year]

    def current(self) -> dict | None:
        return next((s for s in self.seasons if s.get("year") == self.current_year), None)

    @staticmethod
    def _entry(season: dict, players: set[str]) -> dict | None:
        return next((t for t in season.get("teams", []) if set(t.get("players", [])) == players), None)

    def team_facts(self, label: str, players: list[str], fmt: str | None = None, course: str | None = None,
                   same_course=None) -> list[str]:
        """`same_course(name)` says whether a past week's course is this round's; without it, by name."""
        pair = set(players)
        same_course = same_course or (lambda name: _same_course(name, course))
        facts = []
        won = [(s, t) for s in self.past() if s.get("complete") and (t := self._entry(s, pair)) and t.get("rank") == 1]
        titles = [s["year"] for s, _ in won]
        if titles:
            facts.append(f"{label} won {self._titles(won)}" + (f", so they're the defending {self._champions(won)}." if
                         self._defends(titles) else "."))
        seasons = [(s, t) for s in self.past() if (t := self._entry(s, pair))]
        if seasons:
            s, t = seasons[0]
            if self.unknowns or t.get("rank"):
                facts.append(f"In {s['year']} {label} finished {_place(t.get('rank'), t.get('rank_tied'))} of "
                             f"{self._field(s, t)}.")
            wins = sum(1 for s, t in seasons for w in t["weeks"] if w["place"] == 1)
            if wins:
                facts.append(f"{label} have won or tied for first in {wins} league weeks over "
                             f"{len(seasons)} season{'s' if len(seasons) > 1 else ''}.")
            if fmt:
                weeks = [(s["year"], w) for s, t in seasons for w in t["weeks"] if w["format"] == fmt and w["place"]]
                if weeks:
                    avg = sum(w["place"] for _, w in weeks) / len(weeks)
                    year, best = min(weeks, key=lambda yw: yw[1]["place"])
                    facts.append(f"In {len(weeks)} earlier {FORMAT_NAMES.get(fmt, fmt)} weeks {label} averaged about "
                                 f"{ordinal(round(avg))} place; best: {_place(best['place'], best['tied'])}"
                                 + (f" at {best['course']}" if self.unknowns or best.get("course") else "")
                                 + f" in {year}.")
        else:
            if self.newcomers:
                facts.append(f"{label} are a new pairing this season.")
            for p in players:
                past = [(s, t) for s in self.past() for t in s.get("teams", []) if p in t.get("players", [])]
                if past:
                    s, t = past[0]
                    partner = [x for x in t["players"] if x != p]
                    if self.unknowns or t.get("rank"):
                        facts.append(f"{p} finished {_place(t.get('rank'), t.get('rank_tied'))} in {s['year']}"
                                     + (f" playing with {partner[0]}." if partner else "."))
                elif self.newcomers:
                    facts.append(f"{p} is new to the league this season.")
        if course:
            for s in self.past():
                for t in s.get("teams", []):
                    if pair & set(t.get("players", [])):
                        for w in t["weeks"]:
                            if w.get("course") and same_course(w["course"]) and w["place"]:
                                facts.append(f"{t['label'].replace('/', ' and ')} played {w['course']} in {s['year']}"
                                             f"{self._which(w)} and placed {_place(w['place'], w['tied'])}.")
        for p in players:
            by_year = [(s.get("year"), n) for s in self.seasons if (n := ctp_wins(s, p))]
            total = sum(n for _, n in by_year)
            if total:
                years = _join([f"{n} in {y}" for y, n in sorted(by_year, key=lambda yn: yn[0] or 0)])
                facts.append(f"{p} has won {total} closest-to-the-pin prize{'s' if total > 1 else ''} "
                             f"in league play ({years}).")
        return facts

    # ---- the hooks (a history file's reading by default) ----------------------------------------------

    def _defends(self, titles: list) -> bool:
        """The latest title is the latest season's: "so they're the defending champions"."""
        return max(titles) == max(s["year"] for s in self.past())

    def _which(self, week: dict) -> str:
        """A past week's " (week 3, best ball)"; with `unknowns` off, only what's known of it."""
        if self.unknowns:
            return f" (week {week['week']}, {FORMAT_NAMES.get(week['format'], week['format'])})"
        known = ([f"week {week['week']}"] if week.get("week") is not None else []) + \
                ([FORMAT_NAMES.get(week["format"], week["format"])] if week.get("format") else [])
        return f" ({', '.join(known)})" if known else ""

    def _flight(self, season: dict, team: dict) -> str | None:
        """The name of the flight a team played in that season, with `flights` on and the season's
        flights known; else None (the whole league)."""
        names = season.get("flights") if self.flights else None
        name = names.get(team.get("flight")) if isinstance(names, dict) and team.get("flight") else None
        return str(name) if name else None

    def _titles(self, won: list[tuple[dict, dict]]) -> str:
        """What a team won and when: "the league in 2023 and 2025"; by flight, "the A flight in 2025"
        ("the league in 2023 and the A flight in 2025")."""
        if not self.flights:
            return "the league in " + _join([str(y) for y in sorted(s["year"] for s, _ in won)])
        what: dict[str, list[str]] = {}
        for s, t in sorted(won, key=lambda st: st[0]["year"]):
            name = self._flight(s, t)
            years = what.setdefault(f"the {name} flight" if name else "the league", [])
            if str(s["year"]) not in years:   # (two undated seasons say "an earlier season" once)
                years.append(str(s["year"]))
        return _join([f"{k} in {_join(v)}" for k, v in what.items()])

    def _champions(self, won: list[tuple[dict, dict]]) -> str:
        """The latest title's: "champions", by flight "A flight champions"."""
        name = self._flight(*max(won, key=lambda st: st[0]["year"])) if self.flights else None
        return f"{name} flight champions" if name else "champions"

    def _field(self, season: dict, team: dict) -> str:
        """The field a team finished in: "12 teams", by flight "6 teams in the A flight" (the flight's)."""
        name = self._flight(season, team)
        if name is None:
            return f"{season.get('team_count')} teams"
        n = sum(1 for t in season.get("teams", []) if t.get("flight") == team.get("flight"))
        return f"{n} teams in the {name} flight"

    def standings_facts(self, label: str, players: list[str]) -> list[str]:
        season = self.current()
        if not season:
            return []
        teams = [t for t in season.get("teams", []) if t["weeks"]]
        mine = self._entry(season, set(players))
        if not teams:
            return [f"No {season['year']} league weeks have been recorded yet."]
        if not mine or not mine["weeks"]:
            return [f"{label} haven't posted a {season['year']} week yet in the standings."]
        leader = min(teams, key=lambda t: t["rank"])
        facts = [f"{season['year']} standings: {label} are {_place(mine['rank'], mine.get('rank_tied'))} of "
                 f"{season.get('team_count')} with {mine['total']:g} points after {len(mine['weeks'])} weeks."]
        if leader is not mine:
            facts.append(f"The leaders, {leader['label']}, have {leader['total']:g} points.")
        last = mine["weeks"][-1]
        facts.append(f"Last week out ({last['course']}) they placed {_place(last['place'], last['tied'])}.")
        return facts


def _same_course(a: str, b: str) -> bool:
    from .league import course_match_score

    return course_match_score(a, b) >= 0.6
