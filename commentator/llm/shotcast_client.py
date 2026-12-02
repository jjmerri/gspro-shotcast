import asyncio
import base64
from typing import Any

from ..cloud_ai import CloudAI, Quiet, safe_response
from ..config import LLMConfig
from .base import LLMClient, LLMResult


class ShotcastClient(LLMClient):
    def __init__(self, cfg: LLMConfig, ai: CloudAI) -> None:
        super().__init__(cfg)
        self.ai = ai
        self.role = cfg.model
        self._model = cfg.model

    @property
    def model(self) -> str:
        return self._model

    async def complete_json(self, system: str, user: str, schema: dict[str, Any],
                            images: list[bytes] | None = None, cache: bool = True) -> LLMResult:
        body = {"role": self.role, "system": system, "user": user, "schema": schema, "cache": cache}
        if images and self.cfg.vision:
            body["images"] = [base64.b64encode(img).decode("ascii") for img in images]
        try:
            async with asyncio.timeout(self.cfg.timeout_seconds):
                data = await self.ai.post("line", body, chat=self.role == "chat")
        except TimeoutError:
            raise Quiet("Booth call deadline exceeded (timeout)") from None
        with safe_response():
            usage = data["usage"]
            if not isinstance(data["text"], str) or not isinstance(data["model"], str):
                raise ValueError
            if any(n is not None and type(n) is not int for n in
                   (usage.get(k) for k in ("in", "out", "cache_read", "cache_write"))):
                raise ValueError
            result = LLMResult(text=data["text"], input_tokens=usage.get("in"), output_tokens=usage.get("out"),
                               cache_read_tokens=usage.get("cache_read"), cache_write_tokens=usage.get("cache_write"),
                               latency_seconds=float(data["latency_s"]), cost_usd=float(usage["cost_usd"]))
            self._model = data["model"]
            return result
