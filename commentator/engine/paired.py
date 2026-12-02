"""Admission follows confirmed play, not a speculative roster on the setup screen."""
from .common import log
from .core import Engine
from .. import cloud_booth
from ..cloud_ai import CloudAI, Quiet, enforce_stream
from ..minimap import JevMinimap
from ..round import Round


class PairedEngine(Engine):
    def __init__(self, *, ai: CloudAI, **kwargs):
        self.ai = ai
        super().__init__(**kwargs)
        ai.issue = self._ai_issue

    def _ai_issue(self, reason: str | None) -> None:
        cloud_booth.set_ai_issue(reason)
        if reason and not self.speech.muted:
            self.speech.interrupt()
        self.speech.muted = bool(reason) or not self.commentary_on

    def _make_minimap(self):
        if self.screen is not None:
            if why := JevMinimap.available("shotcast"):
                log.warning("Shotcast minimap unavailable: %s", why)
                return None
            from ..cloud_vision import ProxyVision

            return JevMinimap(self.cfg.minimap, client=ProxyVision(self.ai), usage=self.usage)
        return None

    def _settings_changed(self, sections, changed, old):
        enforce_stream(self.cfg)
        super()._settings_changed(sections, changed, old)

    async def _complete(self, *args, **kwargs) -> str:
        try:
            return await super()._complete(*args, **kwargs)
        except Quiet:
            return "{}"  # the engine's off-air response; recording and score handling continue

    def _admit(self, r: Round) -> None:
        if self.commentary_on and not r.ended and 1 <= r.seq <= r.holes:
            players = sum(r.playing(name, r.seq) for name in r.roster)
            if self.ai.select(r.uuid, r.seq, players):
                self._bg(self.ai.admit())

    def _start_round(self, r):
        super()._start_round(r)  # begin_round has now resolved the UUID, including a resumed round
        self._admit(r)

    def _score_hole_started(self, r):
        self._admit(r)
        super()._score_hole_started(r)

    def _extend_round(self, r):
        super()._extend_round(r)
        self._admit(r)

    async def _correct_hole(self, event):
        await super()._correct_hole(event)
        if self.round:
            self._admit(self.round)

    def _players_changed(self, r):
        super()._players_changed(r)
        if self.round is r:
            self._admit(r)

    def set_commentary(self, on: bool) -> None:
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

    async def run(self) -> None:
        try:
            await super().run()
        finally:
            await self.ai.close()
