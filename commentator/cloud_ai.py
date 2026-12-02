"""A paired booth's AI session. Device credentials go only to /api; inference gets scoped tokens."""
import asyncio
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from . import cloud, cloud_booth
from .config import Config, LLMConfig, LLMSection, MinimapConfig, TTSConfig

log = logging.getLogger(__name__)
ROLES = ("live", "flight", "preshot", "segment", "news", "opener", "closer", "chat")


# Runtime-only config: "shotcast" is not a self-hosted YAML or Settings choice.
class BoothRole(LLMConfig):
    provider: Literal["shotcast"] = "shotcast"


class BoothVoice(TTSConfig):
    provider: Literal["shotcast"] = "shotcast"

    def voices_for(self, provider: str) -> dict[str, str]:
        return self.google_voices

    def voice_for(self, provider: str, speaker: str, language: str = "en") -> tuple[str, str | None]:
        return super().voice_for("google", speaker, language)


class BoothMap(MinimapConfig):
    via: Literal["shotcast"] = "shotcast"


def configure(cfg: Config) -> None:
    roles = {r: BoothRole(model=r, vision=r == "preshot") for r in ROLES}
    cfg.llm = LLMSection(**roles, round=roles["segment"])
    cfg.tts = BoothVoice(**cfg.tts.model_dump(exclude={"provider", "fallback", "paid"}))
    enforce_stream(cfg)
    cfg.minimap = BoothMap(**cfg.minimap.model_dump(exclude={"via", "provider"}), provider="jev")


def enforce_stream(cfg: Config) -> None:
    # The proxy owns retries before the first byte. Never hedge/replay metered speech.
    cfg.tts.stream, cfg.tts.retries, cfg.tts.stream_prebuffer_seconds = True, 0, 0.0


class Quiet(cloud.CloudError):
    """No inference for this call."""


class Refusal(Quiet):
    def __init__(self, response: httpx.Response) -> None:
        body = response.json()
        self.code, self.action = body["error"], body["action"]
        retry_after = response.headers.get("Retry-After", "")
        self.backoff = max(0.25, int(retry_after)) if retry_after.isdecimal() else 0.25
        if response.status_code == 401 and self.code == "unauthorized":
            self.action = "renew"
        super().__init__(f"{body['message']} ({self.code})")


@dataclass(frozen=True)
class Hole:
    round_id: str
    seq: int
    players: int


class CloudAI:
    def __init__(self, device: cloud.Cloud, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.device = device
        self.http = httpx.AsyncClient(base_url=device.bound[0], transport=transport, timeout=60)
        self.clock = clock
        self.lock = asyncio.Lock()
        self.token = self.ticket = ""
        self.renew_at = self.ticket_until = 0.0
        self.finish_only = False
        self.hole: Hole | None = None
        self.quiet: str | None = None
        self.issue: Callable[[str | None], None] = cloud_booth.set_ai_issue

    @classmethod
    def open(cls, prof: cloud.Profile | None) -> "CloudAI":
        if prof is None or not prof.origin or not prof.connected:
            raise Quiet((prof.problem if prof else None) or "No connected Shotcast Cloud pairing")
        device = cloud.Cloud(cloud.store(), expect=prof.bound)
        try:
            response = device.request("GET", "/api/sync")
            response.raise_for_status()
            booth = response.json()["booth"]
            if booth is None:
                raise Quiet("No booth allowance available for this account")
            if not isinstance(booth, dict):
                raise Quiet("Invalid booth allowance in Shotcast Cloud sync")
            return cls(device)
        except Exception:
            device.http.close()
            raise

    async def close(self) -> None:
        await self.http.aclose()
        self.device.http.close()

    def select(self, round_id: str, seq: int, players: int) -> bool:
        """Invalidate the old admission synchronously, before any work for the new hole is queued."""
        old = self.hole
        if old and (old.round_id, old.seq) == (round_id, seq):
            if players <= old.players or self.quiet:
                return False
        else:
            self.quiet = None
        self.hole = Hole(round_id, seq, players)
        self.ticket = ""
        return True

    def leave(self) -> None:
        self.hole, self.ticket, self.quiet = None, "", None

    def _check(self, hole: Hole | None) -> None:
        if self.hole is not hole:
            raise Quiet("The booth has moved to another hole")
        if self.quiet:
            raise Quiet(self.quiet)

    def _refused(self, exc: Refusal, hole: Hole | None) -> None:
        log.warning("Shotcast AI: %s (%s)", exc, exc.action)
        if self.hole is hole and (exc.action == "wait" or exc.code in ("not_in_plan", "allowance_used")):
            self.quiet = f"Shotcast booth quiet: {exc}"
            self.issue(self.quiet)

    async def _issue(self, path: str, hole: Hole | None, body: dict | None = None) -> dict:
        for attempt in range(2):
            self._check(hole)
            r = await asyncio.to_thread(self.device.request, "POST", "/api/devices/ai/" + path, body)
            self._check(hole)
            if r.is_success:
                return r.json()
            exc = Refusal(r)
            self._refused(exc, hole)
            if attempt or exc.action != "retry":
                raise exc
            await asyncio.sleep(exc.backoff)
        raise AssertionError("unreachable")

    async def _ticket(self, hole: Hole | None) -> str:
        if hole is None:
            raise Quiet("No hole is in progress")
        if not self.ticket or self.clock() >= self.ticket_until:
            data = await self._issue("holes", hole, {"round_id": hole.round_id, "seq": hole.seq, "players": hole.players})
            self.ticket, self.ticket_until = data["ticket"], self.clock() + data["expires_in"]
            self.issue(None)
        return self.ticket

    async def admit(self) -> None:
        hole = self.hole
        try:
            async with self.lock:
                self._check(hole)
                await self._ticket(hole)
        except (cloud.CloudError, httpx.HTTPError, ValueError, KeyError) as e:
            if self.hole is hole:
                log.warning("Shotcast booth couldn't admit this hole: %s", e)
                self.issue(f"Shotcast booth quiet: {e}")

    async def _headers(self, hole: Hole | None, chat: bool) -> dict[str, str]:
        async with self.lock:
            self._check(hole)
            headers = {}
            if not chat:
                headers["X-Shotcast-Hole"] = await self._ticket(hole)
            if not self.token or self.clock() >= self.renew_at:
                data = await self._issue("pass", hole)
                self.token = data["pass"]
                self.renew_at = self.clock() + data["expires_in"] - cloud.REFRESH_EARLY_S
                self.finish_only = data["finish_only"]
            if chat and self.finish_only:
                headers["X-Shotcast-Hole"] = await self._ticket(hole)
            return {**headers, "X-Shotcast-AI-Pass": self.token}

    @asynccontextmanager
    async def stream(self, path: str, body: dict, *, chat: bool = False) -> AsyncIterator[httpx.Response]:
        hole = self.hole
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        content = {"Content-Type": "application/json", cloud.BODY_HASH: hashlib.sha256(raw).hexdigest()}
        for attempt in range(2):
            auth = await self._headers(hole, chat)
            async with self.http.stream("POST", "/ai/v1/" + path, content=raw, headers=content | auth) as r:
                if r.is_success:
                    yield r
                    return
                await r.aread()
                exc = Refusal(r)
            self._refused(exc, hole)
            if exc.action == "renew" and self.token == auth["X-Shotcast-AI-Pass"]:
                self.token = ""
            if attempt or exc.action not in ("renew", "retry"):
                raise exc
            if exc.action == "retry":
                await asyncio.sleep(exc.backoff)

    async def post(self, path: str, body: dict, *, chat: bool = False) -> dict[str, Any]:
        async with self.stream(path, body, chat=chat) as r:
            await r.aread()
            return r.json()
