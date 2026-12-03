import json

import numpy as np

from ..cloud_ai import CloudAI, Quiet, refusal_reason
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
            done = False
            async for chunk in response.aiter_bytes():
                if done:  # read to the end of the response, so the connection goes back to the pool for the next shot
                    continue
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
                            served.update(billed_chars=int(receipt["chars"]), cost_usd=float(receipt["cost_usd"]))
                        done = True
                        break
                    elif kind == "X":
                        error = json.loads(payload)
                        raise Quiet(refusal_reason(error["error"])) from None
                    else:
                        raise ValueError
            if done:
                return
        raise Quiet("Incomplete booth speech stream (incomplete_stream)")

    async def synthesize(self, text: str, voice: str, instructions: str | None = None) -> Audio:
        parts = [block async for block in self.stream(text, voice, instructions)]
        return Audio(np.concatenate(parts) if parts else np.empty(0, dtype="float32"), PCM_SAMPLE_RATE)
