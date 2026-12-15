from .base import TTS, Audio


class ConsoleTTS(TTS):
    """No audio. Lines are printed by the speech queue; useful for testing anywhere."""

    async def synthesize(self, text: str, voice: str, instructions: str | None = None) -> Audio | None:
        return None


class NoVoiceTTS(ConsoleTTS):
    """A voice that couldn't be set up (a canned booth's, with no key): every line it's asked for fails, so
    a stock line is dropped rather than aired as silence; a pack's clips play as recorded."""

    def __init__(self, reason: str = "no voice"):
        self.reason = reason

    async def synthesize(self, text: str, voice: str, instructions: str | None = None) -> Audio | None:
        raise RuntimeError(f"the voice is off ({self.reason})")
