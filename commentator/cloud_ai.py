"""A paired booth's AI session. Device credentials go only to /api; inference gets scoped tokens."""
import asyncio
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, Literal

import httpx

from . import cloud, cloud_booth
from .config import Config, LLMConfig, LLMSection, MinimapConfig, TTSConfig

log = logging.getLogger(__name__)
ROLES = ("live", "flight", "preshot", "segment", "news", "opener", "closer", "chat")
# Fallback for today's pass format (api/shotcast_booth/presets.py); explicit pass roles win.
FULL = frozenset((*ROLES, "minimap", "speak"))
PRESETS = {"full": FULL, "lite": FULL - {"minimap", "news", "preshot"}}
AUTH_PAUSED = "Booth authorization paused for 60 seconds (auth_paused)"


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
    roles = {r: BoothRole(model=r, vision=r == "preshot", timeout_seconds=(
        getattr(cfg.llm, r) or getattr(cfg, f"{r}_llm")).timeout_seconds) for r in ROLES}
    cfg.llm = LLMSection(**roles, round=roles["segment"])
    cfg.tts = BoothVoice(**cfg.tts.model_dump(exclude={"provider", "fallback", "paid"}))
    enforce_stream(cfg)
    cfg.minimap = BoothMap(**cfg.minimap.model_dump(exclude={"via", "provider"}), provider="jev")


def enforce_stream(cfg: Config) -> None:
    # The proxy owns retries before the first byte. Never hedge/replay metered speech.
    cfg.tts.stream, cfg.tts.retries, cfg.tts.stream_prebuffer_seconds = True, 0, 0.3


class Quiet(cloud.CloudError):
    """No inference for this call."""


class NoBooth(Quiet):
    pass


@contextmanager
def safe_response():
    """Malformed wire data (including validation exceptions) must not escape in diagnostics."""
    try:
        yield
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise Quiet("Invalid booth response (invalid_response)") from None
    except httpx.HTTPError:
        raise Quiet("Booth connection unavailable (unreachable)") from None


_REASONS = {
    "not_in_plan": "No booth allowance available for this account", "allowance_used": "Booth allowance used up",
    "unauthorized": "Booth authorization expired", "denied": "Booth access denied",
    "no_ticket": "Hole ticket not accepted", "cost_cap": "Booth spending limit reached",
    "rate_limited": "Booth call limit reached", "league_suspended": "League suspended",
    "not_in_preset": "Role unavailable in this preset", "invalid_request": "Booth request not accepted",
    "too_large": "Booth request too large", "ai_off": "Booth temporarily unavailable",
    "meter_unavailable": "Booth meter unavailable", "provider_error": "Booth provider unavailable",
}


def refusal_reason(code: object) -> str:
    if not isinstance(code, str) or code not in _REASONS:
        return "Booth request refused (unknown_error)"
    return f"{_REASONS[code]} ({code})"


class Refusal(Quiet):
    def __init__(self, response: httpx.Response) -> None:
        try:
            body = response.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        code = body.get("error")
        self.status = response.status_code
        self.code = code if isinstance(code, str) and code in _REASONS else f"http_{self.status}"
        self.action = body.get("action")
        try:
            delay = float(response.headers.get("Retry-After", "0"))
        except ValueError:
            delay = 0
        self.backoff = min(2, max(0.25, delay))
        if self.action == "retry" and delay > 5:
            self.action = "wait"
        if self.status == 401:
            self.action = "renew"
        super().__init__(f"{_REASONS.get(self.code, 'Booth request refused')} ({self.code})")


def _credential(data: dict, key: str) -> tuple[str, int]:
    token, life = data[key], data["expires_in"]
    if not isinstance(token, str) or not token or type(life) is not int or life <= 0:
        raise ValueError
    return token, life


Hole = tuple[str, int]


class CloudAI:
    def __init__(self, profile: cloud.Profile | None, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if profile is None or not profile.origin or not profile.connected:
            raise Quiet("Booth pairing unavailable (not_paired)")
        self.profile = profile
        self.device: cloud.Cloud | None = None
        self.http = httpx.AsyncClient(base_url=profile.origin, transport=transport, timeout=60)
        self.clock = clock
        self.token = self.ticket = ""
        self.renew_at = self.ticket_until = 0.0
        self.finish_only = False
        self.hole: Hole | None = None
        self.shot_hole: ContextVar[Hole | None] = ContextVar("shot_hole", default=None)
        self.players = self.admitted = self.refused_players = 0
        self.quiet: str | None = None
        self.stopped = False
        self.closed = False
        self.ready = False
        self.roles: frozenset[str] = frozenset()
        self.on_preset: Callable[[], None] | None = None
        self.issue: Callable[[str | None], None] = cloud_booth.set_ai_issue
        self._tasks: set[asyncio.Task] = set()
        self._admission: asyncio.Task | None = None
        self._renewal: asyncio.Task | None = None
        self.auth_failures = 0
        self.pause_until = 0.0

    def _task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(lambda t: (self._tasks.discard(t), t.cancelled() or t.exception()))
        return task

    async def close(self) -> None:
        self.closed = True
        # A cancelled caller cannot stop an already dispatched to_thread device POST.
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.http.aclose()
        if self.device:
            self.device.http.close()

    def _paired_device(self) -> cloud.Cloud:
        if self.device is None:
            self.device = cloud.Cloud(cloud.store(), expect=self.profile.bound)
        rec = self.device._mine()
        if rec.get("refused") or cloud.identity(rec) != cloud.identity(self.profile.rec):
            raise cloud.PairingChanged()
        return self.device

    async def _device(self, path: str | None = None, body: dict | None = None):
        def send():
            device = self._paired_device()
            if path:
                return device.request("GET" if path == "/api/sync" else "POST", path, body)

        if self.closed or self.stopped:
            raise Quiet("Booth pairing unavailable (not_paired)")
        try:
            r = await asyncio.shield(self._task(asyncio.to_thread(send)))
        except (cloud.NotPaired, cloud.PairingChanged):
            self.stopped = True
            self.token = self.ticket = ""
            self._silence("Booth pairing changed or removed (not_paired)")
            raise Quiet(self.quiet) from None
        except (cloud.CloudError, httpx.HTTPError, OSError, ValueError):
            raise Quiet("Booth device connection unavailable (device_unavailable)") from None
        if r is not None:
            if not r.is_success:
                raise Refusal(r)
            with safe_response():
                data = r.json()
                if not isinstance(data, dict):
                    raise ValueError
                return data

    def _preset(self, data: dict) -> None:
        roles = data.get("roles")
        if roles is None:
            allowed = PRESETS[data["preset"]]
        elif isinstance(roles, (dict, list)) and all(isinstance(role, str) for role in roles):
            allowed = FULL.intersection(roles)
        else:
            raise ValueError
        if allowed != self.roles:
            self.roles = allowed
            if self.on_preset:
                self.on_preset()

    async def sync(self) -> None:
        data = await self._device("/api/sync")
        with safe_response():
            booth = data["booth"]
            if booth is None:
                raise NoBooth("No booth allowance available for this account (not_in_plan)")
            self._preset(booth)
        self.ready = True

    def select(self, round_id: str, seq: int, players: int) -> bool:
        if self.closed or self.stopped:
            return False
        key = (round_id, seq)
        if self.hole == key:
            if players <= self.players or self.quiet:
                return False
        else:
            self.leave()
            self.hole = key
            if self.clock() < self.pause_until:
                self.issue(AUTH_PAUSED)
        self.players = players
        return True

    def leave(self) -> None:
        self.hole, self.ticket, self._admission = None, "", None
        self.players = self.admitted = self.refused_players = 0
        if not self.stopped:
            self.quiet = None
            self.issue(None)

    def _silence(self, reason: str) -> None:
        if not self.quiet:
            self.quiet = f"Shotcast booth quiet: {reason}"
            log.warning("%s", self.quiet)
            self.issue(self.quiet)

    def _check(self, hole: Hole | None) -> None:
        if self.closed or self.stopped or not self.ready:
            raise Quiet("Booth unavailable (inactive)")
        if self.hole != hole:
            raise Quiet("Booth has moved to another hole (hole_changed)")
        if self.quiet:
            raise Quiet(self.quiet)
        if self.clock() < self.pause_until:
            raise Quiet(AUTH_PAUSED)
        if self.pause_until:
            self.pause_until = 0
            self.issue(None)

    def suppressed(self, role: str) -> bool:
        return (not self.ready or self.stopped or self.closed or bool(self.quiet)
                or self.clock() < self.pause_until or (role != "chat" and self.hole is None)
                or (self.shot_hole.get() is not None and self.shot_hole.get() != self.hole)
                or (role not in self.roles and self.clock() < self.renew_at and bool(self.token)))

    def needs_admission(self) -> bool:
        return (not self.suppressed("speak") and (not self._admission or self._admission.done())
                and (not self.ticket or self.ticket_until <= self.clock()
                     or self.players > max(self.admitted, self.refused_players)))

    def _auth_failure(self, exc: Refusal) -> bool:
        if exc.status != 401 and exc.code != "denied":
            self.auth_failures = 0
            return False
        self.auth_failures += 1
        if self.auth_failures >= 2:
            self.auth_failures = 0
            self.pause_until = self.clock() + 60
            self.issue(AUTH_PAUSED)
        return True

    async def _issue(self, path: str, hole: Hole | None, body: dict | None = None) -> dict:
        for attempt in range(2):
            self._check(hole)
            try:
                result = await self._device("/api/devices/ai/" + path, body)
                self._check(hole)
                return result
            except Refusal as exc:
                self._check(hole)
                if exc.action != "retry" or attempt or (path == "holes" and exc.status < 500):
                    raise
                await asyncio.sleep(exc.backoff)
        raise AssertionError("unreachable")

    async def _buy(self, hole: Hole, players: int) -> None:
        try:
            data = await self._issue("holes", hole, {"round_id": hole[0], "seq": hole[1], "players": players})
            with safe_response():
                self.ticket, life = _credential(data, "ticket")
                self.ticket_until = self.clock() + life
            self.admitted = players
            if players >= self.refused_players:
                self.refused_players = 0
                self.issue(None)
        except Refusal as exc:
            if (self.ticket and self.clock() < self.ticket_until and self.admitted < players
                    and exc.code in ("allowance_used", "not_in_plan")):
                self.refused_players = players
                self.issue(f"Extra player not admitted; the existing hole ticket continues: {exc}")
                return
            if self._auth_failure(exc):
                raise
            if exc.status < 500 or exc.action in ("wait", "fix"):
                self._silence(str(exc))
            raise

    async def _ticket(self, hole: Hole | None, *, increase: bool = False) -> str:
        if hole is None:
            raise Quiet("No hole is in progress (no_hole)")
        while (not self.ticket or self.clock() >= self.ticket_until
               or (increase and self.players > max(self.admitted, self.refused_players))):
            self._check(hole)
            if self._admission is None or self._admission.done():
                players = self.admitted if self.refused_players >= self.players else self.players
                self._admission = self._task(self._buy(hole, players))
            await asyncio.shield(self._admission)
            self._check(hole)
        return self.ticket

    async def admit(self) -> None:
        hole = self.hole
        try:
            await self._device()
            self._check(hole)
            await self._ticket(hole, increase=True)
        except Quiet as exc:
            log.debug("Shotcast admission: %s", exc)
            if self.hole == hole and not self.quiet and not self.pause_until:
                self.issue(f"Hole admission unavailable: {exc}")

    async def _pass(self, hole: Hole | None) -> None:
        try:
            data = await self._issue("pass", hole)
        except Refusal as exc:
            if not self._auth_failure(exc) and (exc.action == "wait" or exc.code == "not_in_plan"):
                self._silence(str(exc))
            raise
        with safe_response():
            token, life = _credential(data, "pass")
            if type(data["finish_only"]) is not bool:
                raise ValueError
            self._preset(data)
            self.token = token
            self.renew_at = self.clock() + life - cloud.REFRESH_EARLY_S
            self.finish_only = data["finish_only"]

    async def _headers(self, hole: Hole | None, role: str, force_ticket: bool) -> dict[str, str]:
        self._check(hole)
        if hole is None and role != "chat":
            raise Quiet("No hole is in progress (no_hole)")
        if not self.token or self.clock() >= self.renew_at:
            if not self._renewal or self._renewal.done():
                self._renewal = self._task(self._pass(hole))
            await asyncio.shield(self._renewal)
        self._check(hole)
        if role not in self.roles:
            raise Quiet("Role unavailable in this preset (not_in_preset)")
        headers = {"X-Shotcast-AI-Pass": self.token}
        if role != "chat" or self.finish_only or force_ticket:
            headers["X-Shotcast-Hole"] = await self._ticket(hole)
        # Admission or renewal may have taken time. Recheck even cached credentials at dispatch.
        await self._device()
        self._check(hole)
        return headers

    @asynccontextmanager
    async def stream(self, path: str, body: dict, *, chat: bool = False) -> AsyncIterator[httpx.Response]:
        hole = self.shot_hole.get() or self.hole
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        content = {"Content-Type": "application/json", cloud.BODY_HASH: hashlib.sha256(raw).hexdigest()}
        role = ("chat" if chat else body.get("role", "live")) if path == "line" else (
            "minimap" if path == "vision" else "speak")
        force_ticket = retried = False
        while True:
            auth = await self._headers(hole, role, force_ticket)
            with safe_response():
                async with self.http.stream("POST", "/ai/v1/" + path, content=raw, headers=content | auth) as r:
                    if r.is_success:
                        self.auth_failures = 0
                        yield r
                        return
                    await r.aread()
                    exc = Refusal(r)
            self._check(hole)
            auth_failure = self._auth_failure(exc)
            if exc.code == "no_ticket":
                if "X-Shotcast-Hole" not in auth or self.ticket == auth["X-Shotcast-Hole"]:
                    self.ticket = ""
                if not force_ticket and hole is not None:
                    force_ticket = True
                    continue
                self._silence(str(exc))
                raise exc
            elif exc.action == "wait" and not auth_failure:
                self._silence(str(exc))
            else:
                log.warning("Shotcast AI: %s", exc)
            if exc.action == "renew" and self.token == auth["X-Shotcast-AI-Pass"]:
                self.token = ""
            if retried or exc.action not in ("renew", "retry"):
                raise exc
            retried = True
            if exc.action == "retry":
                await asyncio.sleep(exc.backoff)

    async def post(self, path: str, body: dict, *, chat: bool = False) -> dict[str, Any]:
        async with self.stream(path, body, chat=chat) as r:
            await r.aread()
            return r.json()
