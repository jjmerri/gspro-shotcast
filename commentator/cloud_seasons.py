"""A paired booth's league history: a league's earlier seasons from its seasons part
(roundlocker-cloud's docs/dev/league-seasons.md, A4), read by the self-hosted booth's `History`.

cloud_leagues keeps the part (`<id>.seasons.json`, fetched when `GET /api/sync`'s
`seasons_generation` moves; there only with league play and the Booth), and each CloudLeague has a
`CloudHistory` of it, which the engine takes up with the league (Engine._use_league). It reads as
history.json's seasons do, with these differences:
- every season is an earlier one, newest first: there is no current year (the standings are the
  pack's board), so an undated season is never taken for this one;
- a season's name is said as its year (`SeasonLabel`: "2025", "Spring 2026"; an undated one "an
  earlier season"), ordered by the season's place in the league's order (`seq`), so History's sort
  and max() work whatever the names;
- a season's flights are read (History's flight hook): "won the A flight in 2025", "finished 2nd of
  6 teams in the A flight";
- no "new pairing" or "new to the league" line unless every earlier season is held and every name
  in them is a roster person's: not with no part held, a trimmed one (its oldest seasons left out),
  one with no season, or a season with names the roster doesn't link (`unmatched` above 0, or not
  said): "Pat Smith" imported is never "Patrick Smith" on the roster, who'd be called new;
- an unknown place, course, week or format is left out (no "finished unknown", "at None");
- no "defending champions" when the latest earlier season is undated (its order among the dated
  ones is the import's guess);
- a season with no team count (or 0) counts its teams.
"""
from __future__ import annotations

from typing import Any

from .history import History

UNDATED = "an earlier season"


class SeasonLabel(str):
    """A season of the seasons part as History says it: its year ("2025", "Spring 2026"), or "an
    earlier season" for an undated one, ordered by `seq` (the league's order, 1 the oldest), so
    History's sort and max() read the cloud's order whatever the names. Two labels are equal when
    they're one season."""
    seq: int

    def __new__(cls, text: str, seq: int) -> "SeasonLabel":
        out = super().__new__(cls, text)
        out.seq = seq
        return out

    def __eq__(self, other: object) -> bool:
        return self.seq == other.seq if isinstance(other, SeasonLabel) else str.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = str.__hash__

    def __lt__(self, other: object) -> bool:
        return self.seq < other.seq if isinstance(other, SeasonLabel) else NotImplemented

    def __le__(self, other: object) -> bool:
        return self.seq <= other.seq if isinstance(other, SeasonLabel) else NotImplemented

    def __gt__(self, other: object) -> bool:
        return self.seq > other.seq if isinstance(other, SeasonLabel) else NotImplemented

    def __ge__(self, other: object) -> bool:
        return self.seq >= other.seq if isinstance(other, SeasonLabel) else NotImplemented


class CloudHistory(History):
    """A league's earlier seasons from its seasons part (cloud_leagues.check_seasons has checked it;
    None: no part held). Every season is an earlier one, newest first."""
    flights = True
    unknowns = False

    def __init__(self, part: dict[str, Any] | None) -> None:
        seasons = []
        for s in sorted((part or {}).get("seasons") or [], key=lambda s: s["seq"], reverse=True):
            seasons.append(s | {"year": SeasonLabel(s["year"] if s.get("year") else UNDATED, s["seq"]),
                                "team_count": s.get("team_count") or len(s.get("teams") or [])})
        super().__init__({"current_year": None, "seasons": seasons})
        self.held = part is not None
        self.trimmed = bool((part or {}).get("trimmed"))
        self.newcomers = (self.held and not self.trimmed and bool(seasons)
                          and all(s.get("unmatched") == 0 for s in seasons))

    def _defends(self, titles: list) -> bool:
        latest = max(s["year"] for s in self.past())
        return str(latest) != UNDATED and super()._defends(titles)

    def past(self) -> list[dict]:
        return list(self.seasons)

    def current(self) -> dict | None:
        return None   # (this season's standings: the pack's board)
