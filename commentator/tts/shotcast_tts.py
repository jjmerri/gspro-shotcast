import json

import numpy as np

from ..cloud_ai import CloudAI
from ..config import TTSConfig
from .base import Audio, TTS
from .google_tts import PCM_SAMPLE_RATE, _pcm


class ShotcastTTS(TTS):
    remote = concurrent = True
    stream_sample_rate = PCM_SAMPLE_RATE

    def __init__(self, cfg: TTSConfig, ai: CloudAI) -> None:
        self.cfg, self.ai = cfg, ai

    async def stream(self, text: str, voice: str, instructions: str | None = None, *, served: dict | None = None):
        body = {"text": text, "voice": voice, "rate": self.cfg.google_speaking_rate}
        async with self.ai.stream("speak", body) as response:
            buf = bytearray()
            carry = b""
            async for chunk in response.aiter_bytes():
                buf.extend(chunk)
                while len(buf) >= 5:
                    end = 5 + int.from_bytes(buf[1:5], "big")
                    if len(buf) < end:
                        break
                    kind, payload = chr(buf[0]), bytes(buf[5:end])
                    del buf[:end]
                    if kind == "A":
                        pcm = carry + payload
                        whole = len(pcm) // 2 * 2
                        carry = pcm[whole:]
                        if whole:
                            yield _pcm(pcm[:whole])
                    elif kind == "E":
                        if carry:
                            raise ValueError("Incomplete Shotcast PCM sample")
                        receipt = json.loads(payload)
                        if served is not None:
                            served.update(billed_chars=receipt["chars"], cost_usd=receipt["cost_usd"])
                        return
                    elif kind == "X":
                        error = json.loads(payload)
                        raise RuntimeError(f"Shotcast speech: {error['message']} ({error['error']})")
                    else:
                        raise ValueError(f"Unknown Shotcast speech frame {kind!r}")
        raise ValueError("Shotcast speech stream ended without a terminal frame")

    async def synthesize(self, text: str, voice: str, instructions: str | None = None) -> Audio:
        parts = [block async for block in self.stream(text, voice, instructions)]
        return Audio(np.concatenate(parts) if parts else np.empty(0, dtype="float32"), PCM_SAMPLE_RATE)
