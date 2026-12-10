"""Club throws: GSPro's Shift+C has the golfer hurl the club, and the booth gives it a line or two.

Part of Engine (commentator/engine/core.py), which is these parts together."""
import asyncio
import sys
import time

from .common import _gspro_name, log
from ..club_throw import ThrowWatcher
from ..facts import club_name
from ..models import if_dropped
from ..prompts import club_throw_prompt
from ..round import _rest_lie, to_par

_ORDINALS = {2: "second", 3: "third", 4: "fourth", 5: "fifth"}


class ClubThrowMixin:
    """Club throws: GSPro's Shift+C has the golfer hurl the club, and the booth gives it a line or two."""

    THROW_GAP_SECONDS = 5.0      # GSPro throws a club at most this often: presses closer than this are one throw
    THROW_JUST_HIT_SECONDS = 60.0   # a shot this soon before the throw is what set it off
    THROW_SHOT_WAIT = 50.0       # seconds to wait for the shot before the throw to be called (GSPro's log holds one 45)
    THROW_IDLE_WAIT = 15.0       # seconds to wait for a quiet booth (a shot's call can still be playing) before dropping it

    def _start_club_throws(self) -> None:
        # (watching whether or not commentary.club_throws is on: the web settings can turn it on mid-session)
        if self.speech is None or self.cfg.source.type == "replay" or sys.platform != "win32":
            return
        loop = asyncio.get_running_loop()
        self._throw_watcher = ThrowWatcher(self.cfg.screen.window_title,
                                           lambda at: loop.call_soon_threadsafe(self._club_thrown, at),
                                           lambda at: loop.call_soon_threadsafe(self._throw_down, at))
        if self._throw_watcher.start():
            log.info("Club throw: watching for GSPro's Shift+C")

    def _seq_at(self, at: float) -> int:
        """The booth's stroke count when `at` was (monotonic): the impacts since don't count."""
        return self._shot_seq - sum(1 for seq, t in self._impact_times.items() if t > at and seq <= self._shot_seq)

    def _throw_down(self, at: float) -> None:
        """Shift+C just went down at `at`, not yet told from typing: who GSPro had up then, and the setup
        on screen, for when it's confirmed (GSPro can move on to the next player in the meantime)."""
        self._throw_snaps = {t: v for t, v in self._throw_snaps.items() if at - t < 10}
        self._throw_snaps[at] = self._throw_snapshot(at)

    def _throw_snapshot(self, at: float):
        """(round, hole seq, stroke count, the setup on screen (a Hud) or None, GSPro's active player and
        their GSPro name, or None) for a press at `at`, read now: at keydown, or at confirmation when keydown went unseen. No
        round in practice mode or on the range."""
        r = self.round
        if r is None or r.ended or at < self._round_started_at or self._off_course():
            return None, None, 0, None, None, None
        seq = self._seq_at(at)
        # Who was over the ball when it was pressed: a setup read since (another player's) doesn't count.
        setup, active = self._last_setup, self.gspro.active_player   # (GSPro switching players needn't strike a ball)
        up = (setup[0] if setup is not None and setup[1] == seq and setup[3] <= at
              and (setup[2] is None or active is None or setup[2] == active) else None)
        return r, r.seq, seq, up, *self._active_player(r, active, up)

    def _club_thrown(self, at: float) -> None:
        """A Shift+C in GSPro, pressed at `at` (on the event loop, a second or so later), tied to the round,
        the hole, the stroke count and GSPro's active player when it was pressed. GSPro throws one club at
        a time, at most every THROW_GAP_SECONDS: a press closer than that to the last throw threw nothing."""
        snap = self._throw_snaps.pop(at, None)
        if self._throw_last_at is not None and abs(at - self._throw_last_at) < self.THROW_GAP_SECONDS:
            return
        self._throw_last_at = at   # (GSPro's gap runs whether or not the booth says anything)
        if snap is None:
            snap = self._throw_snapshot(at)
        r = snap[0]
        if r is None:
            log.info("Club throw (Shift+C) outside a round: not called")
            return
        # A throw in the round counts toward the player's tally, called or not.
        nth = self._count_throw(r, snap[5])
        why = ("club throws turned off" if not self.cfg.commentary.club_throws
               else "the round ended" if self.round is not r or r.ended
               else "practice or the range" if self._off_course()
               else "off air" if not self.commentary_on or self.speech.muted else None)
        if why:
            log.info("Club throw (Shift+C) by %s: not called (%s)", snap[4] or "someone", why)
            return
        self._throw_presses.append((at, *snap[:5], nth))
        if self._throw_task is None or self._throw_task.done():
            self._throw_task = t = asyncio.create_task(self._throw_worker(), name="club-throw")
            t.add_done_callback(lambda t: t.cancelled() or t.exception())

    def _active_player(self, r, active: int | None, setup) -> tuple[str | None, str | None]:
        """(GSPro's active player, their GSPro name): its log's slot `active`, else the player box of the
        setup on screen at the press; (None, None) when neither says (nobody in particular)."""
        if active is not None:   # (by GSPro's own spelling: a confirmed misread's league name isn't in its slots)
            hits = [g for g in r.roster if self._gspro_idx(g) == active]
            if len(hits) == 1:
                return r.roster[hits[0]] or hits[0], hits[0]
        if setup is None or not setup.player_text:
            return None, None
        # The box's own spelling first (two slots for one member: it tells them apart), then whoever it reads as.
        raw = _gspro_name(setup.player_text).casefold()
        keys = [g for g in r.roster if g.casefold() == raw]
        if not keys and (name := self._player(setup.player_text)):
            keys = [g for g, p in r.roster.items() if (p or g) == name]
        return (r.roster[keys[0]] or keys[0], keys[0]) if len(keys) == 1 else (None, None)

    async def _throw_worker(self) -> None:
        """Calls each throw in turn, until none are left (one thrown while a line is being written is
        the next, not lost)."""
        while self._throw_presses:
            press = self._throw_presses.pop(0)
            try:
                await self._call_club_throw(*press)
            except Exception:
                log.exception("Club throw: couldn't call it")

    async def _call_club_throw(self, at: float, r, hole_seq: int, seq: int, setup, player: str | None,
                               nth: int) -> None:
        hole = (r.id, hole_seq)
        cut = []   # the speech queue's generation as the line is written

        def stale() -> str | None:
            if self.round is not r or r.ended:
                return "the round ended"
            if self._off_course():
                return "practice or the range"
            if not self.commentary_on or self.speech.muted or (cut and self.speech.generation != cut[0]):
                return "off air or cut off meanwhile"
            if not self.cfg.commentary.club_throws:
                return "club throws turned off"
            if self._shot_seq != seq or r.seq != hole_seq:
                return "a ball was struck since"
            if hole in self._throw_holes:
                return "the booth already had a word on a throw this hole"
            return None
        if why := stale():
            log.info("Club throw by %s: not called (%s)", player or "someone", why)
            return
        # Thrown while the ball was in the air: that shot's call goes first, and the throw is about it.
        deadline = time.monotonic() + self.THROW_SHOT_WAIT
        while any(not t.done() for t in self._shot_tasks) or not self._impact_recorded(at, seq):
            if time.monotonic() > deadline or (why := stale()):
                log.info("Club throw by %s: not called (%s)", player or "someone",
                         why if stale() else "the shot before it was still being called")
                return
            await asyncio.sleep(0.1)
        last, sure = self._thrower_shot(r, at, player, setup)
        # Written once the booth is quiet: a call still queued then airs or is dropped first, so the
        # recent lines it's written against are only what was heard.
        if not await self._throw_quiet(stale):
            return
        cut.append(self.speech.generation)
        facts = self._throw_facts(r, at, player, setup, last, sure, nth)
        who, _ = self._who(player) if player else (None, None)
        user, facts_text = club_throw_prompt(player=who, hole=self.state.current_hole, facts=facts,
                                             recent_lines=self.state.recent_lines)
        log.info("Club throw: %s threw it (%s this round)%s", player or "someone", nth if player else "?",
                 f", after stroke {last.shot_number} on {last.hole}" if last else "")
        lines = await self._compose("club-throw", self.live_llm, user, facts_text, [], mode="news")
        if lines and await self._throw_quiet(stale):
            # The hole's had its word, unless none of it is heard (dropped by speech): then it's open again.
            self._throw_holes.add(hole)
            unheard = []

            def dropped(line) -> None:
                unheard.append(line)
                if len(unheard) == len(lines):
                    self._throw_holes.discard(hole)
            try:
                self._air_lines("club-throw", lines)
            except BaseException:
                if all(getattr(line, "_speech", None) is None for line in lines):
                    self._throw_holes.discard(hole)   # (never reached the speech queue)
                raise
            finally:   # (speech has them even if the transcript couldn't be written)
                for line in lines:
                    if_dropped(line, lambda line=line: dropped(line))

    async def _throw_quiet(self, stale) -> bool:
        """Wait (bounded) for the booth to stop talking; False, logged, if it didn't or the moment passed."""
        deadline = time.monotonic() + self.THROW_IDLE_WAIT
        while not self.speech.is_idle() and time.monotonic() < deadline and not stale():
            await asyncio.sleep(0.1)
        if (why := stale()) or not self.speech.is_idle():
            log.info("Club throw line dropped: %s", why or "the booth stayed busy")
            return False
        return True

    def _off_course(self) -> bool:
        """GSPro's practice mode or the driving range, with the round still open behind it."""
        return self._practice or self._on_range()

    def _impact_recorded(self, at: float, seq: int) -> bool:
        """Stroke `seq` has whatever record it's getting, for a throw pressed at `at`. A shot GSPro's log
        holds until the ball stops is struck, and counted, well before it has one; one struck over
        THROW_SHOT_WAIT before the press has had its chance (or was never going to: a practice swing,
        a range ball), measured from the press so a fresh stroke still unrecorded at the deadline isn't."""
        struck = self._impact_times.get(seq)
        return (seq == 0 or struck is None or at - struck > self.THROW_SHOT_WAIT
                or any(x.impact_seq == seq for x in self.state.shots))

    def _count_throw(self, r, gspro_name: str | None) -> int:
        """Which throw of the round this is for the player GSPro calls `gspro_name`, counting it (called
        or not). Counted by GSPro's spelling, and through the round's renames, so a name the booth
        corrects since (whose it is, or how it's spelled) keeps its tally."""
        counts = self._throws.setdefault(r.id, {})
        if gspro_name is None:
            return 1
        counts[gspro_name] = counts.get(gspro_name, 0) + 1
        now = r.current_name(gspro_name)
        return sum(n for g, n in counts.items() if r.current_name(g) == now)

    def _thrower_shot(self, r, at: float, player: str | None, setup):
        """(the last swing `player` made this round before the throw, a mulligan too, or None; whether
        "no swing yet" is sure)."""
        if player is None:
            return None, False
        mine = [x for x in self.state.shots if x.round_id == r.id and x.player == player
                and x.impact_at is not None and x.impact_at <= at]
        # "Hasn't hit a shot yet" only when the screen shows this player over their first stroke of the
        # round's first hole: a booth that joined partway hasn't seen the strokes before it.
        sure = bool(mine) or (r.seq == 1 and setup is not None and setup.shot_number == 1
                              and self._player(setup.player_text) == player)
        return max(mine, key=lambda x: x.impact_at, default=None), sure

    def _throw_facts(self, r, at: float, player: str | None, setup, last, sure: bool, nth: int) -> list[str]:
        who = (self._display(player) if player else None) or "The player"
        facts = [f"{who} just threw the club in frustration."]
        if nth > 1:
            facts.append(f"That's {who}'s {_ORDINALS.get(nth, f'{nth}th')} club throw this round.")
        if last is None:
            if sure:
                facts.append(f"{who} hasn't hit a shot yet this round: the club went before {who} struck a single ball.")
        else:
            ago = round(at - last.impact_at)
            facts.append((f"What most likely set it off, {who}'s last shot ({ago} seconds before the throw): "
                          if ago <= self.THROW_JUST_HIT_SECONDS else
                          f"{who}'s last shot, a while before the throw"
                          + (" (on an earlier hole)" if last.hole_seq != r.seq else "") + ": ")
                         + self._throw_shot_words(last)
                         + ("; then taken back, a mulligan, so it's off the card." if last.mulligan else "."))
        side = r.side_for(player) if player else None
        if side is not None and r.seq > 1 and (tally := r.par_type_to_par(side, r.seq - 1, self.state.shots)):
            facts.append(f"Round score before this hole: {side.label} is "
                         f"{to_par(sum(v for v, _ in tally.values()))} through {r.seq - 1} "
                         f"hole{'s' if r.seq > 2 else ''}.")
        if last is not None and last.hole_seq == r.seq and last.par:
            facts.append(f"The hole is a par {last.par}.")
        if r.seq > 1 and (standing := r.standing_fact(r.seq - 1)):
            facts.append(standing)
        if setup is not None and player is not None and self._player(setup.player_text) == player:
            facts.append("Up next: " + self._setup_brief(setup, who, up=True, hole=self.hole_number,
                                                         par=self.current_par))
        return facts + self._roster_facts()

    def _throw_shot_words(self, rec) -> str:
        """'stroke 2, a 7-iron from 160 yds from the fairway that carried 152 yards and finished in the rough'."""
        what = "a putt" if rec.shot.is_putt else f"a {club_name(rec.shot.club)}" if club_name(rec.shot.club) else "a shot"
        text = (f"stroke {rec.shot_number}, " if rec.shot_number else "") + what
        if rec.to_pin_before:
            text += f" from {rec.to_pin_before}"
        if rec.lie_before and not rec.shot.is_putt:
            text += f" from the {rec.lie_before.lower()}"
        carry = rec.carry_game or (self._raw_yards(rec.shot) if rec.shot.carry else None)
        if carry and not rec.shot.is_putt:
            text += f" that carried {round(carry)} yards"
        if rec.outcome == "holed":
            text += ", holed"
        elif rec.shot.is_putt and rec.outcome == "missed":
            text += ", missed" + (f" ({rec.cup.replace('_', ' ')})" if rec.cup else "")
        elif rec.outcome == "conceded":
            text += ", left inside the gimme circle"
        elif "in_water" in rec.tags:   # (no resting lie: GSPro saw the splash)
            text += ", into the water"
        elif "out_of_bounds" in rec.tags:
            text += ", out of bounds"
        elif "in_hazard" in rec.tags:
            text += ", into a penalty area"
        elif lie := _rest_lie(rec):   # (GSPro's round file over the screen's read)
            text += (" and finished" if carry and not rec.shot.is_putt else ", finished") + f" in the {lie.lower()}"
        return text
