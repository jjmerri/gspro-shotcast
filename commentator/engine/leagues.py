"""A paired booth's leagues: which of the account's leagues a round is for (the pick), taking that
league up between rounds, and the decision kept with the round (shotcast-cloud's
docs/dev/league-cloud.md, A2a). A self-hosted booth, or a replay, has none of this: `_pick_round` is
_classify_round of its league file's league, as before.

Part of Engine (commentator/engine/core.py), which is these parts together."""
import os
import time
from dataclasses import dataclass, field
from typing import Any

from .common import log
from ..league import League


@dataclass
class Pick:
    """A round's pick across the account's leagues. `outcome`: cloud_league.LEAGUE (decided for
    `league`, on `entry`), NOT_LEAGUE (every league fails on exact names and fresh data) or UNDECIDED
    (more than one passes, or a stale league or an OCR read could fit); None with no league loaded.
    `league`: the league talked under. `why`: the practice reason, None for a league round."""
    league: League
    entry: dict
    why: str | None
    outcome: str | None
    week_id: str | None = None
    fits: list[str] = field(default_factory=list)   # (the leagues that pass or could: for the log)


class LeaguesMixin:
    """A paired booth's leagues: the pick, taking a league up, and the round's decision."""

    def _start_league_picks(self) -> None:
        """Paired (cloud.startup; not a replay): the booth's leagues are the account's, read from what
        cloud_leagues keeps, and each round picks its own. Self-hosted, nothing."""
        from .. import cloud

        prof = cloud.startup
        if prof is None or self.cfg.source.type == "replay" or prof.bound is None or prof.damage:
            return
        self._cloud_from = (prof.logs, prof.bound, prof.rec.get("league_id"))
        self._empty_league = self.league   # (the booth's league with none loaded: cloud.booth_config's)
        leagues = self._leagues()
        log.info("Shotcast Cloud: %s", "; ".join(
            f"league {lg.name} ({lg.cloud_id}, {'ready' if lg.live else 'waiting for its pack'})" for lg in leagues)
            if leagues else "no league setups kept yet: every round is practice")

    def _leagues(self) -> list | None:
        """The account's leagues as kept now (cloud_league.load), read again when the kept files have
        changed; None self-hosted."""
        if self._cloud_from is None:
            return None
        from .. import cloud_league, cloud_leagues

        logs, bound, default = self._cloud_from
        folder = cloud_leagues.folder_for(logs)
        try:
            key = tuple(sorted((e.name, e.stat().st_mtime_ns, e.stat().st_size) for e in os.scandir(folder)
                               if e.name.endswith(".json")))
        except OSError:
            key = ()
        # (a pair ages out with no file changing: the day is in the key too)
        key = (key, int(time.time() // 3600))
        if self._leagues_key != key:
            try:
                self._cloud_leagues = cloud_league.load(logs, bound, default)
            except Exception as e:   # noqa: BLE001 - what was read last stands
                log.warning("Shotcast Cloud: the leagues kept can't be read (%s)", e)
                return self._cloud_leagues
            self._leagues_key = key
        return self._cloud_leagues

    async def _leagues_ready(self) -> None:
        """Paired: a league sync under way, a moment at most (cloud_leagues.Syncs.ready), so the pick
        reads what it brings; then what's kept."""
        if self._league_syncs is not None:
            try:
                await self._league_syncs.ready()
            except Exception:
                log.exception("Shotcast Cloud: waiting for the league sync failed; the pick reads what's kept")

    def _decide_round(self, names: list[str], course: str | None, holes: tuple[int, int] | tuple[()] | None = None,
                      at: float | None = None) -> Pick:
        """Which league this round is for, over every league the account has (_classify_round of each,
        names matched exactly): exactly one live league passes and no stale or OCR-only fit could, it's
        decided; every one fails, it's not a league round; otherwise undecided. Changes nothing."""
        from ..cloud_league import LEAGUE, NOT_LEAGUE, UNDECIDED

        leagues = self._leagues() or []
        now = time.time() if at is None else at
        if not leagues:
            entry, why = self._classify_round(names, course, holes, league=self._empty_league, at=now)
            return Pick(self._empty_league, entry, why, None)
        passes, could, whys = [], [], []
        for lg in leagues:
            entry, why = self._classify_round(names, course, holes, league=lg, at=now)
            if why is None:
                (passes if lg.live else could).append((lg, entry))
                continue
            whys.append((lg, why))
            if self._classify_round(names, course, holes, league=lg, fuzzy=True, at=now)[1] is None:
                could.append((lg, None))
        fits = [f"{lg.name}{'' if lg.live else ' (waiting for its pack)'}{' (by a misread name)' if e is None else ''}"
                for lg, e in passes + could]
        if len(passes) == 1 and not could:
            lg, entry = passes[0]
            return Pick(lg, entry, None, LEAGUE, lg.week_of(entry), fits)
        talk = self._talked_under(leagues, names)
        if not passes and not could:
            why = whys[0][1] if len(whys) == 1 else "; ".join(f"{lg.name}: {w}" for lg, w in whys)
            return Pick(talk, {}, why, NOT_LEAGUE)
        return Pick(talk, {}, f"which league is undecided: {', '.join(fits)} could be it", UNDECIDED, None, fits)

    def _talked_under(self, leagues: list, names: list[str]) -> League:
        """The league a round with no league decided is talked under: the live one that knows most of its
        names exactly (the one in use on a tie), or the empty League when none knows any."""
        best, most = self._empty_league, 0
        for lg in leagues:
            if not lg.live:
                continue
            n = sum(1 for x in names if lg.match_player(x) or lg.match_team(x))
            if n > most or (n == most and n and lg is self.league):
                best, most = lg, n
        return best

    def _pick_round(self, names: list[str], course: str | None) -> tuple[dict, str | None]:
        """A round being set up or started: its (schedule entry, practice reason). Paired, the account's
        leagues decide (_decide_round), and the league it's talked under is taken up (this is between
        rounds), with the decided week's handicaps. Self-hosted, _classify_round, as ever."""
        if self._leagues() is None:
            return self._classify_round(names, course)
        pick = self._decide_round(names, course)
        self._take_up_league(pick.league)
        if hasattr(pick.league, "week_id"):
            pick.league.week_id = pick.week_id
        self._pick = pick
        if pick.outcome is not None and pick.fits:
            log.info("League pick for %s on %r: %s (%s)", names, course, pick.outcome, ", ".join(pick.fits))
        return pick.entry, pick.why

    def _take_up_league(self, league: League) -> None:
        """Talk under another league (between rounds): what the engine built from its league at start
        (Engine._use_league) built again. The booth's own handicap indexes go with it."""
        if league is self.league:
            return
        log.info("Taking up league %s", getattr(league, "cloud_id", None) and f"{league.name} ({league.cloud_id})"
                 or "none (no league knows the players)")
        league.own_indexes = self.league.own_indexes
        self.league = league
        self._use_league(league)
        self._on_air_cache = None

    # ---- the decision kept with the round -------------------------------------------------------

    def _round_decision(self, r) -> None:
        """A round just started (Engine._start_round): its decision kept with its record, or, for a
        round a stopped booth left (continued: it has one), the kept one taken up again."""
        if self._cloud_from is None or self.store is None or r.uuid is None:
            return
        from .. import cloud_league

        try:
            kept = cloud_league.decision(self.store.db, r.uuid)
            if kept is not None:
                self._resume_decision(r, kept)
                return
            pick = self._pick
            if pick is None or pick.outcome is None:
                return
            self._keep_decision(r, pick.outcome, getattr(pick.league, "cloud_id", None), pick.week_id)
        except Exception:
            log.exception("Shotcast Cloud: round %s's league decision couldn't be kept", r.id)

    def _keep_decision(self, r, outcome: str | None = None, league_id: str | None = None,
                       week_id: str | None = None) -> None:
        """Keep (or, with no `outcome`, bring the teams of) a round's decision up to date."""
        from .. import cloud_league

        if self._cloud_from is None or self.store is None or r.uuid is None:
            return
        if outcome is None:
            kept = cloud_league.decision(self.store.db, r.uuid)
            if kept is None:
                return
            outcome, league_id, week_id = kept["outcome"], kept["league_id"], kept["week_id"]
        names, players = {}, {}
        lg = r.league
        if outcome == cloud_league.LEAGUE and getattr(lg, "cloud_id", None) == league_id:
            for g, player in r.roster.items():
                team = lg.player_team.get(player) if player else lg.match_team(g)
                if team and (tid := lg.team_ids.get(team)):
                    names[g.casefold()] = tid
                    if player:
                        players[player] = tid
        cloud_league.keep(self.store.db, r.uuid, outcome, league_id if outcome == cloud_league.LEAGUE else None,
                          week_id if outcome == cloud_league.LEAGUE else None, names, players)
        log.info("Round %s: league decision kept: %s%s", r.id, outcome,
                 f" ({league_id}, week {week_id})" if outcome == cloud_league.LEAGUE else "")

    def _resume_decision(self, r, kept: dict[str, Any]) -> None:
        """A continued round goes on as it was decided: the league week it was (when it's the league
        the booth is talking under), or practice."""
        from .. import cloud_league

        lg = r.league
        if kept["outcome"] == cloud_league.LEAGUE and getattr(lg, "cloud_id", None) == kept["league_id"]:
            entry = lg.entry_of(kept["week_id"])
            if entry is not None and (not r.is_league or r.schedule is not entry):
                lg.week_id = kept["week_id"]
                r.make_league(entry, r.holes, self.cfg.commentary.round_format)
        elif kept["outcome"] != cloud_league.LEAGUE and r.is_league:
            r.make_practice()
        log.info("Round %s continued: its league decision stands (%s)", r.id, kept["outcome"])

    def _decided_again(self, r, names: list[str], course: str | None,
                       holes: tuple[int, int] | tuple[()]) -> tuple[dict, str | None]:
        """Whether a round's players on `course` are its league's week with these holes: the round's
        own league's entry, or a reason. Self-hosted, _classify_round, as ever; paired, only when the
        account's leagues decide it for the round's league (a round never changes league)."""
        if self._leagues() is None:
            return self._classify_round(names, course, holes=holes)
        pick = self._decide_round(names, course, holes=holes)
        from ..cloud_league import LEAGUE

        if pick.outcome != LEAGUE:
            return {}, pick.why or "no league decided"
        if getattr(pick.league, "cloud_id", None) != getattr(r.league, "cloud_id", None):
            return {}, f"it's {pick.league.name}'s, not {r.league.name}'s"
        entry = r.league.entry_of(pick.week_id)
        return (entry, None) if entry is not None else ({}, "its week isn't in the round's league's setup")
