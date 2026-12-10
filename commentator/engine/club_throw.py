"""Club throws: GSPro's Shift+C has the golfer hurl the club, and the booth gives it a line or two.

Part of Engine (commentator/engine/core.py), which is these parts together."""
import asyncio
import sys
import time

from .common import log
from ..club_throw import ThrowFilter, ThrowWatcher
from ..facts import club_name
from ..prompts import club_throw_prompt
from ..round import _rest_lie, to_par

_ORDINALS = {2: "second", 3: "third", 4: "fourth", 5: "fifth"}


class ClubThrowMixin:
    """Club throws: GSPro's Shift+C has the golfer hurl the club, and the booth gives it a line or two."""

    THROW_GROUP_SECONDS = 2.5    # presses this close together are one outburst, called once
    THROW_CONFIRM_SECONDS = ThrowFilter.TYPING_GAP   # a press reaches the engine this long after it's made
    THROW_JUST_HIT_SECONDS = 60.0   # a throw this soon after someone's swing is that player's, about that shot
    THROW_SHOT_WAIT = 50.0       # seconds to wait for the shot before the throw to be called (GSPro's log holds one 45)
    THROW_IDLE_WAIT = 15.0       # seconds to wait for a quiet booth (a shot's call can still be playing) before dropping it

    def _start_club_throws(self) -> None:
        # (watching whether or not commentary.club_throws is on: the web settings can turn it on mid-session)
        if self.speech is None or self.cfg.source.type == "replay" or sys.platform != "win32":
            return
        loop = asyncio.get_running_loop()
        self._throw_watcher = ThrowWatcher(self.cfg.screen.window_title,
                                           lambda at: loop.call_soon_threadsafe(self._club_thrown, at))
        if self._throw_watcher.start():
            log.info("Club throw: watching for GSPro's Shift+C")

    def _seq_at(self, at: float) -> int:
        """The booth's stroke count when `at` was (monotonic): the impacts since don't count."""
        return self._shot_seq - sum(1 for seq, t in self._impact_times.items() if t > at and seq <= self._shot_seq)

    def _club_thrown(self, at: float) -> None:
        """A Shift+C in GSPro, pressed at `at` (on the event loop, a second or so later). Presses in quick
        succession are one outburst; each is tied to the round and the stroke count when it was pressed."""
        r = self.round
        if not self.cfg.commentary.club_throws:
            return
        if (not self.commentary_on or r is None or r.ended or self.speech.muted or at < self._round_started_at
                or self._off_course()):
            log.info("Club throw (Shift+C) %s: not called", "off air" if not self.commentary_on or self.speech.muted
                     else "outside a round")
            return
        seq = self._seq_at(at)
        # Who was over the ball when it was pressed: a setup read since (another player's) doesn't count.
        setup = self._last_setup
        active = self.gspro.active_player   # (GSPro switching players needn't strike a ball)
        up = (setup[0] if setup is not None and setup[1] == seq and setup[3] <= at
              and (setup[2] is None or active is None or setup[2] == active) else None)
        self._throw_presses.append((at, r, seq, up))
        if self._throw_task is None or self._throw_task.done():
            self._throw_task = t = asyncio.create_task(self._throw_worker(), name="club-throw")
            t.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def _throw_worker(self) -> None:
        """Calls each outburst in turn, until no presses are left (one pressed while a line is being
        written is the next outburst, not lost)."""
        while self._throw_presses:
            # (the outburst's next press may still be being confirmed)
            while time.monotonic() - self._throw_presses[-1][0] < self.THROW_GROUP_SECONDS + self.THROW_CONFIRM_SECONDS:
                await asyncio.sleep(0.1)
            batch = [self._throw_presses[0]]
            for p in self._throw_presses[1:]:
                if p[1] is not batch[0][1] or p[2] != batch[0][2] or p[0] - batch[-1][0] > self.THROW_GROUP_SECONDS:
                    break
                batch.append(p)
            del self._throw_presses[:len(batch)]
            try:
                await self._call_club_throw(*batch[0], len(batch))
            except Exception:
                log.exception("Club throw: couldn't call it")

    async def _call_club_throw(self, at: float, r, seq: int, setup, presses: int) -> None:
        def stale() -> str | None:
            if self.round is not r or r.ended:
                return "the round ended"
            if self._off_course():
                return "practice or the range"
            if not self.cfg.commentary.club_throws:
                return "club throws turned off"
            if self._shot_seq != seq:
                return "a ball was struck since"
            return None
        if why := stale():
            if self._impact_recorded(at, seq):   # (the stroke that set it off unknown: nobody's throw)
                self._count_throw(r, at, setup)
            log.info("Club throw: not called (%s)", why)
            return
        # Thrown while the ball was in the air: that shot's call goes first, and the throw is about it.
        deadline = time.monotonic() + self.THROW_SHOT_WAIT
        while any(not t.done() for t in self._shot_tasks) or not self._impact_recorded(at, seq):
            if time.monotonic() > deadline or (why := stale()):
                if self._impact_recorded(at, seq):   # (the stroke that set it off unknown: nobody's throw)
                    self._count_throw(r, at, setup)
                log.info("Club throw: not called (%s)", why if stale() else "the shot before it was still being called")
                return
            await asyncio.sleep(0.1)
        player, last, sure, nth = self._count_throw(r, at, setup)
        # Written once the booth is quiet: a call still queued then airs or is dropped first, so the
        # recent lines it's written against are only what was heard.
        if not await self._throw_quiet(stale):
            return
        facts = self._throw_facts(r, at, player, setup, last, sure, presses, nth)
        who, _ = self._who(player) if player else (None, None)
        user, facts_text = club_throw_prompt(player=who, hole=self.state.current_hole, facts=facts,
                                             recent_lines=self.state.recent_lines)
        log.info("Club throw: %s threw %s (%s this round)%s", player or "someone",
                 f"{presses} times" if presses > 1 else "once", nth if player else "?",
                 f", after stroke {last.shot_number} on {last.hole}" if last else "")
        lines = await self._compose("club-throw", self.live_llm, user, facts_text, [], mode="news")
        if lines and await self._throw_quiet(stale):
            self._air_lines("club-throw", lines)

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

    def _count_throw(self, r, at: float, setup):
        """(who threw, their last swing, whether "no swing yet" is sure, which throw of the round this is
        for them), counting it: a throw whose line went stale is still the next one's "second throw"."""
        player, last, sure = self._thrower(r, at, setup)
        counts = self._throws.setdefault(r.id, {})
        if player is not None:
            counts[player] = counts.get(player, 0) + 1
        return player, last, sure, counts.get(player, 1)

    def _thrower(self, r, at: float, setup):
        """(who threw, the last swing they made this round or None, whether "no swing yet" is sure).
        The player who swung within THROW_JUST_HIT_SECONDS of the throw threw it, at that swing (a
        mulligan too: taking it back doesn't undo the swing); otherwise whoever was set up over the ball
        when it was pressed (`setup`, a Hud); with neither, nobody in particular."""
        swings = [x for x in self.state.shots if x.round_id == r.id and x.impact_at is not None and x.impact_at <= at]
        last = max(swings, key=lambda x: x.impact_at, default=None)
        if last is not None and at - last.impact_at <= self.THROW_JUST_HIT_SECONDS:
            # (an unidentified hitter is nobody in particular, though the shot still set it off)
            return (None if last.player == "unknown" else last.player), last, True
        player = self._player(setup.player_text) if setup else None
        if player is None:
            return None, None, False
        mine = [x for x in swings if x.player == player]
        # "Hasn't hit a shot yet" only when the screen shows this player over their first stroke of the
        # round's first hole: a booth that joined partway hasn't seen the strokes before it.
        sure = bool(mine) or (r.seq == 1 and setup is not None and setup.shot_number == 1
                              and self._player(setup.player_text) == player)
        return player, max(mine, key=lambda x: x.impact_at, default=None), sure

    def _throw_facts(self, r, at: float, player: str | None, setup, last, sure: bool, presses: int,
                     nth: int) -> list[str]:
        who = (self._display(player) if player else None) or "The player"
        facts = [f"{who} just threw the club in frustration"
                 + (f", {presses} times in a row." if presses > 1 else ".")]
        if nth > 1:
            facts.append(f"That's {who}'s {_ORDINALS.get(nth, f'{nth}th')} club throw this round.")
        if last is None:
            if sure:
                facts.append(f"{who} hasn't hit a shot yet this round: the club went before {who} struck a single ball.")
        else:
            ago = round(at - last.impact_at)
            facts.append(f"What most likely set it off, {who}'s last shot"
                         + (f" ({ago} seconds before the throw)" if ago < 600 else "") + ": "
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
