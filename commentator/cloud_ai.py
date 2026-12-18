"""A paired booth's AI session. Device credentials go only to /api; inference gets scoped tokens."""
import asyncio
import base64
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, contextmanager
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
# Keep the PC's connection to the booth proxy open between shots, so the first call of a shot skips a fresh TLS
# handshake. CloudFront reused an idle viewer connection after 150 s when measured; 60 s stays well under that.
# httpx's default caps (100 connections, 20 idle) are kept.
KEEPALIVE_S = 60
# The cloud sends this exact message with not_in_plan when a free taste needs hardware IDs.
_TASTE_UPDATE = "Update RoundLocker to use the free taste"
_OLD_TASTE_UPDATE = "Update Shotcast to use the free taste"   # (the cloud's wording from before the rename)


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
    roles = {}
    for r in ROLES:
        timeout = (getattr(cfg.llm, r) or getattr(cfg, f"{r}_llm")).timeout_seconds
        roles[r] = BoothRole(model=r, vision=r == "preshot",
                             timeout_seconds=max(50, timeout) if r in ("opener", "closer", "news") else timeout)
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


class AdmissionRefused(Quiet):
    """All waiters receive the same exception from one admission task."""
    recorded = False


class QuietHole(Quiet):
    """No request was made: a previous refusal silenced the hole."""


class _AdmissionChanged(Exception):
    """Re-evaluate the ticket loop instead of dispatching a stale purchase."""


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
        if self.code == "rate_limited" and "Retry-After" in response.headers:
            self.action = "wait" if delay > 60 else "drop"
        if self.status == 401:
            self.action = "renew"
        reason = _REASONS.get(self.code, "Booth request refused")
        if self.code == "not_in_plan" and body.get("message") in (_TASTE_UPDATE, _OLD_TASTE_UPDATE):
            reason = _TASTE_UPDATE  # Don't echo arbitrary response text into the tray or logs.
        super().__init__(f"{reason} ({self.code})")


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
        self.http = httpx.AsyncClient(base_url=profile.origin, transport=transport, timeout=60,
                                      limits=httpx.Limits(max_connections=100, max_keepalive_connections=20,
                                                          keepalive_expiry=KEEPALIVE_S))
        self.clock = clock
        self.token = self.ticket = ""
        self.renew_at = self.ticket_until = 0.0
        self.finish_only = False
        self.hole: Hole | None = None
        self.in_play: Callable[[Hole], bool] = lambda hole: self.hole == hole
        self.players = self.admitted = self.refused_players = 0
        self.quiet: str | None = None
        self._carried_quiet = False  # quiet only because the hole had left play (cleared if it comes back)
        self.stopped = False
        self.closed = False
        self.ready = False
        self.account_roles: frozenset[str] = frozenset()
        self.ticket_roles: frozenset[str] | None = None
        self.preset_roles = PRESETS.copy()
        self.on_preset: Callable[[], None] | None = None
        self.on_admitted: Callable[[Hole], None] | None = None
        self.issue: Callable[[str | None], None] = cloud_booth.set_ai_issue
        self._tasks: set[asyncio.Task] = set()
        self._admission: asyncio.Task | None = None
        self._renewal: asyncio.Task | None = None
        self.auth_failures = 0
        self.pause_until = 0.0
        self.pause_reason = AUTH_PAUSED
        self.suspended = asyncio.Event()
        self._pairing_revision = -1
        self._pairing_until = 0.0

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

    async def _device(self, path: str | None = None, body: dict | None = None, *,
                      before_send: Callable[[], None] | None = None):
        def send():
            device = self._paired_device()
            if path:
                payload = body
                if path in ("/api/devices/ai/pass", "/api/devices/ai/holes") and (hardware := cloud.hardware_ids()):
                    payload = {**(body or {}), "hardware": hardware}
                return device.request("GET" if path == "/api/sync" else "POST", path, payload, before_send=before_send)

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

    async def _check_pairing(self) -> None:
        # Notice in-process unpair immediately, external changes within three seconds.
        revision = cloud.TokenStore.revision
        if revision != self._pairing_revision or self.clock() >= self._pairing_until:
            await self._device()
            self._pairing_revision, self._pairing_until = revision, self.clock() + 3

    @property
    def roles(self) -> frozenset[str]:
        return self.ticket_roles if self.ticket_roles is not None else self.account_roles

    def _preset(self, data: dict) -> None:
        before = self.roles
        preset = data["preset"]
        roles = data.get("roles")
        if roles is None:
            allowed = self.preset_roles[preset]
        elif isinstance(roles, (dict, list)) and all(isinstance(role, str) for role in roles):
            allowed = FULL.intersection(roles)
        else:
            raise ValueError
        self.preset_roles[preset] = self.account_roles = allowed
        if before != self.roles and self.on_preset:
            self.on_preset()

    async def sync(self) -> None:
        data = await self._device("/api/sync")
        with safe_response():
            booth = data["booth"]
            if booth is None:
                raise NoBooth("No booth allowance available for this account (not_in_plan)")
            self._preset(booth)
        self.ready = True
        if self.suspended.is_set():
            self.suspended.clear()
            self.issue(self.quiet)

    def select(self, round_id: str, seq: int, players: int) -> bool:
        if self.closed or self.stopped:
            return False
        key = (round_id, seq)
        if self.hole == key:
            if players == self.players:
                return False
            self.players = players
            if 0 < players < self.refused_players:
                self.refused_players = 0
                self.quiet = None
                self.issue(None)
            return not self.quiet and self._charge_players() > self.admitted
        self._reset_hole(key)
        self.players = players
        return True

    def leave(self) -> None:
        self._reset_hole(None)

    def _reset_hole(self, key: Hole | None) -> None:
        before = self.roles
        self.hole, self.ticket, self._admission = key, "", None
        self.ticket_roles = None
        self.players = self.admitted = self.refused_players = 0
        self._carried_quiet = False
        if not self.stopped:
            self.quiet = None
            if not self.suspended.is_set() and self.clock() >= self.pause_until:
                self.issue(None)
        if before != self.roles and self.on_preset:
            self.on_preset()

    def _silence(self, reason: str, *, refused_players: int = 0) -> None:
        if not self.quiet:
            self.refused_players = refused_players
            self.quiet = f"RoundLocker booth quiet: {reason}"
            log.warning("%s", self.quiet)
            self.issue(self.quiet)

    def _check_session(self) -> None:
        if self.closed or self.stopped or not self.ready:
            raise Quiet("Booth unavailable (inactive)")
        if self.suspended.is_set():
            raise Quiet(refusal_reason("league_suspended"))
        if self.clock() < self.pause_until:
            raise Quiet(self.pause_reason)
        if self.pause_until:
            self.pause_until = 0
            self.issue(self.quiet)

    def _check_carried(self) -> None:
        if self._carried_quiet and self.hole and self.in_play(self.hole):
            # The same hole is in play again (a banner misread corrected, a failed close): speak again.
            self._carried_quiet, self.quiet = False, None
            self.issue(None)
            return
        if (self.hole and not self.quiet and not self.in_play(self.hole)
                and (self._admission is None or self._admission.done())
                and (not self.ticket or self.clock() >= self.ticket_until)):
            self._silence("Previous hole ticket unavailable; waiting for confirmed play (carried_ticket)")
            self._carried_quiet = True

    def _check(self, hole: Hole | None) -> None:
        self._check_session()
        if self.hole != hole:
            raise Quiet("Booth has moved to another hole (hole_changed)")
        self._check_carried()
        if self.quiet:
            raise QuietHole(self.quiet)

    def suppressed(self, role: str) -> bool:
        if not self.suspended.is_set() and self.clock() >= self.pause_until:
            self._check_carried()
        return (not self.ready or self.stopped or self.closed or bool(self.quiet)
                or self.clock() < self.pause_until or (role != "chat" and self.hole is None)
                or self.suspended.is_set() or role not in self.roles)

    def needs_admission(self) -> bool:
        return (not self.suppressed("speak") and (not self._admission or self._admission.done())
                and (not self.ticket or self.ticket_until <= self.clock()
                     or self._charge_players() > self.admitted))

    def _charge_players(self) -> int:
        # A refused increase didn't buy places. An expired ticket doesn't set the next hour's floor.
        if self.admitted and self.refused_players and self.players >= self.refused_players:
            return self.admitted
        return self.players

    def _auth_failure(self, exc: Refusal) -> bool:
        if exc.status != 401 and exc.code != "denied":
            self.auth_failures = 0
            return False
        self.auth_failures += 1
        if self.auth_failures >= 2:
            self.auth_failures = 0
            self.pause_until = self.clock() + 60
            self.pause_reason = AUTH_PAUSED
            self.issue(AUTH_PAUSED)
        return True

    def _service_off(self) -> None:
        if self.clock() >= self.pause_until:
            self.pause_until = self.clock() + 60
            self.pause_reason = "Booth temporarily unavailable for 60 seconds (ai_off)"
            self.issue(self.pause_reason)

    async def _issue(self, path: str, hole: Hole | None, body: dict | None = None, *,
                     before_send: Callable[[], None] | None = None) -> dict:
        def check():
            if path == "pass":  # a pass belongs to the device, not the initiating caller's hole
                self._check_session()
            else:
                self._check(hole)

        for attempt in range(2):
            check()
            try:
                result = await self._device("/api/devices/ai/" + path, body, before_send=before_send)
                check()
                return result
            except Refusal as exc:
                if exc.code == "league_suspended" and not self.closed and not self.stopped:
                    if not self.suspended.is_set():
                        self.suspended.set()
                        self.issue(str(exc))
                    raise
                if exc.code == "ai_off":
                    self._check_session()
                    self._service_off()
                    raise
                check()
                if exc.action != "retry" or attempt or (path == "holes" and exc.status < 500):
                    raise
                await asyncio.sleep(exc.backoff)
        raise AssertionError("unreachable")

    async def _buy(self, hole: Hole) -> None:
        players = self._charge_players()

        def purchase_still_current():
            # Runs in the device worker, AFTER any token refresh, including on a 401 replay.
            if (self.closed or self.stopped or self.hole != hole or not self.in_play(hole)
                    or players != self._charge_players() or self.quiet or self.suspended.is_set()
                    or self.clock() < self.pause_until):
                raise _AdmissionChanged

        try:
            data = await self._issue("holes", hole, {"round_id": hole[0], "seq": hole[1], "players": players},
                                     before_send=purchase_still_current)
            with safe_response():
                ticket, life = _credential(data, "ticket")
                # The signed ticket carries the admitted preset/count, even for an existing
                # admission resumed under a different account preset. The proxy verifies its MAC.
                version, _, payload, _ = ticket.split(".")
                if version != "ap1":
                    raise ValueError
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                roles = self.preset_roles[claims["p"]]
                count = claims["players"]
                if type(count) is not int or count < players:
                    raise ValueError
                before = self.roles
                self.ticket, self.ticket_roles, self.admitted = ticket, roles, count
                self.ticket_until = self.clock() + life
            if before != roles and self.on_preset:
                self.on_preset()
            if players >= self.refused_players:
                self.refused_players = 0
                self.issue(None)
            if self.on_admitted:
                self.on_admitted(hole)
        except _AdmissionChanged:
            return
        except Refusal as exc:
            roster_refused = exc.code in ("allowance_used", "not_in_plan")
            if roster_refused:
                if self.players < players:
                    return  # the refused count was corrected while its POST was outstanding
                if self.ticket and self.clock() < self.ticket_until and self.admitted < players:
                    self.refused_players = players
                    self.issue(f"Extra player not admitted; the existing hole ticket continues: {exc}")
                    return
            if (exc.code not in ("ai_off", "league_suspended") and exc.action != "drop" and not self._auth_failure(exc)
                    and (exc.status < 500 or exc.action in ("wait", "fix"))):
                self._silence(str(exc), refused_players=players if roster_refused else 0)
            raise AdmissionRefused(str(exc)) from None

    async def _ticket(self, hole: Hole | None, *, increase: bool = False) -> str:
        if hole is None:
            raise Quiet("No hole is in progress (no_hole)")
        while (not self.ticket or self.clock() >= self.ticket_until
               or (increase and self.in_play(hole) and self._charge_players() > self.admitted)):
            self._check(hole)
            if self._admission is None or self._admission.done():
                self._admission = self._task(self._buy(hole))
            await asyncio.shield(self._admission)
            self._check(hole)
        return self.ticket

    async def admit(self) -> None:
        hole = self.hole
        try:
            self._check(hole)
            await self._check_pairing()
            await self._ticket(hole, increase=True)
        except Quiet as exc:
            log.debug("RoundLocker admission: %s", exc)
            if self.hole == hole and not self.quiet and not self.pause_until and not self.suspended.is_set():
                self.issue(f"Hole admission unavailable: {exc}")

    async def _pass(self) -> None:
        try:
            data = await self._issue("pass", None)
        except Refusal as exc:
            if exc.code not in ("league_suspended", "ai_off") and not self._auth_failure(exc) and (
                    exc.action == "wait" or exc.code == "not_in_plan"):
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

    async def _headers(self, hole: Hole | None, role: str) -> dict[str, str]:
        self._check(hole)
        if hole is None and role != "chat":
            raise Quiet("No hole is in progress (no_hole)")
        if role not in self.roles:
            raise Quiet(refusal_reason("not_in_preset"))
        if not self.token or self.clock() >= self.renew_at:
            if not self._renewal or self._renewal.done():
                self._renewal = self._task(self._pass())
            await asyncio.shield(self._renewal)
        self._check(hole)
        if role not in self.roles:
            raise Quiet("Role unavailable in this preset (not_in_preset)")
        headers = cloud.both("X-RoundLocker-AI-Pass", self.token)
        if hole is not None or self.finish_only:
            headers |= cloud.both("X-RoundLocker-Hole", await self._ticket(hole))
            if role not in self.roles:
                raise Quiet(refusal_reason("not_in_preset"))
        # Admission or renewal may have taken time. Recheck even cached credentials at dispatch.
        await self._check_pairing()
        self._check(hole)
        return headers

    @asynccontextmanager
    async def stream(self, path: str, body: dict, *, chat: bool = False) -> AsyncIterator[httpx.Response]:
        hole = self.hole
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        content = {"Content-Type": "application/json", cloud.BODY_HASH: hashlib.sha256(raw).hexdigest()}
        role = ("chat" if chat else body.get("role", "live")) if path == "line" else (
            "minimap" if path == "vision" else "speak")
        retried_ticket = retried = False
        while True:
            auth = await self._headers(hole, role)
            with safe_response():
                async with self.http.stream("POST", "/ai/v1/" + path, content=raw, headers=content | auth) as r:
                    if r.is_success:
                        self.auth_failures = 0
                        yield r
                        return
                    await r.aread()
                    exc = Refusal(r)
            if exc.code == "ai_off":
                self._check_session()
                self._service_off()
                raise exc
            self._check(hole)
            auth_failure = self._auth_failure(exc)
            if exc.code == "no_ticket":
                if "X-RoundLocker-Hole" not in auth or self.ticket == auth["X-RoundLocker-Hole"]:
                    self.ticket = ""
                if not retried_ticket and hole is not None:
                    retried_ticket = True
                    continue
                self._silence(str(exc))
                raise exc
            elif exc.action == "wait" and not auth_failure:
                self._silence(str(exc))
            else:
                log.warning("RoundLocker AI: %s", exc)
            if exc.action == "renew" and self.token == auth["X-RoundLocker-AI-Pass"]:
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
