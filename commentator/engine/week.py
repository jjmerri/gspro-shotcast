"""The league week: Squabbit's leaderboard and the sim's closest to the pin; paired with RoundLocker
Cloud, the league's pack's (cloud_talk: the board per flight, closest to the pin, the longest drive and
the holes, with this bay's rounds it doesn't have yet), and nothing without it.

Part of Engine (commentator/engine/core.py), which is these parts together."""
import time

from .common import log
from ..board import ALL, flight_label, place
from ..facts import ctp_text as _ctp_text, ordinal
from ..round import Round, to_par

# A helper's `talk` default: read the pack now. A fact made of several reads passes one Talk to each,
# since a pack can land between two reads (a board of one and a word of the next).
FRESH = object()


class WeekMixin:
    """The league week: Squabbit's leaderboard and the sim's closest to the pin."""

    def _week_others(self, r: Round, team: str | None = None, talk=FRESH) -> list:
        """This week's results posted on Squabbit by teams not in this round, best first ([] when unknown).
        Paired: the league's posted results, of `team`'s flight when it's given."""
        week = r.schedule.get("week")
        if self._cloud_from is not None:
            board, week = self._pack_week(r, talk) if r.is_league and week else (None, None)
            if board is None or week not in board.weeks:
                return []
            if talk is FRESH:
                talk = self._league_talk(r)
            here = {self._on_board(r, talk, t) for t in r.teams if t}
            if team and (team := self._on_board(r, talk, team)) is None:
                return []
            flight = self._week_flight(board, week, team) if team else ALL
            return [e for e in board.posted(week, flight=flight) if e.team not in here]
        if not self.board or not r.is_league or not week:
            return []
        here = {t for t in r.teams if t}
        return [e for e in self.board.posted(week) if e.team not in here]

    def _record_week_results(self, r: Round, row_of: dict[str, int]) -> None:
        """Keep each league team's finished week net from this round (the stats page shows it until the
        team posts on Squabbit), and put the page's league cards up with it."""
        week = r.schedule.get("week") if r.is_league else None
        if not week:
            return
        done = False
        lg = self._round_league(r)
        for t in dict.fromkeys(t for t in r.teams if t in self.league.team_players):
            if (tn := r.team_net(t)) and tn[1] == r.holes and t in row_of:
                holes = {r.start_hole + q - 1: v for q, v in (r.team_holes(t) or {}).items()}
                self.store.record_week_result(week, r.schedule.get("end_date"), t, tn[0], row_of[t], holes,
                                              gross=r.score_word(t) == "gross",
                                              team_id=(getattr(lg, "team_ids", None) or {}).get(t),
                                              flight=(lg.flight(t) or (None,))[0])
                done = True
        if done:
            self._publish_league_page()

    def _week_panel(self) -> dict | None:
        """The Live tab's week board while a league round is on (live/week.json): every team that's
        posted this week on Squabbit or finished it on the sim, the team(s) on the sim now with their
        running net, and who's yet to play. None outside a league round, or with no board for its week."""
        r = self.round
        board = self._league_board() if r is not None and not r.ended and r.is_league else None
        week = r.schedule.get("week") if board else None
        if not week or week not in board.weeks:
            return None
        here = [t for t in r.teams if t in self.league.team_players]
        name = self.league.team_name
        players = self.league.team_players.get
        rows = [{"team": name(e.team), "players": players(e.team, []), "net": e.net, **({"sim": True} if e.sim else {})}
                for e in board.posted(week) if e.team not in here]
        for t in here:
            tn = r.team_net(t)
            rows.append({"team": name(t), "players": players(t, []), "net": tn[0] if tn else None,
                         "thru": tn[1] if tn else 0, "on": True})
        return {"week": week, "course": r.schedule.get("course") or r.course, "deadline": r.schedule.get("end_date"),
                "holes": r.holes, "rows": rows,
                "waiting": [name(e.team) for e in board.weeks[week] if e.net is None and e.team not in here]}

    def _board_standings(self, r: Round) -> list[str] | None:
        """The season standings from Squabbit's final weeks. None when the board can't say (no fetch,
        no points table), so the history file's standings stand in."""
        if self._cloud_from is not None:
            return self._cloud_standings(r)
        b = self.board
        if not b or not b.points_table:
            return None
        table, weeks = b.standings(time.strftime("%Y-%m-%d"))
        if not weeks:
            return ["No league week is final yet this season, so there are no standings to talk about."]
        def where(pts, pl):
            return ("tied " if sum(1 for _, q, _ in table if q == pts) > 1 else "") + ordinal(pl)
        facts = [f"Season standings after {weeks} final week{'s' if weeks != 1 else ''} (from Squabbit): "
                 + ", ".join(f"{where(pts, pl)} {self.league.team_name(t)} with {pts:g} points"
                             for t, pts, pl in table[:3]) + f", of {len(table)} teams."]
        top = {t for t, _, _ in table[:3]}
        for t, pts, pl in table:
            if t in r.teams and t not in top:
                facts.append(f"{self.league.team_name(t)} are {where(pts, pl)} in the standings with {pts:g} points.")
        return facts

    def _week_board_facts(self, r: Round, closing: bool) -> list[str]:
        """Where this week stands on Squabbit: the other teams' posted nets (opener), and where this
        round's net would place among them (closer). Paired, the league's (_cloud_week_facts)."""
        if self._cloud_from is not None:
            return self._cloud_week_facts(r, closing)
        week = r.schedule.get("week")
        if not self.board or not r.is_league or not week or week not in self.board.weeks:
            if closing and r.schedule and r.is_league:
                return ["Where this round places for the week isn't known yet: every team plays the same week "
                        "on its own schedule."]
            return []
        others = self._week_others(r)
        here = [t for t in r.teams if t]
        field = self.board.team_count(week) - len(here)
        names = " and ".join(self.league.team_name(t) for t in here) or "this group"
        if not closing:
            if not others:
                return [f"No other team has posted a week {week} score on Squabbit yet, so {names} can set the "
                        f"number to beat."]
            best = [e for e in others if e.net == others[0].net]
            lead = (" and ".join(self.league.team_name(e.team) for e in best)
                    + f" {'share' if len(best) > 1 else 'have'} the best at net {to_par(others[0].net)}")
            nxt = next((e for e in others if e.net != others[0].net), None)
            return [f"Week {week} so far on Squabbit: {len(others)} of the other {field} teams have posted. {lead}"
                    + (f", then {self.league.team_name(nxt.team)} at net {to_par(nxt.net)}" if nxt else "") + "."]
        facts = []
        for team in here:
            tn = r.team_net(team)
            if not tn or tn[1] < r.holes:
                continue
            label = self.league.team_name(team)
            if not others:
                facts.append(f"By the booth's count {label} finish week {week} at net {to_par(tn[0])}. No other team "
                             f"has posted week {week} on Squabbit yet, so that's the score to beat.")
                continue
            pos, tied = place(tn[0], [e.net for e in others] + [tn[0]])
            facts.append(f"By the booth's count {label} finish week {week} at net {to_par(tn[0])}. Against the "
                         f"{len(others)} other team{'s' if len(others) != 1 else ''} posted on Squabbit so far, that "
                         f"would be {'tied ' if tied else ''}{ordinal(pos)} for the week (Squabbit posts the "
                         f"official result).")
        return facts

    def _week_ctp(self, r: Round, before_id: int | None = None,
                  but: str | None = None) -> dict[int, tuple[str, float]]:
        """The week's closest tee shot on the green per closest-to-the-pin hole, from every league round
        of this week's course on the sim (see Store.week_ctp). Paired, the league's (_cloud_ctp; `but`:
        a round's record left out), {} when it can't say: _ctp_week tells that apart."""
        if not r.is_league or not r.ctp_holes:
            return {}
        if self._cloud_from is not None:
            return self._cloud_ctp(r, but) or {}
        return self._schedule_ctp(r.schedule, [r.course], r.ctp_holes, before_id)

    def _schedule_ctp(self, entry: dict, courses: list[str | None], holes: list[int],
                      before_id: int | None = None) -> dict[int, tuple[str, float]]:
        """A schedule week's closest tee shots on the green on its closest-to-the-pin holes, from the
        sim's league rounds on its course (see Store.week_ctp)."""
        ends = [e["end_date"] for e in self.league.data.get("schedule") or [] if e.get("end_date")]
        if not ends or not holes:
            return {}
        import datetime

        since = (datetime.date.fromisoformat(min(ends)) - datetime.timedelta(days=120)).isoformat()
        courses = [c for c in (*courses, entry.get("course"), entry.get("gspro_course")) if c]
        return self.store.week_ctp(courses, holes, since, before_id, team_of=self._team_label)

    def _team_label(self, name: str) -> str | None:
        """The league team a GSPro name plays for, by its display name (a shot with no known hitter)."""
        player = self.league.match_player(name)
        team = self.league.player_team.get(player) if player else self.league.match_team(name)
        return self.league.team_name(team) if team else None

    def _closer_week_ctp(self, r: Round) -> dict[int, tuple[str, str, float]] | None:
        """The week's best tee shot per CTP hole from rounds before this one, for the closer to measure
        tonight's against. None outside league weeks with a schedule (the week can't be counted), and
        paired without the pack's word on the week."""
        if self._cloud_from is not None:
            got = self._cloud_ctp(r, but=r.uuid) if r.is_league and r.ctp_holes else None
            return None if got is None else {h: (who, _ctp_text(y), y) for h, (who, y) in got.items()}
        if not r.is_league or not r.ctp_holes \
                or not any(e.get("end_date") for e in self.league.data.get("schedule") or []):
            return None
        return {h: (who, _ctp_text(y), y) for h, (who, y) in self._week_ctp(r, before_id=r.shot_floor).items()}

    def _ctp_week(self, r: Round) -> dict[int, tuple[str, float]] | None:
        """The week's best tee shot per CTP hole from rounds before this one (the tee shot leader's), or
        None when the week can't be known (paired: the pack can't say), so nothing is claimed of it."""
        if self._cloud_from is None:
            return self._week_ctp(r, before_id=r.shot_floor)
        return self._cloud_ctp(r, but=r.uuid) if r.is_league and r.ctp_holes else None

    def _week_ctp_facts(self, r: Round) -> list[str]:
        if not r.is_league:
            return []
        if self._cloud_from is not None:
            best = self._cloud_ctp(r) if r.ctp_holes else {}
            if best is None:
                return []   # (the pack can't say: nothing, never "nobody has one yet")
        else:
            best = self._week_ctp(r)
        facts = []
        for hole in r.ctp_holes:
            if hole in best:
                who, yards = best[hole]
                facts.append(f"Closest to the pin on hole {hole} this week so far: {who}, {_ctp_text(yards)} "
                             f"from the hole.")
            else:
                facts.append(f"Nobody has a tee shot on the green on hole {hole} this week yet.")
        return facts

    # ---- paired: the league's pack (cloud_talk) -------------------------------------------------

    def _round_league(self, r: Round | None):
        """The round's league (else the one the booth talks under)."""
        lg = getattr(r, "league", None) if r is not None else None
        return lg if getattr(lg, "cloud_id", None) else self.league

    def _league_talk(self, r: Round | None = None):
        """Paired: the talk facts of the round's league (else the one the booth talks under) from its
        newest pack kept (one that came mid-round included), when the pack has its talk section (the
        Booth); else None, and the facts are silent."""
        if self._cloud_from is None or self.store is None:
            return None
        league_id = getattr(self._round_league(r), "cloud_id", None)
        lg = next((x for x in self._leagues() or [] if x.cloud_id == league_id), None) if league_id else None
        if not getattr(lg, "talk", False):
            return None
        from ..cloud_talk import Talk

        try:
            return Talk(lg, self.store)
        except Exception:
            log.exception("RoundLocker Cloud: the league's talk facts can't be read")
            return None

    def _posted_word(self, r: Round, talk=FRESH):
        """How each team's posted week score is said ("net" or "gross"): as the pack it came from
        scores it, which can be newer than the round's (a flight's scoring can change mid-round);
        the round's own word without one."""
        if talk is FRESH:
            talk = self._league_talk(r) if r.is_league else None
        week_id = getattr(self._round_league(r), "week_of", lambda e: None)(r.schedule)
        if talk is None or not week_id:
            return r.score_word
        return lambda team: "gross" if team and talk.league.gross(team, week_id) else "net"

    def _cloud_board(self, r: Round | None = None, talk=FRESH):
        if talk is FRESH:
            talk = self._league_talk(r)
        try:
            return talk.board() if talk is not None else None
        except Exception:
            log.exception("RoundLocker Cloud: the league's week board can't be read")
            return None

    def _pack_week(self, r: Round, talk=FRESH):
        """`talk`'s board and the round's week as its pack numbers it, by the week's ID (weeks can be
        renumbered mid-round): (None, None) when the pack hasn't it."""
        if talk is FRESH:
            talk = self._league_talk(r)
        week = talk.week_number(week_id) if talk is not None and (week_id := self._week_id(r)) else None
        board = self._cloud_board(r, talk) if week is not None else None
        return (board, week) if board is not None else (None, None)

    def _week_id(self, r: Round) -> str | None:
        return getattr(self._round_league(r), "week_of", lambda e: None)(r.schedule)

    def _on_board(self, r: Round, talk, team: str | None) -> str | None:
        """`team` (as the round has it) as `talk`'s pack names it, by its team ID (a team can be
        renamed mid-round); None when the pack hasn't it."""
        tid = (getattr(self._round_league(r), "team_ids", None) or {}).get(team)
        return next((n for n, i in talk.league.team_ids.items() if i == tid), None) if tid else None

    @staticmethod
    def _week_flight(board, week: int, team: str | None):
        """The flight `team` played (or plays) `week` in: ALL on a board without flights, or for a side
        that isn't one of its teams."""
        if not board.flights:
            return ALL
        return next((e.flight for e in board.entries(week) if e.team == team), ALL)

    @staticmethod
    def _flight_words(board, f, flighted: bool) -> str:
        """A flight as the facts say it mid-sentence: " in the A flight"; the teams in none, among
        flighted teams, " among the teams in no flight"; nothing for the whole field (ALL, or no team
        in a flight)."""
        if f is ALL or f is None and not flighted:
            return ""
        return " among the teams in no flight" if f is None else f" in {flight_label(board.flights.get(f))}"

    def _cloud_ctp(self, r: Round, but: str | None = None) -> dict[int, tuple[str, float]] | None:
        """The pack's closest to the pin for the round's week, with this bay's rounds of the week it
        doesn't have yet (`but`: a round's record left out, this one's for the closer and the tee shot
        leader). None when it can't say (no talk section, trimmed, the week not found, an error)."""
        talk = self._league_talk(r)
        week_id = getattr(self._round_league(r), "week_of", lambda e: None)(r.schedule) if talk is not None else None
        if not week_id:
            return None
        try:
            return talk.week_ctp(week_id, r.ctp_holes, but=but, team_of=self._team_label)
        except Exception:
            log.exception("RoundLocker Cloud: the week's closest to the pin can't be read")
            return None

    def _league_longest_drive(self) -> tuple[str, float] | None:
        """The league's longest drive this season: (who, yards). Self-hosted, the season file's before
        today or today's, whichever is longer; paired, the pack's with this bay's rounds it doesn't have."""
        if self._cloud_from is None:
            return max(filter(None, (self.store.season_longest_drive(context="league"),
                                     self.store.today_longest_league_drive())), key=lambda b: b[1], default=None)
        talk = self._league_talk(self.round)
        try:
            return talk.longest_drive() if talk is not None else None
        except Exception:
            log.exception("RoundLocker Cloud: the league's longest drive can't be read")
            return None

    def _league_hole_scoring(self, course: str | None, hole: int | None) -> list[int]:
        """Every league gross on this hole of this course this season (Store.hole_scoring's league slice);
        paired, the pack's with this bay's rounds it doesn't have."""
        if self._cloud_from is None:
            return self.store.hole_scoring(course, hole, context="league")
        talk = self._league_talk(self.round)
        try:
            return talk.hole_scoring(course, hole) if talk is not None else []
        except Exception:
            log.exception("RoundLocker Cloud: the league's hole scoring can't be read")
            return []

    def _cloud_standings(self, r: Round) -> list[str]:
        """The season standings as the league's page shows them: each flight's table (the flights the
        round's teams are in), from the weeks final by the league's day. [] when the pack can't say."""
        board = self._cloud_board(r) if r.is_league else None
        if board is None or not board.points_table:
            return []
        tables, weeks = board.season(board.today)
        if not weeks:
            return ["No league week is final yet this season, so there are no standings to talk about."]
        here = [t for t in r.teams if t]
        flights = {board.flight_now(t) for t in here}
        shown = ([(f, t) for f, t in tables if any(x in here for x, _, _ in t)]
                 or [(f, t) for f, t in tables if f in flights] or tables)
        name = self.league.team_name
        facts = []
        for f, table in shown:
            of = self._flight_words(board, f, len(tables) > 1)

            def where(pts, pl, table=table):
                return ("tied " if sum(1 for _, q, _ in table if q == pts) > 1 else "") + ordinal(pl)
            facts.append(f"Season standings{of} after {weeks} final week{'s' if weeks != 1 else ''}: "
                         + ", ".join(f"{where(pts, pl)} {name(t)} with {pts:g} points" for t, pts, pl in table[:3])
                         + f", of {len(table)} teams.")
            top = {t for t, _, _ in table[:3]}
            for t, pts, pl in table:
                if t in here and t not in top:
                    facts.append(f"{name(t)} are {where(pts, pl)} in the standings{of} with {pts:g} points.")
        return facts

    def _cloud_week_facts(self, r: Round, closing: bool) -> list[str]:
        """_week_board_facts from the league's board: the week so far within each of the round's teams'
        flights (opener), and where each team's finished net places in its flight (closer)."""
        talk = self._league_talk(r) if r.is_league and r.schedule.get("week") else None
        board, week = self._pack_week(r, talk)
        if board is None or week not in board.weeks:
            if closing and r.schedule and r.is_league:
                return ["Where this round places for the week isn't known yet: every team plays the same week "
                        "on its own schedule."]
            return []
        here = [t for t in r.teams if t]
        # Each of the round's teams on the board, by its team ID (None: not one the pack has).
        on = {t: self._on_board(r, talk, t) for t in here}
        mine = {b for b in on.values() if b}
        name = self.league.team_name
        kind, posted_kind = r.score_word, self._posted_word(r, talk)

        flighted = any(e.flight is not None for e in board.entries(week))

        def of(f) -> str:
            return self._flight_words(board, f, flighted)

        def others(f) -> list:
            return [e for e in board.posted(week, flight=f) if e.team not in mine]

        facts = []
        if not closing:
            groups: dict = {}
            for t in here:
                if on[t]:   # (one the pack hasn't: no flight to say its week in)
                    groups.setdefault(self._week_flight(board, week, on[t]), []).append(t)
            for f, teams in (groups or ({} if here else {ALL: []})).items():
                rest, names = others(f), " and ".join(name(t) for t in teams) or "this group"
                field = board.team_count(week, f) - sum(1 for e in board.entries(week, f) if e.team in mine)
                if not rest:
                    facts.append(f"No other team{of(f)} has posted a week {week} score yet, so {names} can set the "
                                 f"number to beat.")
                    continue
                best = [e for e in rest if e.net == rest[0].net]
                lead = (" and ".join(name(e.team) for e in best)
                        + f" {'share' if len(best) > 1 else 'have'} the best at {posted_kind(rest[0].team)} "
                          f"{to_par(rest[0].net)}")
                nxt = next((e for e in rest if e.net != rest[0].net), None)
                facts.append(f"Week {week} so far{of(f)}: {len(rest)} of the other {field} teams have posted. {lead}"
                             + (f", then {name(nxt.team)} at {posted_kind(nxt.team)} {to_par(nxt.net)}" if nxt else "") + ".")
            return facts
        # Where tonight's net would place: the posted nets, and this bay's own finished rounds of the week
        # the pack doesn't have yet (never posted: only for this comparison).
        try:
            sims = talk.sim_nets(self._week_id(r), but=r.uuid)
        except Exception:
            log.exception("RoundLocker Cloud: this bay's week results can't be read")
            sims = {}
        # By team ID, each in the flight it played in (a team renamed or moved since stays itself).
        ids = talk.league.team_ids
        skip = {ids.get(b) for b in mine} | {ids.get(e.team) for e in board.posted(week)}
        for team in here:
            tn = r.team_net(team)
            if not tn or tn[1] < r.holes:
                continue
            label, b = name(team), on[team]
            # (its flight's scoring changed since the round began, or the pack hasn't the team)
            if b is None or posted_kind(b) != kind(team):
                facts.append(f"By the booth's count {label} finish week {week} at {kind(team)} {to_par(tn[0])} "
                             "(the league's results page posts the official result).")
                continue
            f = self._week_flight(board, week, b)
            local = [(n, g) for t, (n, g, fl) in sims.items() if t not in skip and (f is ALL or fl == f)]
            # (one kept the other way, its flight's scoring changed since, or one kept without its team:
            # no place, nor a score to beat)
            if any(g != (kind(team) == "gross") for _, g in local) or any(t.startswith("?") for t in sims):
                facts.append(f"By the booth's count {label} finish week {week} at {kind(team)} {to_par(tn[0])} "
                             "(the league's results page posts the official result).")
                continue
            nets = [e.net for e in others(f)] + [n for n, _ in local]
            if not nets:
                facts.append(f"By the booth's count {label} finish week {week} at {kind(team)} {to_par(tn[0])}. No other team"
                             f"{of(f)} has a week {week} score yet, so that's the score to beat.")
                continue
            pos, tied = place(tn[0], nets + [tn[0]])
            facts.append(f"By the booth's count {label} finish week {week} at {kind(team)} {to_par(tn[0])}. Against the "
                         f"{len(nets)} other team{'s' if len(nets) != 1 else ''}{of(f)} with a week {week} score so "
                         f"far, that would be {'tied ' if tied else ''}{ordinal(pos)} for the week (the league's "
                         f"results page posts the official result).")
        return facts
