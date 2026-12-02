"""Admission follows confirmed play, not a speculative roster on the setup screen."""
import asyncio

from .common import log
from .core import Engine
from .. import cloud_booth
from ..cloud_ai import CloudAI, NoBooth, Quiet, enforce_stream
from ..minimap import JevMinimap, MinimapRead
from ..round import Round
from ..speech import SpeechQueue


class PairedSpeech(SpeechQueue):
    async def _synthesize(self, line, until=None, live=False):
        ai = self.tts.ai
        if ai.suppressed("speak") or (line.text == "Warming up." and not ai.ticket):
            return False, None  # not a synthesis attempt; no usage row
        return await super()._synthesize(line, until, live)


class PairedMinimap(JevMinimap):
    def __init__(self, *args, confirmed, **kwargs):
        super().__init__(*args, **kwargs)
        self.confirmed = confirmed

    async def read(self, img, to_pin=None, tee=None):
        # Keep the pre-impact screenshot, even if the first shot isn't admitted until later.
        if await self.confirmed():
            return await super().read(img, to_pin, tee)
        return MinimapRead(threshold=self.cfg.threshold)


class PairedEngine(Engine):
    def __init__(self, *, ai: CloudAI, **kwargs):
        self.ai = ai
        self._confirmed = None
        self._first_shot = asyncio.Event()
        self._tee_opener = None
        super().__init__(**kwargs)
        ai.issue = self._ai_issue
        ai.on_preset = self._preset_changed
        self._want_air = self.cfg.commentary.enabled

    def _ai_issue(self, reason: str | None) -> None:
        cloud_booth.set_ai_issue(reason or self.commentary_unavailable)
        muted = bool(self.ai.quiet) or not self.commentary_on
        if muted and not self.speech.muted:
            self.speech.interrupt()
        self.speech.muted = muted

    def _preset_changed(self) -> None:
        self.preshot_llm.cfg.vision = "preshot" in self.ai.roles
        if "minimap" not in self.ai.roles:
            self.minimap = self._last_minimap = None
        elif self.commentary_on and self.minimap is None:
            self.minimap = self._make_minimap()

    def _make_minimap(self):
        if self.screen is not None and "minimap" in self.ai.roles:
            if why := JevMinimap.available("shotcast"):
                log.warning("Shotcast minimap unavailable: %s", why)
                return None
            from ..cloud_vision import ProxyVision

            return PairedMinimap(self.cfg.minimap, client=ProxyVision(self.ai), usage=self.usage,
                                 confirmed=self._setup_confirmed)
        return None

    def _settings_changed(self, sections, changed, old):
        enforce_stream(self.cfg)
        super()._settings_changed(sections, changed, old)

    async def _complete(self, kind, llm, *args, **kwargs) -> str:
        if self.ai.suppressed(llm.role):
            log.debug("Skipping %s: booth call is quiet", kind)
            return "{}"
        try:
            return await super()._complete(kind, llm, *args, **kwargs)
        except Quiet:
            return "{}"  # the engine's off-air response; recording and score handling continue

    def _admit(self, r: Round) -> None:
        if not self.commentary_on or r.ended or self._confirmed != (r.uuid, r.seq):
            return
        active = {g for g in r.roster if r.playing(g, r.seq)}
        people = set()
        for side in r.sides:
            here = active.intersection(side.gspro)
            if (here and len(here) == len(side.gspro) and side.players
                    and not (r.format == "alternate" and len(here) == 1)):
                people.update(side.players)
            else:
                people.update(r.roster[g] or g for g in here)
            active -= here
        people.update(r.roster[g] or g for g in active)
        if people and (self.ai.select(r.uuid, r.seq, len(people)) or self.ai.needs_admission()):
            self._bg(self.ai.admit())

    def _confirm(self, r: Round) -> None:
        if r.ended or not 1 <= r.seq <= r.holes:
            return
        self._confirmed = (r.uuid, r.seq)
        self._admit(r)
        self._first_shot.set()
        if self._tee_opener:
            args, kw = self._tee_opener
            self._tee_opener = None
            self._bg(super()._speak("opener", *args, **kw))

    def _impact_key(self, event):
        _, _, r, seq = event.impact_state[1:] if event.impact_state else self._impact_hole()
        return (r.uuid, seq) if r else None

    def _keep_buffer_frames(self, event, at):
        # Snapshot on arrival, not after a slow prior event and a queued HUD change.
        if not hasattr(event, "_booth_hole"):
            event._booth_hole = self._impact_key(event)
        super()._keep_buffer_frames(event, at)

    async def handle_shot(self, event):
        key = event._booth_hole if hasattr(event, "_booth_hole") else self._impact_key(event)
        token = self.ai.shot_hole.set(key)
        try:
            await super().handle_shot(event)
        finally:
            self.ai.shot_hole.reset(token)

    def _live_shot(self):
        # handle_shot reaches this only after GSPro, range and practice checks, before flight work.
        r = self.round
        if r and self.ai.shot_hole.get() == (r.uuid, r.seq):
            self._confirm(r)
        super()._live_shot()

    def _await_new_tee(self):
        self._first_shot.set()  # release any setup still waiting on the abandoned banner
        self._first_shot = asyncio.Event()
        self._confirmed = self._tee_opener = None
        self._last_minimap = None
        self.ai.leave()

    async def _setup_confirmed(self):
        r = self.round
        if r is None or r.ended or not self.commentary_on:
            return False
        key = self.ai.shot_hole.get() or (r.uuid, r.seq)
        if key != (r.uuid, r.seq):
            return False
        try:
            await asyncio.wait_for(self._first_shot.wait(), self.flight_llm.cfg.timeout_seconds)
        except TimeoutError:
            return False  # an abandoned setup shouldn't keep work (or shutdown) waiting for play
        if key != self.ai.hole or self.ai.quiet:
            return False
        self.ai.shot_hole.set(key)  # pin this setup task and its children, not just its first request
        return True

    async def _read_minimap(self, *args):
        r = self.round
        if r and not r.ended and self.minimap and not self.ai.quiet:
            self.ai.shot_hole.set((r.uuid, r.seq))
            return await super()._read_minimap(*args)
        return MinimapRead(threshold=self.cfg.minimap.threshold)

    async def _preshot_model(self, *args, **kwargs):
        if await self._setup_confirmed():
            return await super()._preshot_model(*args, **kwargs)
        return {}, ""

    async def _speak(self, kind, *args, **kwargs):
        if kind == "opener" and self.round and not self._confirmed:
            self._tee_opener = args, kwargs  # don't block dispatch of the shot it needs
            return
        await super()._speak(kind, *args, **kwargs)

    def _start_round(self, r):
        self._await_new_tee()
        super()._start_round(r)  # begin_round has now resolved the UUID, including a resumed round
        if self._opening_fire and any(rec.round_id == r.id and rec.hole_seq == r.seq
                                      for _, rec, _, _ in self._fire_rows.values()):
            self._confirm(r)

    def _adopt_late_shot(self, fire):
        super()._adopt_late_shot(fire)
        r = self.round
        if self._opening_fire and r and (row := self._fire_rows.get(fire)):
            if row[1].round_id == r.id and row[1].hole_seq == r.seq:
                self._confirm(r)

    def _score_hole_started(self, r):
        if self._confirmed != (r.uuid, r.seq):
            self._await_new_tee()
        super()._score_hole_started(r)

    async def _correct_hole(self, event):
        before = self.round.seq if self.round else None
        await super()._correct_hole(event)
        if self.round and self.round.seq != before:
            self._await_new_tee()

    def _players_changed(self, r):
        super()._players_changed(r)
        if self.round is r:
            self._admit(r)

    def set_commentary(self, on: bool) -> None:
        self._want_air = on
        super().set_commentary(on)
        if self.round and on:
            self._admit(self.round)
            if self.ai.quiet:
                self.speech.muted = True

    async def _handle_round_end(self, event):
        r = self.round
        try:
            await super()._handle_round_end(event)
        finally:
            if r and r.ended and self.round is r:
                if self.speech.is_idle():
                    self.ai.leave()
                else:
                    self._bg(self._finish_voice(r))

    async def _finish_voice(self, r: Round) -> None:
        # The closer's voice is queued. Don't hold up recording the next round while it plays.
        await self._drain_speech(timeout=30)
        if self.round is r:
            self.ai.leave()

    async def _prepare_speculative_round(self, *args, **kwargs) -> None:
        # The tee-time opener uses the confirmed round's ticket. A setup can still be abandoned.
        return

    async def _connect_booth(self, sleep=asyncio.sleep):
        delay = 1
        while not self.ai.stopped:
            try:
                await self.ai.sync()
            except Quiet as exc:
                reason = str(exc)
                self.commentary_unavailable = reason
                self._ai_issue(reason)
                if self.cfg.health.enabled:
                    self.health.raise_issue("commentary.unavailable", "warn", reason + ". Recording only.")
                if self.ai.stopped:
                    return
                await sleep(300 if isinstance(exc, NoBooth) else delay)
                delay = min(delay * 2, 300)
            else:
                self.commentary_unavailable = None
                self.health.clear("commentary.unavailable", why="Booth allowance available")
                self._ai_issue(None)
                self.set_commentary(self._want_air)
                return

    async def run(self) -> None:
        sync = asyncio.create_task(self._connect_booth(), name="booth-sync")
        try:
            await super().run()
        finally:
            sync.cancel()
            await asyncio.gather(sync, return_exceptions=True)
            await self.ai.close()
