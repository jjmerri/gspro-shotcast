"""Admission follows confirmed play, not a speculative roster on the setup screen."""
import asyncio
import sys
from contextvars import ContextVar

from .common import log
from .core import Engine
from .. import cloud_booth
from ..cloud_ai import AdmissionRefused, CloudAI, NoBooth, Quiet, QuietHole, enforce_stream, refusal_reason
from ..minimap import JevMinimap
from ..prompt_log import PromptLog
from ..round import Round
from ..speech import SpeechQueue


class PairedSpeech(SpeechQueue):
    async def _synthesize(self, line, until=None, live=False):
        ai = self.tts.ai
        if ai.suppressed("speak") or (line.text == "Warming up." and (not ai.ticket or ai.clock() >= ai.ticket_until)):
            return False, None  # not a synthesis attempt; no usage row
        return await super()._synthesize(line, until, live)


class PairedPromptLog(PromptLog):
    """Several prompts may have awaited the same refused device POST. Record it once."""
    def record(self, *args, **kwargs):
        if kwargs.get("outcome") == "failed":
            exc = sys.exception()  # _complete records failed prompts inside its exception handler
            if isinstance(exc, QuietHole) or (isinstance(exc, AdmissionRefused) and exc.recorded):
                return
            if isinstance(exc, AdmissionRefused):
                exc.recorded = True
        super().record(*args, **kwargs)


class PairedEngine(Engine):
    def __init__(self, *, ai: CloudAI, cfg, **kwargs):
        self.ai = ai
        self._confirmed = None
        self._round_started = asyncio.Event()
        self._impact = ContextVar("arrival_hole", default=None)
        self._want_air = cfg.commentary.enabled
        # Initialize off-air, not failed. Once sync answers, use the live (web-updatable) config.
        super().__init__(cfg=cfg.model_copy(update={"commentary": cfg.commentary.model_copy(update={"enabled": False})}),
                         **kwargs)
        self.cfg = cfg
        self.prompt_log = PairedPromptLog(cfg.log_dir)
        ai.issue = self._ai_issue
        ai.on_preset = self._preset_changed

    def _ai_issue(self, reason: str | None) -> None:
        cloud_booth.set_ai_issue(reason or self.commentary_unavailable)
        muted = bool(self.ai.quiet) or self.ai.suspended.is_set() or not self.commentary_on
        if muted and not self.speech.muted:
            self.speech.interrupt()
        self.speech.muted = muted

    def _preset_changed(self) -> None:
        self.preshot_llm.cfg.vision = "preshot" in self.ai.roles
        if "minimap" not in self.ai.roles:
            self.minimap = self._last_minimap = None
            self._minimap_tried = False
        elif self.commentary_on and self.minimap is None:
            self.minimap = self._make_minimap()
        elif not self.commentary_on:
            self._minimap_tried = False

    def _make_minimap(self):
        if self.screen is not None and "minimap" in self.ai.roles:
            if why := JevMinimap.available("shotcast"):
                log.warning("Shotcast minimap unavailable: %s", why)
                return None
            from ..cloud_vision import ProxyVision

            return JevMinimap(self.cfg.minimap, client=ProxyVision(self.ai), usage=self.usage)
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

    def _impact_key(self, event):
        _, _, r, seq = event.impact_state[1:] if event.impact_state else self._impact_hole()
        return (r.uuid, seq) if r else None

    def _keep_buffer_frames(self, event, at):
        # Snapshot on arrival, not after a slow prior event and a queued HUD change.
        if getattr(event, "_booth_hole", None) is None and (key := self._impact_key(event)):
            event._booth_hole = key
        super()._keep_buffer_frames(event, at)

    async def handle_shot(self, event):
        key = event._booth_hole if hasattr(event, "_booth_hole") else self._impact_key(event)
        token = self._impact.set(key)
        try:
            await super().handle_shot(event)
        finally:
            self._impact.reset(token)

    def _replay_facts(self, player, rec):
        # This is the first reaction step after the durable shot and GSPro's mulligan corrections.
        r = self.round
        if (r and not rec.mulligan and rec.shot_id is not None and (rec.round_id, rec.hole_seq) == (r.id, r.seq)
                and self._impact.get() in (None, (r.uuid, r.seq))):
            self._confirm(r)
        return super()._replay_facts(player, rec)

    async def _opening_tee(self):
        if self.round is None or self.round.ended:
            try:
                await asyncio.wait_for(self._round_started.wait(), self.flight_llm.cfg.timeout_seconds)
            except TimeoutError:
                raise Quiet("Opening tee was not confirmed (no_round)") from None

    async def _read_minimap(self, *args):
        await self._opening_tee()
        if not self.minimap or self.ai.suppressed("minimap"):
            raise Quiet("Minimap unavailable (quiet)")
        return await super()._read_minimap(*args)

    async def _preshot_model(self, *args, **kwargs):
        try:
            await self._opening_tee()
        except Quiet:
            return {}, ""
        return await super()._preshot_model(*args, **kwargs)

    def _start_round(self, r):
        self._confirmed = self._last_minimap = None
        self.ai.leave()
        super()._start_round(r)  # begin_round has now resolved the UUID, including a resumed round
        adopted = self._opening_fire and any(
            rec.round_id == r.id and rec.hole_seq == r.seq and rec.shot_id and not rec.mulligan
            for _, rec, _, _ in self._fire_rows.values())
        if (r.seq == 1 or adopted) and not self._practice and not self._on_range():
            self._confirm(r)
        self._round_started.set()
        self._round_started = asyncio.Event()

    def _players_changed(self, r):
        super()._players_changed(r)
        if self.round is r:
            self._admit(r)

    def set_commentary(self, on: bool) -> None:
        self._want_air = on
        if not self.ai.ready:
            return
        super().set_commentary(on)
        if self.round and on:
            self._admit(self.round)
            if self.ai.quiet or self.ai.suspended.is_set():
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
        await self._drain_speech()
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
                reason = refusal_reason("league_suspended") if self.ai.suspended.is_set() else str(exc)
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

    async def _monitor_booth(self):
        while not self.ai.stopped:
            await self._connect_booth()
            if self.ai.stopped:
                return
            await self.ai.suspended.wait()
            await asyncio.sleep(300)

    async def run(self) -> None:
        log.info("Checking booth allowance; recording while Shotcast Cloud answers")
        sync = asyncio.create_task(self._monitor_booth(), name="booth-sync")
        try:
            await super().run()
        finally:
            sync.cancel()
            await asyncio.gather(sync, return_exceptions=True)
            await self.ai.close()
