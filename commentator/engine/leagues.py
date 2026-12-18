"""A paired booth's leagues: which of the account's leagues a round is for (the pick), taking that
league up between rounds, the decision kept with the round (roundlocker-cloud's
docs/dev/league-cloud.md, A2a), and "League round?" on screen when the players' answer would decide
a round the booth can't. A self-hosted booth, or a replay, has none of this: `_pick_round` is
_classify_round of its league file's league, as before.

Part of Engine (commentator/engine/core.py), which is these parts together."""
import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any

from .common import log
from ..history import History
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
    # Undecided: what the players could confirm, (league, its week's entry, by a misread name?), the
    # leagues that pass first (_ask_league_round).
    asks: list[tuple[League, dict, bool]] = field(default_factory=list)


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
        # (the profile's history file, read at start, is never a paired booth's: the empty league's history)
        self.history = getattr(self.league, "history", None) or History({})
        leagues = self._leagues()
        log.info("RoundLocker Cloud: %s", "; ".join(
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
        # (a pair ages out with no file changing: the hour is in the key too)
        key = (key, int(time.time() // 3600))
        if self._leagues_key != key:
            try:
                fresh = cloud_league.load(logs, bound, default)
            except Exception as e:   # noqa: BLE001 - what was read last stands
                log.warning("RoundLocker Cloud: the leagues kept can't be read (%s)", e)
                return self._cloud_leagues
            # A league read from the same setup and pack is the same object: an opener prepared under
            # it, or the league taken up, stays its own across a sync that changed something else.
            had = {lg.key: lg for lg in self._cloud_leagues}
            self._cloud_leagues = [had.get(lg.key, lg) for lg in fresh]
            if self._history_leagues(self._cloud_leagues):   # (else read again, and told again, next time)
                self._leagues_key = key
        return self._cloud_leagues

    async def _leagues_ready(self) -> None:
        """Paired: a league sync under way, a moment at most (cloud_leagues.Syncs.ready), so the pick
        reads what it brings; then what's kept."""
        if self._league_syncs is not None:
            try:
                await self._league_syncs.ready()
            except Exception:
                log.exception("RoundLocker Cloud: waiting for the league sync failed; the pick reads what's kept")

    def _decide_round(self, names: list[str], course: str | None, holes: tuple[int, int] | tuple[()] | None = None,
                      at: float | None = None, but: str | None = None) -> Pick:
        """Which league this round is for, over every league the account has (_classify_round of each,
        names matched exactly): exactly one live league passes and nothing else could, it's decided;
        every one fails on fresh data (live, no newer setup waiting, the course read), it's not a league
        round; otherwise (more than one passes, a stale league or one with a newer setup waiting, an
        OCR-only fit, no course) undecided. `but`: a round continued, not counted as played by this bay
        (its own decision). Changes nothing."""
        from ..cloud_league import LEAGUE, NOT_LEAGUE, UNDECIDED

        leagues = self._leagues() or []
        now = time.time() if at is None else at
        if not leagues:
            entry, why = self._classify_round(names, course, holes, league=self._empty_league, at=now)
            return Pick(self._empty_league, entry, why, None)
        passes, could, whys, asks = [], [], [], []
        self._played_but = but
        try:
            for lg in leagues:
                entry, why = self._classify_round(names, course, holes, league=lg, at=now)
                if why is None:
                    if lg.live and not lg.pending:
                        passes.append((lg, entry))
                    else:
                        could.append((lg, "waiting for its pack" if not lg.live else "a newer setup waiting"))
                        asks.append((lg, entry, False))   # (it passes on what's kept: the players can say)
                    continue
                whys.append((lg, why))
                if not lg.live or lg.pending:   # (its data may be about to say otherwise)
                    could.append((lg, "waiting for its pack" if not lg.live else "a newer setup waiting"))
                elif (got := self._classify_round(names, course, holes, league=lg, fuzzy=True, at=now))[1] is None:
                    could.append((lg, "by a misread name"))
                    asks.append((lg, got[0], True))
        finally:
            self._played_but = None
        fits = [lg.name for lg, _ in passes] + [f"{lg.name} ({how})" for lg, how in could]
        if len(passes) == 1 and not could:
            lg, entry = passes[0]
            return Pick(lg, entry, None, LEAGUE, lg.week_of(entry), fits)
        talk = self._talked_under(leagues, names)
        if not course and not passes:   # (the course unread: no league can be ruled out)
            return Pick(talk, {}, "which league is undecided: the course wasn't read", UNDECIDED, None, fits)
        if not passes and not could:
            why = whys[0][1] if len(whys) == 1 else "; ".join(f"{lg.name}: {w}" for lg, w in whys)
            return Pick(talk, {}, why, NOT_LEAGUE)
        asks = [(lg, e, False) for lg, e in passes] + asks
        return Pick(talk, {}, f"which league is undecided: {', '.join(fits)} could be it", UNDECIDED, None, fits,
                    [a for a in asks if a[0].week_of(a[1])])

    def _talked_under(self, leagues: list, names: list[str]) -> League:
        """The league a round with no league decided is talked under: the live one that knows most of its
        names exactly (the one in use on a tie), or the empty League when none knows any."""
        best, most = self._empty_league, 0
        for lg in leagues:
            if not lg.live:
                continue
            n = sum(1 for x in names if lg.match_player(x) or lg.match_team(x))
            if n > most or (n == most and n and lg.cloud_id == getattr(self.league, "cloud_id", None)):
                best, most = lg, n
        return best

    def _pick_round(self, names: list[str], course: str | None, resume: bool = False) -> tuple[dict, str | None]:
        """A round being set up or started: its (schedule entry, practice reason). Paired, the account's
        leagues decide (_decide_round), and the league it's talked under is taken up (this is between
        rounds), with the decided week's handicaps. `resume` (a round joined mid-way): a round a stopped
        booth left that this one will continue goes on as it was decided (_resumed_pick). Self-hosted,
        _classify_round, as ever."""
        if self._leagues() is None:
            return self._classify_round(names, course)
        self._take_up_settings()   # (the website's booth settings: between rounds too)
        pick = (self._resumed_pick(names, course) if resume else None) or self._decide_round(names, course)
        self._take_up_league(pick.league)
        if hasattr(pick.league, "week_id"):
            pick.league.week_id = pick.week_id
        self._pick = pick
        if pick.outcome is not None and pick.fits:
            log.info("League pick for %s on %r: %s (%s)", names, course, pick.outcome, ", ".join(pick.fits))
        return pick.entry, pick.why

    def _resumed_pick(self, names: list[str], course: str | None) -> Pick | None:
        """The pick of a round a stopped booth left that the join will continue (round_record.Live.
        continuing): its kept decision, its league taken up by its ID (when still kept). A league
        decision whose league or week has gone, or a practice one, is decided again with that round
        left out of what this bay has played. None when no such round is kept."""
        from .. import cloud_league

        if self.store is None:
            return None
        try:
            uuid = self.store.records.continuing(self.store.course_name(course), names)
            kept = cloud_league.decision(self.store.db, uuid) if uuid else None
        except Exception:
            log.exception("RoundLocker Cloud: the continued round's league decision couldn't be read")
            return None
        if kept is None:
            return self._decide_round(names, course, but=uuid) if uuid else None
        if kept["outcome"] == cloud_league.LEAGUE:
            lg = next((lg for lg in self._leagues() or [] if lg.cloud_id == kept["league_id"]), None)
            entry = lg.entry_of(kept["week_id"]) if lg is not None else None
            if entry is not None:
                log.info("Continuing a round decided for %s week %s", lg.name, entry.get("week"))
                return Pick(lg, entry, None, cloud_league.LEAGUE, kept["week_id"], [lg.name])
        pick = self._decide_round(names, course, but=uuid)
        if kept["outcome"] != cloud_league.LEAGUE:   # (it stays as decided: practice; undecided, it's asked)
            asks = []
            if kept["outcome"] == cloud_league.UNDECIDED:
                # What the players can confirm now: a fresh pick that decides it (its pack came, or
                # the names now read in full pass one week) is asked about, not played as practice.
                asks = pick.asks if pick.outcome == cloud_league.UNDECIDED else \
                    [(pick.league, pick.entry, False)] if pick.outcome == cloud_league.LEAGUE and pick.week_id else []
            pick = Pick(pick.league, {}, pick.why or f"continued as {kept['outcome']}", kept["outcome"], asks=asks)
        return pick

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
        round a stopped booth left (continued: it has one), the kept one taken up again. Undecided,
        with something the players could confirm, they're asked (_ask_league_round)."""
        if self._league_ask is not None and self._league_ask["uuid"] != r.uuid:
            self._withdraw_league_ask(None, "another round started")
        if self._cloud_from is None or self.store is None or r.uuid is None:
            return
        from .. import cloud_league

        try:
            kept = cloud_league.decision(self.store.db, r.uuid)
            pick = self._pick
            if kept is not None:
                self._resume_decision(r, kept)
                if kept["outcome"] == cloud_league.UNDECIDED and pick is not None:
                    self._ask_league_round(r, pick.asks)   # (a question the restart took down)
                return
            if pick is None or pick.outcome is None:
                return
            self._keep_decision(r, pick.outcome, getattr(pick.league, "cloud_id", None), pick.week_id)
            if pick.outcome == cloud_league.UNDECIDED:
                self._ask_league_round(r, pick.asks)
        except Exception:
            log.exception("RoundLocker Cloud: round %s's league decision couldn't be kept", r.id)

    def _keep_decision(self, r, outcome: str | None = None, league_id: str | None = None,
                       week_id: str | None = None, how: str = "auto", asked: list[str] | None = None) -> None:
        """Keep (or, with no `outcome`, bring the teams of, or add to the leagues asked about) a
        round's decision up to date. `how`: the booth's checks (auto) or the players' answer (asked).
        Decided by the booth, a question still up for the round comes down."""
        from .. import cloud_league

        if self._cloud_from is None or self.store is None or r.uuid is None:
            return
        kept = cloud_league.decision(self.store.db, r.uuid)
        if outcome is None:
            if kept is None:
                return
            outcome, league_id, week_id, how = kept["outcome"], kept["league_id"], kept["week_id"], kept["how"]
        elif outcome != cloud_league.UNDECIDED and how == "auto":
            self._withdraw_league_ask(r, "the booth decided it")
        asked = sorted({*(kept["asked"] if kept else []), *(asked or [])})
        names, players = {}, {}
        lg = r.league
        if outcome == cloud_league.LEAGUE and getattr(lg, "cloud_id", None) == league_id:
            for g, player in r.roster.items():
                team = lg.player_team.get(player) if player else lg.match_team(g)
                if team and (tid := lg.team_ids.get(team)):
                    names[g.casefold()] = tid
                    if player:
                        players[player] = tid
        aliases = dict(r.league_aliases) if names else None   # (a misread confirmed as a member: for a restart)
        cloud_league.keep(self.store.db, r.uuid, outcome, league_id if outcome == cloud_league.LEAGUE else None,
                          week_id if outcome == cloud_league.LEAGUE else None, names, players, how, asked, aliases)
        log.info("Round %s: league decision kept: %s%s%s", r.id, outcome,
                 f" ({league_id}, week {week_id})" if outcome == cloud_league.LEAGUE else "",
                 " (the players' answer)" if how == "asked" else "")

    def _resume_decision(self, r, kept: dict[str, Any]) -> None:
        """A continued round goes on as it was decided: the league week it was (when it's the league
        the booth is talking under), or practice."""
        from .. import cloud_league

        lg = r.league
        if kept["outcome"] == cloud_league.LEAGUE and getattr(lg, "cloud_id", None) == kept["league_id"]:
            entry = lg.entry_of(kept["week_id"])
            aliased = self._take_aliases(r, kept.get("aliases") or {}) if entry is not None else False
            if entry is not None and (aliased or not r.is_league or r.schedule is not entry):
                lg.week_id = kept["week_id"]
                r.make_league(entry, entry.get("hole_count") or r.holes, self.cfg.commentary.round_format)
        elif kept["outcome"] != cloud_league.LEAGUE:
            if r.is_league:
                r.make_practice()
            r.kept_practice = True   # (what it was judged by before the stop is gone: not judged again)
        log.info("Round %s continued: its league decision stands (%s)", r.id, kept["outcome"])

    def _decided_again(self, r, names: list[str], course: str | None,
                       holes: tuple[int, int] | tuple[()] | None) -> tuple[dict, str | None]:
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

    def _league_mismatch(self, r) -> str | None:
        """Why a round prepared before the tee (a front-loaded opener's) isn't under the league and week
        the latest pick is: another league (by its ID: a league read again since is the same league),
        or another week of it. None when it is, and always self-hosted (one league)."""
        if r is None or r.league is self.league and not getattr(r.league, "cloud_id", None):
            return None
        mine, now = getattr(r.league, "cloud_id", None), getattr(self.league, "cloud_id", None)
        if mine != now:
            return f"prepared under league {r.league.name}, the tee is {self.league.name}'s"
        if mine and r.is_league:
            week, pick = r.league.week_of(r.schedule), self._pick.week_id if self._pick else None
            if week != pick:
                return f"prepared for week {r.schedule.get('week')}, the tee's pick is another week"
        return None

    def _players_changed(self, r) -> None:
        """A round's players changed (one added, one gone): a league round's teams in its hint follow."""
        if r.is_league:
            self._keep_decision(r)

    def _week_moved(self, r, entry: dict) -> None:
        """A player added to an individual league round fits a week, but not the round's: which week
        the round is is no longer the booth's to say (undecided, no hint), and the players are asked:
        the round's week, the new one, or practice. A round they'd answered already is asked once
        more, its answer standing until they answer again."""
        if self._cloud_from is None or entry is r.schedule:
            return
        from .. import cloud_league

        log.info("Round %s: a player added fits week %s, not the round's week %s", r.id,
                 entry.get("week"), r.schedule.get("week"))
        asks = [(r.league, e, False) for e in (r.schedule, entry) if getattr(r.league, "week_of", lambda e: None)(e)]
        kept = cloud_league.decision(self.store.db, r.uuid) if self.store is not None and r.uuid else None
        if kept is not None and kept["how"] == "asked" and r.uuid not in self._asked_again:
            self._asked_again.add(r.uuid)
            self._withdraw_league_ask(r, "a player added moved the week")
            self._asked_rounds.discard(r.uuid)
        else:
            self._keep_decision(r, cloud_league.UNDECIDED)
        self._ask_league_round(r, asks)


    # ---- "League round?" ------------------------------------------------------------------------

    def _ask_league_round(self, r, asks: list[tuple[League, dict, bool]]) -> None:
        """An undecided round the players' answer would decide (a league and week they can confirm:
        two or more leagues pass, one passes on a stale or soon-replaced setup, one fits by a misread
        name, a player added moves the week): "League round?" on screen, naming the league(s), week
        and teams, with a button per league week (at most three) and one for practice. Once a round
        (a restart asks again, its question gone unanswered); never with nothing to confirm, in a
        replay or self-hosted (no _cloud_from)."""
        from .. import popup

        if (self._cloud_from is None or not asks or r is None or r.ended or r.uuid is None
                or r.uuid in self._asked_rounds or r is not self.round):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return   # (a round started outside the booth's loop: tests)
        asks = asks[:3]
        self._asked_rounds.add(r.uuid)
        course = r.course or "this course"
        said = [(lg, entry, " and ".join(self._ask_teams(r, lg, fuzzy)) or "this group") for lg, entry, fuzzy in asks]
        if len(said) == 1:
            lg, entry, teams = said[0]
            detail = (f"Is this {teams}'s week {entry.get('week')} round of {lg.name} on {course}? If you're "
                      "only practising, it's kept as practice: out of the league's standings and league stats.")
            options = ["Yes, it's league", "No, practice"]
        else:
            these = ", or ".join(f"{teams}'s week {entry.get('week')} round of {lg.name}" for lg, entry, teams in said)
            detail = (f"This could be {these}, on {course}. Which is it? If you're only practising, it's kept as "
                      "practice: out of the leagues' standings and league stats.")
            options = [f"{lg.name}, week {entry.get('week')}" for lg, entry, _ in said] + ["Practice"]
        # (by IDs: the answer takes up the league as it's kept then, a sync since or not)
        ask = {"uuid": r.uuid, "asks": [(lg.cloud_id, lg.week_of(entry), fuzzy) for lg, entry, fuzzy in asks],
               "ids": sorted({lg.cloud_id for lg, _, _ in asks}), "q": None}
        self._league_ask = ask
        self._keep_decision(r, asked=ask["ids"])
        ask["q"] = popup.Choice("League round?", detail, options,
                                on_answer=lambda i: loop.call_soon_threadsafe(self._league_round_answer, ask, i),
                                where=self._popup_where()).show()
        log.info("Round %s: asking on screen whether it's a league round (%s)", r.id,
                 "; ".join(f"{lg.name} week {e.get('week')}{' by a misread name' if f else ''}" for lg, e, f in asks))

    @staticmethod
    def _ask_teams(r, lg, fuzzy: bool) -> list[str]:
        """The teams the round's players are in `lg` (by OCR's rules for a misread fit)."""
        def team_of(g: str) -> str | None:
            player = r.league_aliases.get(g.casefold()) or lg.match_player(g)
            return lg.player_team.get(player) if player else lg.match_team(g)

        if fuzzy and hasattr(lg, "fuzzy"):
            with lg.fuzzy():
                return sorted({t for g in r.roster if (t := team_of(g))})
        return sorted({t for g in r.roster if (t := team_of(g))})

    def _league_round_answer(self, ask: dict, i: int) -> None:
        """The players' answer: a league week (its index in the question) plays the round as that
        week from here (the league as it's kept now: its teams, strokes and prompts; the shots so far
        filed as league); practice keeps it practice. Either is the round's decision, made by asking.
        Too late (the round ended, another began, the question came down), or the league or week
        gone since, nothing; anything going wrong leaves the round as it was."""
        if ask is not self._league_ask:
            return
        self._league_ask = None
        r = self.round
        if r is None or r.uuid != ask["uuid"] or r.ended or self.store is None:
            log.info("League round? answered after its round: left as it is")
            return
        try:
            self._answered(r, ask, i)
        except Exception:
            log.exception("Round %s: the answer to League round? couldn't be taken: the round goes on as it was", r.id)

    def _answered(self, r, ask: dict, i: int) -> None:
        from .. import cloud_league

        if not isinstance(i, int) or not 0 <= i < len(ask["asks"]):
            if r.is_league:   # (a week a player added moved, or an earlier answer: it was league)
                self._made_practice(r)
            r.league_if_holes = None
            self._keep_decision(r, cloud_league.NOT_LEAGUE, how="asked", asked=ask["ids"])
            log.info("Round %s: practice, the players say", r.id)
            return
        league_id, week, fuzzy = ask["asks"][i]
        lg = next((x for x in self._leagues() or [] if x.cloud_id == league_id), None)
        entry = lg.entry_of(week) if lg is not None else None
        if entry is None:
            log.info("Round %s: the players said %s week %s, but it's gone from what's kept: left as it is",
                     r.id, league_id, week)
            return
        if lg is not r.league or fuzzy:
            self._take_up_league(lg)
            r.league = lg
            aliases = {}
            for g in r.roster:   # (the round's names as this league knows them; a misread one by OCR's rules)
                player = r.league_aliases.get(g.casefold()) or lg.match_player(g)
                if player is None and fuzzy:
                    with lg.fuzzy():
                        if player := lg.match_player(g):
                            aliases[g.casefold()] = player
                r.roster[g] = player
            self._take_aliases(r, aliases)
            self.store.round_players(r.uuid, dict(r.roster), r.slot_names)
        lg.week_id = week
        if not (r.is_league and r.schedule is entry):
            r.make_league(entry, entry.get("hole_count") or r.holes, self.cfg.commentary.round_format)
            self._restamp_league(r)
            if r.format == "alternate":
                self._alternate_tee_finishes(r)
            self._bg(self._restamp_league_landed(r))
        self._keep_decision(r, cloud_league.LEAGUE, lg.cloud_id, week, how="asked", asked=ask["ids"])
        log.info("Round %s: %s week %s, the players say: league from here (%s)", r.id, lg.name, entry.get("week"),
                 ", ".join(f"{s.label} strokes {s.strokes}" for s in r.sides))

    def _take_aliases(self, r, aliases: dict[str, str]) -> bool:
        """Misread GSPro names the players confirmed as members (casefolded name: roster name): the
        round knows them as the member from here (its roster, every read of the name, and its shots
        so far, the slot keeping GSPro's name). True if any was new."""
        new = []
        for g in list(r.roster):
            player = aliases.get(g.casefold())
            if player and r.league_aliases.get(g.casefold()) != player:
                new.append((g, player))
                r.league_aliases[g.casefold()] = player
                r.roster[g] = player
        if not new:
            return False
        if self.store is not None and r.uuid is not None:
            self.store.round_players(r.uuid, dict(r.roster), r.slot_names)   # (the slot holds the member first)
        for g, player in new:
            for x in self.state.shots:
                if x.round_id == r.id and x.player == g:
                    x.player = player
            n = (self.store.shots_to_member(g, player, after_id=r.shot_floor or 0, record=r.uuid)
                 if self.store is not None else 0)
            log.info("Round %s: %r is %s, the players say (%d stored shots)", r.id, g, player, n)
        return True

    async def _restamp_league_landed(self, r) -> None:
        # A shot in flight as they answered was filed as practice before it landed: file it again.
        await self._drain_shot_tasks(self.cfg.commentary.wrap_wait_seconds)
        if r.is_league:
            self._restamp_league(r)

    def _withdraw_league_ask(self, r, why: str) -> None:
        """The question comes down unanswered (`r`'s, or any with None): the round ended, was decided
        another way, or another began. No answer, no decision: the round goes as it was. A round let
        go may be asked again."""
        if r is not None:
            self._asked_rounds.discard(r.uuid)
        ask = self._league_ask
        if ask is None or (r is not None and ask["uuid"] != r.uuid):
            return
        self._league_ask = None
        self._asked_rounds.discard(ask["uuid"])
        if ask["q"] is not None:
            ask["q"].close()
        log.info("League round? taken down unanswered: %s", why)
