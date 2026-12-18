import base64
import json
import os
import time
from typing import Any

import httpx

from ..config import LLMConfig
from .base import LLMClient, LLMResult
from .schema import MAX_UNION_PARAMS, _fit_unions, _union_count

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"


def _first_json(text: str) -> str:
    """OpenAI models behind OpenRouter often run on past a valid strict-schema reply (stray tokens, a
    second "corrected" copy); keep just the first JSON value so callers' json.loads still parses it."""
    stripped = text.strip()
    if not stripped.startswith(("{", "[")):
        return text
    try:
        _, end = json.JSONDecoder().raw_decode(stripped)
    except json.JSONDecodeError:
        return text
    return stripped[:end]


class OpenRouterClient(LLMClient):
    """Any model OpenRouter serves (OPENROUTER_API_KEY), over its OpenAI-style chat completions with
    strict JSON-schema output. `model` is OpenRouter's "vendor/model" id (e.g. openai/gpt-6-luna,
    anthropic/claude-haiku-5.5); `openrouter` is passed as its `provider` routing object (which hosts
    to try, fallbacks, require_parameters)."""

    def __init__(self, cfg: LLMConfig) -> None:
        super().__init__(cfg)
        key = os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise RuntimeError("OPENROUTER_API_KEY is not set")
        self._http = httpx.AsyncClient(
            base_url=cfg.base_url or DEFAULT_BASE_URL,
            headers={"Authorization": f"Bearer {key}", "X-Title": "RoundLocker"},
            timeout=cfg.timeout_seconds,
        )

    @property
    def _vendor(self) -> str:
        return self.cfg.model.split("/", 1)[0]

    async def complete_json(
        self, system: str, user: str, schema: dict[str, Any], images: list[bytes] | None = None,
        cache: bool = True,
    ) -> LLMResult:
        if images and self.cfg.vision:
            content: Any = [{"type": "text", "text": user}]
            for img in images:
                content.append({
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(img).decode()},
                })
        else:
            content = user

        system_block: dict[str, Any] = {"type": "text", "text": system}
        body: dict[str, Any] = {"model": self.cfg.model, "max_tokens": self.cfg.max_tokens}
        if self._vendor == "anthropic":
            # Claude caches only what's marked; the personas + league context repeat every shot.
            if cache:
                system_block["cache_control"] = {"type": "ephemeral"}
            if _union_count(schema) > MAX_UNION_PARAMS:
                schema = _fit_unions(schema)
        elif self._vendor == "openai" and not cache:
            # OpenAI caches automatically and newer models bill the write; a rarely reused prompt skips it.
            body["prompt_cache_options"] = {"mode": "explicit"}
        body["messages"] = [
            {"role": "system", "content": [system_block]},
            {"role": "user", "content": content},
        ]
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "commentary", "strict": True, "schema": schema},
        }
        # No temperature, as with the direct OpenAI and Anthropic clients (reasoning models reject one).
        if self.cfg.effort:
            body["reasoning"] = {"effort": self.cfg.effort, "exclude": True}
        if self.cfg.service_tier:
            body["service_tier"] = self.cfg.service_tier
        if self.cfg.openrouter:
            body["provider"] = self.cfg.openrouter

        started = time.perf_counter()
        resp = await self._http.post("/chat/completions", json=body)
        latency = time.perf_counter() - started
        resp.raise_for_status()
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"OpenRouter: {str(data['error'])[:300]}")

        choice = (data.get("choices") or [{}])[0]
        finish = choice.get("finish_reason")
        message = choice.get("message") or {}
        # As with OpenAI: a refusal, a filter block or a reply cut off at the token cap is silence.
        text = ""
        if finish not in ("content_filter", "length") and not message.get("refusal"):
            text = _first_json(message.get("content") or "")

        usage = data.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        cost = usage.get("cost")
        upstream = (usage.get("cost_details") or {}).get("upstream_inference_cost")
        if usage.get("is_byok") and isinstance(upstream, (int, float)):
            # With the user's own provider key, OpenRouter's `cost` is only its fee; the provider bills the rest.
            cost = (cost if isinstance(cost, (int, float)) else 0) + upstream
        return LLMResult(
            text=text,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            cache_read_tokens=details.get("cached_tokens"),
            cache_write_tokens=details.get("cache_write_tokens"),
            latency_seconds=latency,
            cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
        )
