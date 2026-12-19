"""The league week's recap (commentator/recap.py).

Part of Engine (commentator/engine/core.py), which is these parts together."""
import asyncio
import hashlib
import time

from .common import RECAP_POLL_SECONDS, log
from ..board import Board
from ..models import Line
from ..prompts import retry_prompt


class RecapMixin:
    """The league week's recap (commentator/recap.py)."""

    def _recap_soon(self) -> None:
        """See whether the latest final league weeks (every final one due on the latest final week's date)
        need their recaps built (or rebuilt: their results or footage changed), once the booth's quiet. One build at a time; a call during one looks again
        after it."""
        p = self.cfg.publish
        if not (p.enabled and p.bucket and p.recaps and self._league_page_on and self.commentary_on
                and self.speech is not None) or self.cfg.source.type == "replay" \
                or self.cfg.canned.model_free:   # (every line canned: no model writes the recap either)
            return
        if self._recap_task and not self._recap_task.done():
            self._recap_again = True
            return
        self._recap_task = asyncio.create_task(self._recap_when_quiet(), name="recap")

    def _recap_busy(self) -> bool:
        """A round on, or its stats page publish (which cuts its reel) still to come."""
        r = self.round
        return bool(self._round_handling or (r is not None and not r.ended)
                    or (self._publish_task and not self._publish_task.done()))

    async def _recap_when_quiet(self) -> None:
        while True:
            self._recap_again = False
            while self._recap_busy():
                await asyncio.sleep(RECAP_POLL_SECONDS)
            try:
                await self._build_recap()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("League recap failed")
            if not self._recap_again:
                return

    async def _build_recap(self) -> None:
        from ..stats_web import season_start

        board = self._league_board()
        today = time.strftime("%Y-%m-%d")
        if board is None:
            return
        season = season_start(self.cfg.publish.season_start)

        def due(w: int) -> str:
            return str((self.league.week_entry(w) or {}).get("end_date") or "")
        weeks = [w for w in board.weeks if board.final(w, today) and (not season or due(w) >= season)]
        if not weeks:
            return
        # The weeks due together (two a due date, say) go final together: each gets its recap.
        last = due(max(weeks))
        for week in sorted(w for w in weeks if last and due(w) == last) or [max(weeks)]:
            try:
                await self._build_week_recap(board, week, today, season)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("League recap of week %s failed", week)

    async def _build_week_recap(self, board: Board, week: int, today: str, season: str | None) -> None:
        from .. import recap
        from ..stats_web import round_groups

        facts = recap.week_facts(board, week, today)
        if not facts["rows"]:
            return
        facts["holes"] = await self._week_holes(board, week)
        key = recap.key_of(facts)
        _, of_row = round_groups(self.store.db)
        rows = self.store.week_rounds(self.league.data.get("schedule") or []).get(week, {})
        team_reel = {t: str(of_row[rid]) for t, rid in rows.items() if rid in of_row}
        p = self.cfg.publish
        client = self._s3()
        reels, index = await asyncio.to_thread(recap.load, client, p.bucket, p.prefix)
        found = recap.footage(reels, team_reel, self.league.team_players)
        story = recap.race(facts)
        find = self._turn_finder(team_reel, self._net_cards(week, team_reel))
        # (each team's own finish: a reel two teams shared has one, of whoever finished it; best ball's by net)
        # (one whose shots aren't kept, its reel's as it is)
        found = recap.with_finishes(found, {t: find.finish(t) for t in team_reel if find.played(t)}, team_reel)
        lines = recap.storylines(facts, story) if story else []
        turns = recap.with_beats(recap.turn_moments(story, find),   # (and the shots the storylines' holes swung on)
                                 recap.beat_moments(lines, find)) if story else {}
        by = recap.beat_players(lines, find.counted) if story else {}
        from .. import burn

        trim = burn.ffmpeg() is not None   # (trimmed clips: more fit, a different cut)
        digest = recap.digest(facts, found, turns, by, trim)
        if (index.get(key) or {}).get("hash") == digest or self._recap_tried.get(key) == digest:
            return
        self._recap_tried[key] = digest   # a build that fails isn't paid for again till something changes
        if turns or recap.finishes_to_cut(found):
            # (cut from the streams: one no longer kept shows nothing, the booth catching up over the next clip)
            from .. import highlights

            # (apart: a team's last putt can be a turn too, cut to its own length)
            got = await asyncio.to_thread(highlights.cut_alone, client, p.bucket, p.prefix,
                                          [m for ms in turns.values() for m in ms])
            ended = await asyncio.to_thread(highlights.cut_alone, client, p.bucket, p.prefix,
                                            recap.finishes_to_cut(found))
            found = recap.cut_finishes(recap.with_turns(found, turns, got, team_reel), ended)
        for t, f in found.items():   # (whose balls a gain beat's hole counted: a partner's shot isn't shown for it)
            if t in by:
                f["beat_by"] = by[t]
        clips = recap.choose(facts, found, clip_seconds=recap.TRIM_CLIP_SECONDS if trim else recap.CLIP_SECONDS)
        if not clips:
            log.info("League recap of week %s: no footage of any team's round", week)
            return
        lines = await self._write_recap(facts, clips)
        if lines is None:
            return
        # Every line voiced: (where, Line), where = ("intro", n) / ("clip", i, n) / ("outro", n).
        said = [(("intro", n), l) for n, l in enumerate(lines["intro"])]
        said += [(("clip", i, n), l) for i, ls in sorted(lines["clips"].items()) for n, l in enumerate(ls)]
        said += [(("outro", n), l) for n, l in enumerate(lines["outro"])]
        voiced = await asyncio.gather(*(self.speech._synthesize(Line(speaker=s, text=t)) for _, (s, t) in said))
        voices, audio = {}, []
        for (where, _), (ok, a) in zip(said, voiced):
            samples = getattr(a, "samples", None) if ok else None
            if samples is None or not len(samples):
                continue
            # Named for what's in it: a rebuild's new audio is under new names, the files being cached for good.
            data = recap.wav(samples, a.sample_rate)
            voices[where] = (len(samples) / a.sample_rate, f"a/{hashlib.sha1(data).hexdigest()[:16]}.wav")
            audio.append((voices[where][1], data))
        if not any(w[0] == "intro" for w in voices):
            log.info("League recap of week %s: its lines couldn't be voiced", week)
            return
        playlists = {}
        for c in clips:
            pk = (c["key"], bool(c.get("finish")))
            if pk not in playlists and not c.get("parts"):
                playlists[pk] = await asyncio.to_thread(recap.reel_playlist, client, p.bucket, p.prefix, *pk)
        cuts = []
        for i, c in enumerate(clips):
            spoken = sum(voices[w][0] + recap.LINE_GAP for w in voices if w[:2] == ("clip", i))
            alone = c.get("finish") or c.get("parts")   # (its own playlist: nothing else in it)
            ats = [c["at"]] if alone else found[c["team"]]["ats"]
            cuts.append(recap.cut(c, c.get("parts") or playlists[(c["key"], bool(c.get("finish")))], ats, spoken))
        body, video, sources = recap.timeline(facts, clips, lines, voices, cuts, trim=trim)
        if not body["clips"]:
            log.info("League recap of week %s: none of its clips are in their reels", week)
            return
        video, sources, made = await asyncio.to_thread(recap.make_clips, client, p.bucket, p.prefix, key, body, video, sources)
        video, sources, cards = await asyncio.to_thread(recap.burn_cards, client, p.bucket, p.prefix, key, body, video,
                                                        sources, made)
        made.update(cards)
        entry = await asyncio.to_thread(recap.publish, client, p.bucket, p.prefix, key, body, video, sources, audio,
                                        digest, season, made=made)
        log.info("League recap of week %s up: %s clips, %.0fs of video", week, entry["clips"], entry["duration"])
        if self.alerts is not None:
            await asyncio.to_thread(self.alerts.recap, key, week, entry.get("course"))

    def _net_cards(self, week: int, team_reel: dict[str, str]) -> dict[str, dict[int, list[str]]]:
        """Each best ball team's card for its week's round, whose ball counted on each hole by net
        (recap.net_card, from its players' rounds rows and the week card): team -> hole -> players."""
        from .. import recap
        from ..stats_web import round_groups

        if not team_reel:
            return {}
        _, of_row = round_groups(self.store.db)
        sim = self.store.week_holes(self.league.data.get("schedule") or []).get(week, {})
        card = self.league.week_card(week)
        out = {}
        for team, key in team_reel.items():
            sides = [dict(r) for r in self.store.db.execute(
                "SELECT id, players, scores, strokes FROM rounds WHERE team = ? AND format = 'best_ball'", (team,))
                if str(of_row.get(r["id"])) == key]
            if got := recap.net_card(sides, card, sim.get(team)):
                out[team] = got
        return out

    def _turn_finder(self, team_reel: dict[str, str], cards: dict[str, dict[int, list[str]]] | None = None):
        """recap.turn_moments' `find`: a team's shot on a hole of its week's round (highlights.turn_shot),
        of its players' when it shared the round with another team, and none of another team's; its
        `counted(team, hole)`, the players whose balls counted there (highlights.counted_players); its
        `finish(team)`, the shot that finished the team's round (roundlocker_scoring's finish(), as a reel's
        moment, or None). Best ball's by `cards` (_net_cards'), where known."""
        from roundlocker_scoring import highlights as scored

        from .. import highlights
        from ..stats_web import _late_gimmes, round_groups, shot_rounds

        wanted = set(team_reel.values())
        by_round: dict[str, list[dict]] = {}
        if wanted:   # (no round of the week's here: no shots to read)
            # (a putt conceded after its round was recorded is that round's, finishing its last hole)
            of_shot = _late_gimmes(self.store.db, round_groups(self.store.db)[0], shot_rounds(self.store.db))
            for r in self.store.db.execute("SELECT * FROM shots ORDER BY ts, id"):
                if (g := of_shot.get(r["id"])) is not None and str(g) in wanted:
                    by_round.setdefault(str(g), []).append(dict(r))
        players = self.league.team_players
        shared = {k for k in team_reel.values() if list(team_reel.values()).count(k) > 1}

        def shots_of(team: str) -> list[dict]:
            if (key := team_reel.get(team)) is None:
                return []
            names = {n.casefold() for n in players.get(team, [])}
            others = {n.casefold() for t, ps in players.items() if t != team for n in ps} - names
            return [s for s in by_round.get(key, []) if (who := str(s["player"] or "").casefold()) not in others
                    and (key not in shared or who in names)]

        cards = cards or {}

        def find(team: str, hole: int, want: str) -> dict | None:
            return highlights.turn_shot(shots, hole, want, card=cards.get(team)) if (shots := shots_of(team)) else None
        find.counted = lambda team, hole: highlights.counted_players(shots_of(team), hole, cards.get(team))   # (recap.beat_players')
        # (no booth timing: one cut on its own runs its POST_PUTT or POST_SHOT)
        find.played = lambda team: bool(shots_of(team))
        find.finish = lambda team: highlights._entry(f) if (f := scored.finish(shots_of(team), card=cards.get(team))) else None
        return find

    async def _week_holes(self, board: Board, week: int) -> dict[str, dict[int, int]]:
        """Each posted team's week hole by hole, for the recap's story (recap.race): the sim's card for
        a net it counted, the players' Squabbit rounds for one posted there (read once per team and
        net). Best-effort: a team without one is left out of the story."""
        sim = self.store.week_holes(self.league.data.get("schedule") or []).get(week, {})
        posted = board.posted(week)
        out = {e.team: sim[e.team] for e in posted if e.sim and e.team in sim}
        theirs = {e.team: e.net for e in posted if not e.sim}
        if any(self._recap_holes.get((week, t), (None,))[0] != n for t, n in theirs.items()):
            invite = self.league.squabbit_invite

            def fetch() -> dict[str, dict[int, int]]:
                from ..board import squabbit_holes, week_of
                from ..handicap import week_card
                from ..squabbit import SquabbitClient

                with SquabbitClient() as client:
                    league = client.league_by_invite(invite)
                    t = next((t for t in client.tournaments(league["_id"]) if week_of(t) == week), None) if league else None
                    if t is None:
                        return {}
                    card = self.league.week_card(week)
                    if not card:
                        rounds = client.tournament_rounds(t["_id"])
                        card = week_card(t, rounds[0]) if rounds else None
                    return squabbit_holes(t, client.league_rounds(league["_id"]), card, self.league) if card else {}

            try:
                got = await asyncio.wait_for(asyncio.to_thread(fetch), timeout=self.cfg.squabbit.timeout_seconds)
                for t, n in theirs.items():   # one Squabbit can't score is kept as none, not asked again
                    self._recap_holes[(week, t)] = (n, got.get(t) or {})
            except Exception as e:
                log.warning("League recap: Squabbit hole scores fetch failed (%s); the story leaves those teams out", e)
        out.update({t: holes for t, n in theirs.items()
                    if (cached := self._recap_holes.get((week, t))) and cached[0] == n and (holes := cached[1])})
        return out

    async def _write_recap(self, facts: dict, clips: list[dict]) -> dict | None:
        """The recap's lines from the closer's model, checked against the week's facts and retried
        once: {intro, clips: {i: lines}, outro} of (speaker, text), with any line that still fails
        its check left out (the first try's, if the retry has no intro: cut off, say). None when
        there's no intro left to air."""
        from .. import recap

        user, facts_text = recap.prompt(facts, clips, dict(zip(self.speakers, self._persona_names)))
        ask, lines, first = user, None, None
        for attempt in range(2):
            raw = await self._complete("recap", self.closer_llm, ask, [], schema=recap.schema(self.speakers),
                                       system=self._system_league)
            lines, problems = recap.script(raw, clips, self.speakers)
            checked = {}
            for part, ls in [("intro", lines["intro"]), ("outro", lines["outro"])] + [
                    (i, ls) for i, ls in lines["clips"].items()]:
                good, bad = self._grounded([Line(speaker=s, text=t) for s, t in ls], facts_text, mode="news")
                checked[part] = [(l.speaker, l.text) for l in good]
                problems += bad
            lines = {"intro": checked.get("intro", []), "outro": checked.get("outro", []),
                     "clips": {i: v for i, v in checked.items() if isinstance(i, int)}}
            if not problems:
                return lines
            if attempt == 0:
                self.stats["retries"] += 1
                ask, first = retry_prompt(user, problems), lines
        if first and first["intro"] and not lines["intro"]:   # (a retry that came back with nothing)
            lines = first
        if not lines or not lines["intro"]:
            log.info("League recap of week %s dropped: no usable lines (%s)", facts["week"], "; ".join(problems))
            return None
        return lines
