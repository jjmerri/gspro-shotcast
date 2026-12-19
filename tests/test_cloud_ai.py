import asyncio
import base64
import hashlib
import json
from types import SimpleNamespace
import threading

import httpx
import pytest

from commentator import cloud, cloud_booth
from commentator.__main__ import _open_paired_engine
from commentator.cloud_ai import CloudAI, Quiet
from commentator.config import Config
from commentator.hud import Hud
from commentator.llm import build_llm
from commentator.models import PreShotEvent, RoundEndEvent, RoundStartEvent, Shot, ShotEvent
from commentator.sources.gspro_log import LogEvent
from tests.test_cloud import API, FakeAPI, mock_http, paired


LINE = {"text": '{"line":"Bon départ"}', "model": "chosen-by-account", "latency_s": 0.4,
        "usage": {"in": 51, "out": 9, "cache_read": 7, "cache_write": 3, "cost_usd": 0.00123}}


def refuse(status, code, action):
    return httpx.Response(status, json={"error": code, "action": action, "message": f"Booth: {code}"})


class Proxy:
    def __init__(self):
        self.booth = {"state": "paid", "preset": "full", "stopped": None}
        self.pass_requests = []
        self.finish_only = False
        self.tickets = []
        self.admissions = []
        self.requests = []
        self.responses = []
        self.sync_responses = []
        self.pass_roles = None
        self.issued = {}
        self.hole_presets = {}
        self.line_text = None

    @property
    def passes(self):
        return len(self.pass_requests)

    def device(self, req):
        if req.url.path not in ("/api/sync", "/api/devices/ai/pass", "/api/devices/ai/holes"):
            return None
        assert req.headers[cloud.DEVICE_HEADER].startswith("a")
        assert "X-RoundLocker-AI-Pass" not in req.headers
        if req.url.path == "/api/sync":
            assert threading.current_thread() is not threading.main_thread()
            if self.sync_responses:
                return self.sync_responses.pop(0)
            return httpx.Response(200, json={"booth": self.booth})
        if req.url.path.endswith("/pass"):
            self.pass_requests.append(req)
            return httpx.Response(200, json={"pass": f"p{self.passes}", "expires_in": 600,
                                             "preset": self.booth["preset"], "finish_only": self.finish_only,
                                             **({"roles": self.pass_roles} if self.pass_roles is not None else {})})
        body = json.loads(req.content)
        self.tickets.append(body)
        if self.admissions:
            return self.admissions.pop(0)
        preset = self.hole_presets.setdefault((body["round_id"], body["seq"]), self.booth["preset"])
        payload = base64.urlsafe_b64encode(json.dumps({"p": preset, **body}).encode()).decode().rstrip("=")
        token = f"ap1.test.{payload}.{len(self.tickets):064x}"
        self.issued[len(self.tickets)] = token
        return httpx.Response(200, json={"ticket": token, "expires_in": 3600})

    def infer(self, req):
        assert str(req.url).startswith(API + "/ai/v1/")
        assert req.method == "POST" and cloud.DEVICE_HEADER not in req.headers and "authorization" not in req.headers
        assert req.headers["x-amz-content-sha256"] == hashlib.sha256(req.content).hexdigest()
        assert req.headers["content-type"] == "application/json"
        self.requests.append(req)
        if self.responses:
            return self.responses.pop(0)
        if req.url.path == "/ai/v1/speak":
            return httpx.Response(200, content=frame("A", b"\0\0") + frame("E", {
                "chars": len(json.loads(req.content)["text"]), "cost_usd": .001}))
        if self.line_text and req.url.path == "/ai/v1/vision":
            return httpx.Response(200, json={"answers": {}})
        assert req.url.path == "/ai/v1/line"
        if self.line_text:
            role = json.loads(req.content)["role"]
            reply = {} if role == "flight" else {"lines": [{"speaker": "pbp", "text": self.line_text[role]}]}
            return httpx.Response(200, json=LINE | {"text": json.dumps(reply)})
        return httpx.Response(200, json=LINE)


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    backend, proxy = FakeAPI(), Proxy()
    monkeypatch.chdir(tmp_path)
    mock_http(monkeypatch, backend)
    prof = paired(backend)
    monkeypatch.setattr(cloud, "startup", prof)
    monkeypatch.setattr(cloud, "hardware_ids", lambda: [])
    monkeypatch.setattr(cloud_booth, "ai_issues", [])
    backend.hook = proxy.device
    proxy.backend = backend
    monkeypatch.setattr("commentator.engine.paired.PairedEngine._warm_for_air", lambda self: None)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**(kw | {"transport": httpx.MockTransport(proxy.infer)})))
    return proxy


@pytest.fixture
async def ai(proxy):
    session = CloudAI(cloud.startup)
    try:
        await session.sync()
        yield session
    finally:
        await session.close()


def profile_config(**settings):
    return cloud.booth_config(Config.model_validate(settings), cloud.startup)


@pytest.mark.parametrize("hardware", [["ab" * 32, "cd" * 32], []])
async def test_first_ticket_and_pass_send_available_hardware(proxy, ai, monkeypatch, hardware):
    monkeypatch.setattr(cloud, "hardware_ids", lambda: hardware)
    ai.select("round", 1, 2)
    await ai.admit()  # a fresh pairing can buy a ticket before its first pass
    fields = {"hardware": hardware} if hardware else {}
    assert not proxy.passes and proxy.tickets == [{"round_id": "round", "seq": 1, "players": 2, **fields}]
    await ai.post("line", {})
    req, = proxy.pass_requests
    assert req.method == "POST"
    if hardware:
        assert req.headers["content-type"] == "application/json" and json.loads(req.content) == fields
    else:
        assert req.content == b""
    assert req.headers["x-amz-content-sha256"] == hashlib.sha256(req.content).hexdigest()


@pytest.mark.parametrize("sent", ["Update RoundLocker to use the free taste",
                                  "Update Shotcast to use the free taste"])   # (the cloud's before the rename)
async def test_free_taste_update_refusal_reaches_the_tray(proxy, ai, sent):
    from commentator.tray import health_issues

    message = "Update RoundLocker to use the free taste"
    proxy.admissions.append(httpx.Response(403, json={"error": "not_in_plan", "action": "fix", "message": sent}))
    ai.select("round", 1, 1)
    with pytest.raises(Quiet, match="not_in_plan"):
        await ai.post("line", {})
    assert ai.quiet and not proxy.requests and proxy.pass_requests[0].content == b""
    cfg = profile_config()
    cloud_booth.Uploads(cfg, cloud.startup)._health()
    assert ("warn", f"RoundLocker booth quiet: {message} (not_in_plan)") in health_issues(cfg.log_dir, cloud_booth.HEALTH)


async def test_chat_renews_a_pass_before_expiry_and_finish_only_requires_a_ticket(proxy, ai):
    now = 0
    ai.clock = lambda: now
    chat = build_llm(profile_config().llm.chat, ai=ai)
    await chat.complete_json("s", "u", {})
    now = 539
    await chat.complete_json("s", "u", {})
    assert proxy.passes == 1 and not proxy.tickets
    assert all("X-RoundLocker-Hole" not in req.headers for req in proxy.requests)
    now = 540
    proxy.finish_only = True
    with pytest.raises(Quiet, match="No hole"):
        await chat.complete_json("s", "u", {})
    assert ai.finish_only and len(proxy.requests) == 2 and proxy.passes == 2
    ai.select("round", 3, 2)
    await ai.admit()
    await chat.complete_json("s", "u", {})
    assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[1]
    assert proxy.requests[-1].headers["X-RoundLocker-AI-Pass"] == "p2"
    # (and under their names before the rename, while the cloud takes either)
    assert proxy.requests[-1].headers["X-Shotcast-Hole"] == proxy.issued[1]
    assert proxy.requests[-1].headers["X-Shotcast-AI-Pass"] == "p2"


async def test_ticket_and_line_wire_contract(proxy, ai):
    ai.select("round", 2, 1)
    now = 0
    ai.clock = lambda: now
    client = build_llm(profile_config().llm.preshot, ai=ai)
    result, _ = await asyncio.gather(client.complete_json("été", "tee", {"type": "object"}, [b"jpeg"], cache=False),
                                     ai.admit())
    req = proxy.requests[0]
    assert json.loads(req.content) == {"role": "preshot", "system": "été", "user": "tee", "schema": {"type": "object"},
                                       "images": ["anBlZw=="], "cache": False}
    assert (result.text, result.latency_seconds, result.cost_usd) == (LINE["text"], 0.4, 0.00123)
    assert (result.input_tokens, result.output_tokens, result.cache_read_tokens, result.cache_write_tokens) == (51, 9, 7, 3)
    assert req.headers["X-RoundLocker-Hole"] == proxy.issued[1] and proxy.passes == 1
    ai.select("round", 2, 2)
    await ai.admit()
    ai.select("round", 2, 1)  # no refund or second ticket
    await client.complete_json("s", "u", {})
    assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[2]
    now = 3601
    await client.complete_json("s", "u", {})
    ai.select("round", 3, 1)
    await ai.admit()
    assert proxy.tickets == [{"round_id": "round", "seq": seq, "players": players}
                             for seq, players in [(2, 1), (2, 2), (2, 1), (3, 1)]]


@pytest.mark.parametrize(("status", "code", "action", "passes"), [
    (401, "unauthorized", "fix", 2), (403, "cost_cap", "renew", 2), (502, "provider_error", "retry", 1),
])
async def test_proxy_recovers_once(proxy, ai, status, code, action, passes):
    await ai.post("line", {}, chat=True)
    proxy.requests.clear()
    proxy.finish_only = code == "cost_cap"
    proxy.responses.append(refuse(status, code, action))
    ai.select("round", 1, 1)
    client = build_llm(profile_config().llm.live, ai=ai)
    assert (await client.complete_json("s", "u", {}, [b"ignored"])).text == LINE["text"]
    assert [r.headers["X-RoundLocker-AI-Pass"] for r in proxy.requests] == ["p1", f"p{passes}"]
    assert all("images" not in json.loads(r.content) and r.headers["X-RoundLocker-Hole"] == proxy.issued[1]
               for r in proxy.requests)
    proxy.responses.extend(refuse(status, code, action) for _ in range(2))
    with pytest.raises(Quiet, match=code):
        await client.complete_json("s", "u", {})
    assert len(proxy.requests) == 4 and len(proxy.tickets) == 1


@pytest.mark.parametrize(("status", "code", "action"), [
    (403, "not_in_plan", "fix"), (403, "allowance_used", "wait"),
])
async def test_refused_roster_increase_keeps_the_admitted_ticket(proxy, ai, status, code, action):
    ai.select("round", 1, 1)
    await ai.admit()
    ai.select("round", 1, 2)
    proxy.admissions.append(refuse(status, code, action))
    await ai.admit()
    assert code in cloud_booth.ai_issues[0][1]
    assert "Extra player not admitted" in cloud_booth.ai_issues[0][1]
    await ai.admit()
    await ai.post("line", {})
    assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[1] and len(proxy.tickets) == 2
    ai.select("round", 2, 2)
    await ai.post("line", {})
    assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[3] and not cloud_booth.ai_issues


async def test_fix_drops_one_call_wait_silences_the_hole(proxy, ai, caplog):
    ai.select("round", 1, 1)
    client = build_llm(profile_config().llm.flight, ai=ai)
    for code, action in [("invalid_request", "fix"), ("rate_limited", "wait")]:
        proxy.responses.append(refuse(422 if action == "fix" else 429, code, action))
        with pytest.raises(Quiet, match=code):
            await client.complete_json("s", "u", {})
        assert code in caplog.text
    with pytest.raises(Quiet, match="rate_limited"):
        await ai.post("speak", {})
    assert len(proxy.requests) == 2


async def test_long_per_ticket_retry_after_quiets_immediately(proxy, ai):
    ai.select("round", 1, 1)
    limited = refuse(429, "rate_limited", "retry")
    limited.headers["Retry-After"] = "3588"
    proxy.responses.append(limited)
    async with asyncio.timeout(1):
        with pytest.raises(Quiet, match="rate_limited"):
            await ai.post("line", {})
    assert "rate_limited" in cloud_booth.ai_issues[0][1]
    with pytest.raises(Quiet, match="rate_limited"):
        await ai.post("vision", {})
    assert len(proxy.requests) == 1


@pytest.mark.parametrize("seconds", [1, 10, 60])
async def test_minute_bucket_drops_only_one_call(proxy, ai, seconds):
    ai.select("r", 1, 1)
    limited = refuse(429, "rate_limited", "retry")
    limited.headers["Retry-After"] = str(seconds)
    proxy.responses.append(limited)
    with pytest.raises(Quiet, match="rate_limited"):
        await ai.post("line", {})
    assert not ai.quiet and not cloud_booth.ai_issues and len(proxy.requests) == 1
    assert await ai.post("line", {}) == LINE


async def test_minute_bucket_consumes_the_check_in_slot(proxy):
    from unittest.mock import AsyncMock
    from commentator.scores import ScoreItem

    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}, health={"enabled": False},
                                                     commentary={"opener": False}))
    try:
        await booth._connect_booth()
        r = booth._build_round(["Ann"], None, {}, False)
        booth._start_round(r)
        booth._confirm(r)  # the check-in on the next tee uses the played hole's ticket
        await asyncio.gather(*booth._bg_tasks)
        booth.scores = AsyncMock()
        booth.scores.fetch.return_value = [ScoreItem("game", "team", "in", "Boston leads 2-1.")]
        booth._score_holes = [2]
        r.seq = 2
        proxy.responses.append(httpx.Response(429, headers={"Retry-After": "45"},
                                              json={"error": "rate_limited", "action": "retry"}))
        booth._score_hole_started(r)
        await asyncio.gather(*booth._aside_tasks)
        assert not booth._score_holes and not booth._news_bits and not booth.ai.quiet
        assert len(proxy.requests) == 1 and json.loads(proxy.requests[0].content)["role"] == "news"
        assert await booth.ai.post("line", {}) == LINE
    finally:
        await booth.ai.close()
        booth.store.db.close()


@pytest.mark.parametrize("role,expired", [("chat", True), ("closer", True), ("chat", False), ("live", False)])
async def test_carried_ticket_cannot_be_replaced(proxy, ai, role, expired):
    now = 0
    ai.clock = lambda: now
    ai.select("r", 18, 1)
    proxy.finish_only = role == "chat" and expired
    await ai.post("line", {"role": role})
    assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[1]
    ai.in_play = lambda hole: False  # banner past the last hole, or closing on its final scorecard
    if expired:
        now = 3601
    else:
        proxy.responses.append(refuse(403, "no_ticket", "fix"))
    with pytest.raises(Quiet, match="carried_ticket"):
        await ai.post("line", {"role": role})
    await ai.admit()
    assert len(proxy.tickets) == 1 and len(proxy.requests) == (1 if expired else 2) and ai.quiet


async def test_carried_quiet_lifts_when_the_same_hole_is_back_in_play(proxy, ai):
    now = 0
    ai.clock = lambda: now
    ai.select("r", 5, 1)
    await ai.post("line", {"role": "live"})
    ai.in_play = lambda hole: False  # the banner misread hole 6
    now = 3601
    with pytest.raises(Quiet, match="carried_ticket"):
        await ai.post("line", {"role": "live"})
    ai.in_play = lambda hole: True  # corrected back to hole 5, still being played
    assert await ai.post("line", {"role": "live"}) == LINE
    assert not ai.quiet and len(proxy.tickets) == 2


async def test_ai_off_pauses_across_holes_with_one_notice_per_minute(proxy, ai):
    notes = []
    ai.issue = lambda reason: notes.append(reason) if reason else None
    now = 0
    ai.clock = lambda: now
    ai.select("r", 1, 1)
    for seq in (1, 2):
        proxy.responses.append(refuse(503, "ai_off", "retry"))
        with pytest.raises(Quiet, match="ai_off"):
            await ai.post("line", {})
        ai.select("r", seq + 1, 1)
        now += 59
        await ai.admit()
        with pytest.raises(Quiet, match="ai_off"):
            await ai.post("line", {}, chat=True)
        assert len(proxy.requests) == len(notes) == seq
        now += 1
    assert await ai.post("line", {}) == LINE


async def test_ai_off_from_previous_hole_still_pauses_the_session(proxy, ai):
    entered, finish = asyncio.Event(), asyncio.Event()
    class Delayed(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await finish.wait()
            yield b'{"error":"ai_off","action":"retry"}'
    ai.select("r", 1, 1)
    proxy.responses.append(httpx.Response(503, stream=Delayed()))
    old = asyncio.create_task(ai.post("line", {}))
    await asyncio.wait_for(entered.wait(), 2)
    ai.select("r", 2, 1)
    finish.set()
    with pytest.raises(Quiet, match="ai_off"):
        await old
    with pytest.raises(Quiet, match="ai_off"):
        await ai.post("line", {})
    assert len(proxy.requests) == 1


@pytest.mark.parametrize("action", ["retry", "wait", "fix"])
@pytest.mark.parametrize("endpoint", ["pass", "holes"])
async def test_suspension_requires_a_successful_active_sync(proxy, ai, action, endpoint):
    def suspended(req):
        if req.url.path.endswith("/" + endpoint):
            proxy.device(req)  # count the attempted request
            return refuse(403, "league_suspended", action)
        return proxy.device(req)
    proxy.backend.hook = suspended
    ai.select("r", 1, 1)
    with pytest.raises(Quiet, match="league_suspended"):
        await ai.post("line", {})
    assert not ai.quiet
    proxy.backend.hook = proxy.device
    proxy.sync_responses.append(httpx.Response(200, json={"booth": None}))
    with pytest.raises(Quiet, match="not_in_plan"):
        await ai.sync()
    ai.select("r", 2, 1)
    with pytest.raises(Quiet, match="league_suspended"):
        await ai.post("line", {})
    assert ai.suspended.is_set() and proxy.passes == 1 and not proxy.requests
    assert len(proxy.tickets) == (endpoint == "holes")
    await ai.sync()
    assert not ai.suspended.is_set() and await ai.post("line", {}) == LINE


async def test_renewal_belongs_to_device_not_the_first_waiters_hole(proxy, ai):
    entered, finish = threading.Event(), threading.Event()
    def slow(req):
        if req.url.path.endswith("/pass"):
            entered.set()
            assert finish.wait(3)
        return proxy.device(req)
    proxy.backend.hook = slow
    ai.select("r", 1, 1)
    old = asyncio.create_task(ai.post("line", {}))
    assert await asyncio.to_thread(entered.wait, 2)
    ai.select("r", 2, 1)
    new = asyncio.create_task(ai.post("line", {}))
    finish.set()
    with pytest.raises(Quiet, match="hole_changed"):
        await old
    assert await new == LINE and proxy.passes == 1
    assert proxy.tickets == [{"round_id": "r", "seq": 2, "players": 1}]


async def test_roster_corrected_before_or_after_refused_increase(proxy, ai):
    ai.select("r", 1, 4)
    pending = asyncio.create_task(ai.admit())
    ai.select("r", 1, 1)
    await pending
    ai.select("r", 1, 4)
    proxy.admissions.append(refuse(403, "allowance_used", "wait"))
    await ai.admit()
    ai.select("r", 1, 2)
    await ai.admit()
    assert ai.admitted == ai.players == 2 and not cloud_booth.ai_issues
    assert [t["players"] for t in proxy.tickets] == [1, 4, 2]


@pytest.mark.parametrize("change", ["roster", "banner"])
async def test_purchase_rechecks_during_device_token_refresh(proxy, ai, monkeypatch, change):
    ai.select("r", 1, 4)
    proxy.admissions.append(refuse(401, "unauthorized", "renew"))
    entered, finish = threading.Event(), threading.Event()
    access = ai.device.access_token
    def refreshing(stale=None):
        if stale:
            entered.set()
            assert finish.wait(3)
        return access(stale=stale)
    monkeypatch.setattr(ai.device, "access_token", refreshing)
    buying = asyncio.create_task(ai.admit())
    assert await asyncio.to_thread(entered.wait, 2)
    if change == "roster":
        ai.select("r", 1, 2)
    else:
        ai.in_play = lambda hole: False
    finish.set()
    await buying
    if change == "roster":
        assert [t["players"] for t in proxy.tickets] == [4, 2] and ai.admitted == 2
    else:
        assert len(proxy.tickets) == 1 and ai.quiet and not ai.ticket


async def test_receipt_for_purchase_already_sent_can_carry_across_banner(proxy, ai):
    entered, finish = threading.Event(), threading.Event()
    def admitting(req):
        response = proxy.device(req)
        if req.url.path.endswith("/holes"):
            entered.set()
            assert finish.wait(3)
        return response
    proxy.backend.hook = admitting
    ai.select("r", 1, 1)
    buying = asyncio.create_task(ai.admit())
    assert await asyncio.to_thread(entered.wait, 2)
    ai.in_play = lambda hole: False
    finish.set()
    await buying
    assert not ai.quiet and await ai.post("line", {}) == LINE
    assert len(proxy.tickets) == 1 and proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[1]


async def test_corrected_count_used_after_retryable_admission_failure(proxy, ai, monkeypatch):
    waiting, resume = asyncio.Event(), asyncio.Event()
    async def backoff(delay):
        waiting.set()
        await resume.wait()
    monkeypatch.setattr(asyncio, "sleep", backoff)
    ai.select("r", 1, 4)
    proxy.admissions.append(refuse(503, "meter_unavailable", "retry"))
    pending = asyncio.create_task(ai.admit())
    await asyncio.wait_for(waiting.wait(), 2)
    ai.select("r", 1, 1)
    resume.set()
    await pending
    assert [t["players"] for t in proxy.tickets] == [4, 1] and ai.admitted == 1


@pytest.mark.parametrize("pending", [True, False])
async def test_smaller_initial_roster_recovers_from_oversized_refusal(proxy, ai, pending):
    entered, finish = threading.Event(), threading.Event()
    def slow(req):
        if req.url.path.endswith("/holes") and not entered.is_set():
            entered.set()
            assert finish.wait(3)
        return proxy.device(req)
    proxy.backend.hook = slow
    proxy.admissions.append(refuse(403, "allowance_used", "wait"))
    ai.select("r", 1, 4)
    first = asyncio.create_task(ai.admit())
    assert await asyncio.to_thread(entered.wait, 2)
    if pending:
        ai.select("r", 1, 2)
    finish.set()
    await first
    if not pending:
        assert ai.quiet
        ai.select("r", 1, 2)
        await ai.admit()
    assert not ai.quiet and not cloud_booth.ai_issues and ai.admitted == 2
    assert [t["players"] for t in proxy.tickets] == [4, 2]


async def test_shared_admission_refusal_has_one_failed_prompt_row(proxy):
    from commentator.prompt_log import PREFIX

    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}))
    try:
        await booth._connect_booth()
        booth.ai.select("r", 1, 1)
        proxy.admissions.append(refuse(403, "allowance_used", "wait"))
        assert await asyncio.gather(*(booth._complete(role, getattr(booth, f"{role}_llm"), "tee", [])
                                      for role in ("live", "segment", "flight"))) == ["{}"] * 3
        assert booth.speech.muted and len(proxy.tickets) == 1
        assert await booth._complete("shot", booth.live_llm, "still quiet", []) == "{}"
        rows = [json.loads(row) for f in booth.prompt_log.dir.glob(PREFIX + "*.jsonl")
                for row in f.read_text().splitlines()]
        assert [row["outcome"] for row in rows] == ["failed"]
        cloud_booth.Uploads(booth.cfg, cloud.startup)._health()
        assert "allowance_used" in (cloud.startup.logs / cloud_booth.HEALTH).read_text()
        booth.ai.leave()
        assert not cloud_booth.ai_issues and not booth.speech.muted
    finally:
        await booth.ai.close()
        booth.store.db.close()


async def test_cached_dispatch_does_not_decrypt_unchanged_pairing_each_time(proxy, ai, monkeypatch):
    ai.select("r", 1, 1)
    await ai.post("line", {})
    reads = []
    mine = ai.device._mine
    def counted():
        reads.append(1)
        return mine()
    monkeypatch.setattr(ai.device, "_mine", counted)
    await ai.post("line", {})
    await ai.post("line", {})
    assert not reads
    ai.clock = lambda: ai._pairing_until + 1
    await ai.post("line", {})
    assert reads == [1]


async def test_external_unpair_is_seen_within_three_seconds(proxy, ai):
    now = 0
    ai.clock = lambda: now
    ai.select("r", 1, 1)
    await ai.post("line", {})
    cloud.store().path.unlink()  # another process cannot invalidate the in-process cache
    now = 3
    with pytest.raises(Quiet, match="not_paired"):
        await ai.post("line", {})
    assert not ai.ticket and not ai.token and len(proxy.requests) == 1


async def test_warmup_never_renews_an_expired_ticket(proxy):
    from commentator.models import Line

    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}))
    try:
        await booth._connect_booth()
        booth.ai.select("r", 1, 1)
        await booth.ai.admit()
        booth.ai.ticket_until = 0
        assert await booth.speech.prepare(Line("pbp", "Warming up.")) is None
        assert not proxy.requests and not booth.usage.path.exists() and len(proxy.tickets) == 1
    finally:
        await booth.ai.close()
        booth.store.db.close()


async def test_role_deadline_includes_retry_backoff(proxy, ai):
    ai.select("round", 1, 1)
    cfg = profile_config(llm={"segment": {"timeout_seconds": .1}, "news": {"timeout_seconds": 55}})
    assert cfg.llm.closer.timeout_seconds == cfg.llm.opener.timeout_seconds == 50
    assert cfg.llm.news.timeout_seconds == 55
    client = build_llm(cfg.llm.segment, ai=ai)
    limited = refuse(502, "provider_error", "retry")
    proxy.responses.append(limited)
    async with asyncio.timeout(.8):
        with pytest.raises(Quiet, match="deadline"):
            await client.complete_json("s", "u", {})
    assert not ai.quiet and len(proxy.requests) == 1


async def test_short_retry_caps_sleep_and_does_not_block_same_hole_roster_increase(proxy, ai, monkeypatch):
    ai.select("r", 1, 1)
    await ai.admit()
    waiting, resume = asyncio.Event(), asyncio.Event()
    async def backoff(delay):
        assert delay == 2
        waiting.set()
        await resume.wait()
    limited = refuse(502, "provider_error", "retry")
    limited.headers["Retry-After"] = "5"
    proxy.responses.append(limited)
    monkeypatch.setattr(asyncio, "sleep", backoff)
    async with asyncio.timeout(2):
        line = asyncio.create_task(ai.post("line", {}))
        await waiting.wait()
        ai.select("r", 1, 2)
        await ai.admit()
        resume.set()
        assert await line == LINE
    assert [r.headers["X-RoundLocker-Hole"] for r in proxy.requests] == list(proxy.issued.values())


@pytest.mark.parametrize("repeat", [False, True])
async def test_no_ticket_rebuys_once_then_remembers_the_refusal(proxy, ai, repeat):
    ai.select("round", 1, 1)
    proxy.responses.append(refuse(403, "no_ticket", "fix"))
    if repeat:
        proxy.responses.append(refuse(403, "no_ticket", "fix"))
        with pytest.raises(Quiet, match="no_ticket"):
            await ai.post("line", {})
        await ai.admit()
        with pytest.raises(Quiet, match="no_ticket"):
            await ai.post("speak", {})
    else:
        assert await ai.post("line", {}) == LINE
    assert [r.headers["X-RoundLocker-Hole"] for r in proxy.requests] == list(proxy.issued.values())
    assert len(proxy.tickets) == 2


@pytest.mark.parametrize(("status", "code", "action"), [
    (422, "invalid_request", "fix"), (403, "unknown-secret", "retry"),
])
async def test_other_admission_refusals_are_remembered_once(proxy, ai, caplog, status, code, action):
    proxy.admissions.append(refuse(status, code, action))
    ai.select("r", 1, 1)
    await ai.admit()
    await ai.admit()
    with pytest.raises(Quiet):
        await ai.post("line", {})
    assert len(proxy.tickets) == 1 and not proxy.requests
    assert caplog.text.count("RoundLocker booth quiet:") == 1
    assert "unknown-secret" not in str(cloud_booth.ai_issues) + caplog.text


@pytest.mark.parametrize("code", ["unauthorized", "denied"])
async def test_two_auth_failures_pause_even_on_another_hole(proxy, ai, code):
    now = 0
    ai.clock = lambda: now
    ai.select("r", 1, 1)
    proxy.responses.extend(refuse(401 if code == "unauthorized" else 403, code, "fix") for _ in range(2))
    for _ in range(1 if code == "unauthorized" else 2):
        with pytest.raises(Quiet, match=code):
            await ai.post("line", {})
    ai.select("r", 2, 1)
    now = 59
    with pytest.raises(Quiet, match="60 seconds"):
        await ai.post("line", {})
    assert len(proxy.requests) == 2 and len(proxy.tickets) == 1
    now = 60
    assert await ai.post("line", {}) == LINE


@pytest.mark.parametrize("access", [None, "private-access\nbad", "non-ascii-\u2603", " blank-edge"])
async def test_malformed_refresh_does_not_expose_tokens_in_errors_logs_or_tray(proxy, ai, caplog, access):
    store = cloud.store()
    rec = store.read()
    rec["tokens"]["access_exp"] = 1
    store.write(rec)
    def malformed(req):
        if req.url.path.endswith("/refresh"):
            data = (proxy.backend.tokens("private-refresh") | {"access_token": access} if access else
                    {"refresh_token": "private-refresh", "access_token": "private-access"})
            return httpx.Response(200, json=data)
        return proxy.device(req)
    proxy.backend.hook = malformed
    with pytest.raises(cloud.Unreachable, match="invalid_refresh") as err:
        ai.device.access_token()
    ai.select("r", 1, 1)
    await ai.admit()
    assert "device_unavailable" in str(cloud_booth.ai_issues)
    assert store.read()["tokens"] == rec["tokens"]
    assert "private-" not in caplog.text + str(cloud_booth.ai_issues) + str(err.value)


@pytest.mark.parametrize("change", ["unpair", "force", "other_bay"])
async def test_removing_or_changing_pairing_stops_even_cached_proxy_calls(proxy, ai, change):
    ai.select("r", 1, 1)
    await ai.post("line", {})
    store = cloud.store()
    if change == "other_bay":
        rec = store.read()
        rec["sim_name"] = "Other bay"
        store.write(rec)
    else:
        cloud._unpair(cloud.startup, store, change == "force")
    with pytest.raises(Quiet, match="not_paired"):
        await ai.post("line", {})
    assert ai.stopped and not ai.ticket and not ai.token and len(proxy.requests) == 1
    ai.select("round", 2, 1)
    await ai.admit()
    assert len(proxy.tickets) == proxy.passes == 1


async def test_admitted_preset_outlasts_pass_and_full_reader_returns_on_air(proxy):
    proxy.booth["preset"] = "lite"
    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}))
    try:
        await booth._connect_booth()
        ai = booth.ai
        ai.select("r", 1, 1)
        assert booth.minimap is None and not booth.preshot_llm.cfg.vision
        for path, body in [("vision", {}), ("line", {"role": "preshot"}), ("line", {"role": "news"})]:
            with pytest.raises(Quiet, match="not_in_preset"):
                await ai.post(path, body)
        assert not proxy.requests and not proxy.tickets
        await ai.post("line", {"role": "live"})
        proxy.booth["preset"] = "full"
        ai.renew_at = 0
        with pytest.raises(Quiet, match="not_in_preset"):
            await ai.post("vision", {})
        assert proxy.passes == 1
        await ai.post("line", {"role": "live"})
        assert booth.minimap is None and not booth.preshot_llm.cfg.vision
        assert ai.suppressed("news") and proxy.passes == 2
        await ai.post("line", {"role": "chat"})
        assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[1]  # Lite, despite the Full pass
        booth.set_commentary(False)
        ai.select("r", 2, 1)
        await ai.admit()
        booth.set_commentary(True)
        assert booth.minimap is not None and booth.preshot_llm.cfg.vision
        assert not ai.suppressed("news")
        proxy.pass_roles = ["chat", "speak"]
        ai.renew_at = 0
        await ai.post("line", {"role": "live"})  # ticket still Full
        ai.select("r", 3, 1)
        await ai.admit()
        assert not booth.preshot_llm.cfg.vision and ai.suppressed("minimap")
    finally:
        await booth.ai.close()
        booth.store.db.close()


async def test_transient_admit_failure_does_not_cut_playback(proxy, monkeypatch):
    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}))
    try:
        await booth._connect_booth()
        ai = booth.ai
        ai.select("r", 1, 1)
        await ai.admit()
        monkeypatch.setattr(booth.speech, "interrupt", lambda: pytest.fail("cut the playing line"))
        ai.select("r", 1, 2)
        proxy.admissions.append(httpx.Response(503))
        await ai.admit()
        assert not booth.speech.muted and "http_503" in str(cloud_booth.ai_issues)
        await ai.post("line", {})
        assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[1]
        await ai.admit()
        assert not cloud_booth.ai_issues and ai.ticket == proxy.issued[3]
    finally:
        await booth.ai.close()
        booth.store.db.close()


async def test_failed_build_closes_the_proxy_client(proxy, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="commentator")
    seen = []
    def fail(cfg, ai):
        seen.append(ai.http)
        raise ValueError("private-build-detail")
    monkeypatch.setattr("commentator.__main__._build_paired_engine", fail)
    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}))
    assert seen[0].is_closed and "startup_failed" in booth.commentary_unavailable
    assert "ValueError" in caplog.text and "private-build-detail" not in str(cloud_booth.ai_issues) + caplog.text
    booth.store.db.close()


async def test_shutdown_waits_for_inflight_admission_even_after_caller_cancelled(proxy, ai):
    entered, finish = threading.Event(), threading.Event()
    def slow(req):
        if req.url.path.endswith("/holes"):
            entered.set()
            assert finish.wait(3)
        return proxy.device(req)
    proxy.backend.hook = slow
    ai.select("r", 1, 1)
    pending = asyncio.create_task(ai.admit())
    assert await asyncio.to_thread(entered.wait, 2)
    pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)
    closing = asyncio.create_task(ai.close())
    await asyncio.sleep(0)
    assert not closing.done() and not ai.device.http.is_closed and not ai.http.is_closed
    finish.set()
    await closing
    assert ai.device.http.is_closed and ai.http.is_closed


def frame(kind, value):
    payload = value if isinstance(value, bytes) else json.dumps(value).encode()
    return kind.encode() + len(payload).to_bytes(4, "big") + payload


@pytest.mark.parametrize("broken", [False, True])
async def test_speech_plays_first_block_before_terminal_frame_and_records_receipt(proxy, ai, broken, caplog):
    from commentator.models import Line
    from commentator.speech import SpeechQueue
    from commentator.tts import StreamedAudio, build_tts
    from commentator.usage import UsageLog

    gate = asyncio.Event()

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            audio = frame("A", b"\x00") + frame("A", b"\x80\x00\x40")
            for byte in audio:
                yield bytes([byte])
            await gate.wait()
            yield (frame("X", {"error": "provider_error", "message": "fake-secret"}) if broken else
                   frame("E", {"chars": 8, "audio_s": 0.1, "cost_usd": 0.00024}))

    proxy.responses.append(httpx.Response(200, stream=Chunks()))
    ai.select("r", 1, 1)
    cfg = profile_config(tts={"stream": False, "google_voices": {"color": "en-US-Chirp3-HD-Charon"}})
    queue = SpeechQueue(cfg, build_tts(cfg.tts, ai=ai))
    queue.usage = UsageLog(cfg.log_dir)
    ok, clip = await queue._synthesize(Line("color", "Bonjour"), live=True)
    assert ok and isinstance(clip, StreamedAudio) and clip.sample_rate == 24000
    assert clip.started.is_set() and not clip.finished.is_set() and clip.prebuffer == .3
    assert list(clip.samples) == [-1, 0.5]
    gate.set()
    await clip.task
    assert clip.finished.is_set() and clip.ok is not broken
    req, = proxy.requests
    assert req.url.path == "/ai/v1/speak"
    assert json.loads(req.content) == {"text": "Bonjour", "voice": "en-US-Chirp3-HD-Charon", "rate": 1.0}
    row = json.loads(queue.usage.path.read_text())
    assert row["provider"] == "shotcast"
    if broken:
        assert "provider_error" in caplog.text and "fake-secret" not in caplog.text
        assert row["outcome"] != "ok" and "cost_usd" not in row and row["chars"] == 7
        assert row["est_cost_usd"] == 0.00021  # estimated by Google characters when there's no receipt
    else:
        assert row["outcome"] == "ok" and row["chars"] == 8
        assert row["cost_usd"] == row["est_cost_usd"] == 0.00024


async def test_minimap_sends_whole_side_in_one_request_and_parses_answers(proxy, ai, caplog):
    sdk = pytest.importorskip("typesafe_sdk")
    from commentator.cloud_vision import ProxyVision
    from commentator.minimap import JevMinimap, _inline_assets
    from commentator.usage import UsageLog

    ai.select("r", 1, 1)
    cfg = profile_config()
    reader = JevMinimap(cfg.minimap, ProxyVision(ai), UsageLog(cfg.log_dir))
    state = {"left": sdk.Image(b"jpeg"), "patch0": sdk.Image(b"\x89PNG\r\n\x1a\npng")}
    qs = {"water": sdk.Noul(instructions="Is there water in `left`?"),
          "sand": sdk.Noul(instructions="Is `patch0` sand?")}
    proxy.responses.append(httpx.Response(200, json={
        "answers": {"water": {"type": "noul", "noul": 0.9}, "sand": {"type": "noul", "noul": 0.3},
                    "future": {"type": "unknown-new-type"}},
        "usage": {"in": 32, "out": 5, "cost_usd": 0.001}, "model": "jev-preset", "latency_s": .3}))
    answers = await reader._ask("unused", state, qs)
    req, = proxy.requests
    assert req.url.path == "/ai/v1/vision"
    assert json.loads(req.content) == {"state": {k: str(v) for k, v in state.items()}, "assets": _inline_assets(state),
                                       "questions": {k: {"type": "noul", "instructions": v.instructions} for k, v in qs.items()}}
    assert isinstance(answers["water"], sdk.NoulAnswer) and answers["water"].noul == .9
    assert "future" not in answers and "unknown System One answer type" in caplog.text
    usage = json.loads(reader.usage.path.read_text())
    assert usage["cost_usd"] == usage["est_cost_usd"] == .001
    assert (usage["provider"], usage["model"], usage["input_tokens"], usage["output_tokens"]) == ("shotcast", "jev-preset", 32, 5)


def shot(player="Ann"):
    return ShotEvent(Shot(club="7I", carry=140), hud_hint=Hud(), player_hint=player, landed=True)


def credited(engine, seq, player="Ann", strokes=1):
    engine.gspro.apply(LogEvent("shot_fired"))
    engine.gspro.apply(LogEvent("state", player=0, hole=seq - 1, strokes=strokes, score=strokes))
    return shot(player)


async def finish_background(engine):
    while pending := [t for t in engine._bg_tasks if not t.done()]:
        await asyncio.gather(*pending)


@pytest.mark.parametrize("setup_screen", [False, True])
@pytest.mark.parametrize("first_tee_setup", [False, True])
async def test_abandoned_round_without_a_stroke_is_free(proxy, caplog, setup_screen, first_tee_setup):
    cfg = profile_config(source={"type": "gspro_log", "gspro_log_truth": False}, health={"enabled": False})
    engine = await _open_paired_engine(cfg)
    try:
        await engine._connect_booth()
        hud = Hud(player_text="Ann", shot_number=1, lie="Tee", to_pin="300 yards")
        if setup_screen:
            engine._maybe_front_load("Wynn", ["Ann"])
            await asyncio.gather(*engine._bg_tasks)
        if first_tee_setup:
            caplog.set_level("DEBUG", logger="commentator")
            mapping = asyncio.create_task(engine._read_minimap(300, True))
            await engine.handle_preshot(PreShotEvent(hud=hud))
            assert await engine._await_minimap(mapping, False) is None
            assert "Skipping paired setup" in caplog.text and "Skipping paired minimap" in caplog.text
            assert not [rec for rec in caplog.records if rec.levelno >= 30]
        await engine.handle_round_start(RoundStartEvent(hud=hud))
        await finish_background(engine)
        await engine.handle_round_end(RoundEndEvent("quit", abandoned=True))
        await finish_background(engine)
        assert engine.round.ended and not proxy.tickets and not proxy.passes and not proxy.requests
    finally:
        await engine.ai.close()
        engine.store.db.close()


async def test_paired_booth_uses_only_the_proxy_and_admits_actual_play(proxy, monkeypatch, caplog):
    from commentator.llm.shotcast_client import ShotcastClient
    from commentator.cloud_vision import ProxyVision
    from commentator.minimap import MinimapRead
    from commentator.models import HoleChangeEvent, Line
    from commentator.tts.shotcast_tts import ShotcastTTS

    for key in cloud.ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    cfg = profile_config(source={"type": "gspro_log", "gspro_log_truth": False}, health={"enabled": False},
                         commentary={"enabled": True, "round_holes": 3, "routine_comment_rate": 1,
                                     "min_seconds_between_comments": 0, "preshot_rate": 1},
                         tts={"provider": "azure", "fallback": ["openai"], "line_gap_seconds": 0,
                              "turn_gap_seconds": 0})
    engine = await _open_paired_engine(cfg)
    await engine._connect_booth()
    aired = []
    engine.speech.on_aired = lambda line, *_: aired.append(line.text)
    monkeypatch.setattr(engine.speech, "_play", lambda audio: audio.finished.wait())
    voice = asyncio.create_task(engine.speech.run())
    async def drained():
        await asyncio.wait_for(engine._drain_speech(), 3)
    async def change(n):
        await engine.handle_hole_change(HoleChangeEvent(previous=f"Hole {n}", current=f"Hole {n+1}"))
    monkeypatch.setattr("commentator.engine.course.LAYOUT_WAIT_SECONDS", 0)
    proxy.line_text = {"opener": "Welcome to the course.", "live": "A fine strike.",
                       "segment": "That wraps it up.", "closer": "Thanks for joining us."}
    monkeypatch.setattr(engine, "_grounded", lambda lines, *args, **kw: (lines, []))
    try:
        for role in ("live", "flight", "preshot", "segment", "opener", "closer", "news", "chat"):
            client = getattr(engine, f"{role}_llm")
            assert isinstance(client, ShotcastClient) and client.role == role and client.ai is engine.ai
        assert isinstance(engine.speech.tts, ShotcastTTS) and engine.speech.tts.ai is engine.ai
        assert isinstance(engine.minimap._client, ProxyVision) and engine.minimap._client.ai is engine.ai
        assert engine.commentary_on and not proxy.tickets  # setup alone doesn't buy a hole
        assert await engine.speech.prepare(Line("pbp", "Warming up.")) is None
        assert not engine.usage.path.exists()
        hud = Hud(player_text="Ann", shot_number=1, lie="Tee", to_pin="300 yards")
        monkeypatch.setattr(engine.screen, "detect_mirror", lambda: None)
        monkeypatch.setattr(engine.screen, "grab", lambda region: b"map")
        reads = []
        async def read_map(img, to_pin, tee):
            reads.append((engine.ai.hole, img))
            await engine.ai.post("vision", {})
            return MinimapRead(threshold=.5, seen={"river": .9})
        monkeypatch.setattr(engine.minimap, "read", read_map)
        engine.state.current_hole = "Hole 1"
        await engine.handle_round_start(RoundStartEvent(hud=hud))
        r = engine.round
        await engine.handle_preshot(PreShotEvent(hud=hud))
        assert await engine._await_minimap(asyncio.create_task(engine._read_minimap(300, True)), False) is None
        # The early play check can succeed while the later authoritative GSPro check rejects it.
        async def rejected(*args):
            return False
        with monkeypatch.context() as m:
            m.setattr(engine, "_fire_log_followed", lambda: True)
            engine.gspro.mode = "course"
            m.setattr(engine, "_gspro_fired", rejected)
            await engine.handle_shot(shot())
        await finish_background(engine)
        assert not engine.state.shots and not proxy.tickets and not proxy.passes and not proxy.requests
        assert not reads and not aired
        engine.gspro.first_hole = 0
        await engine.handle_shot(credited(engine, 1))
        await finish_background(engine)
        await drained()
        assert aired.count("Welcome to the course.") == 1
        assert proxy.tickets == [{"round_id": r.uuid, "seq": 1, "players": 1}]

        # Release the last shot's reaction only after the banner has advanced the round.
        started, banner = asyncio.Event(), asyncio.Event()
        compose = engine._compose
        async def late_reaction(kind, *args, **kw):
            if kind == "shot":
                started.set()
                await banner.wait()
            return await compose(kind, *args, **kw)
        monkeypatch.setattr(engine, "_compose", late_reaction)
        reaction = asyncio.create_task(engine.handle_shot(credited(engine, 1, strokes=2)))
        engine._shot_tasks.add(reaction)
        await asyncio.wait_for(started.wait(), 3)
        transition = asyncio.create_task(change(1))
        await asyncio.sleep(0)
        assert r.seq == 2
        banner.set()
        await asyncio.gather(reaction, transition)
        await drained()
        assert aired[-2:] == ["A fine strike.", "That wraps it up."]

        proxy.line_text["live"] = "Here's the next tee."
        mapping = asyncio.create_task(engine._read_minimap(290, True))
        model = asyncio.create_task(engine._preshot_model(hud, "Ann", [], mapping))
        await engine.handle_preshot(PreShotEvent(hud=hud, model_task=model))
        await drained()
        assert aired[-1] == "Here's the next tee." and len(engine.state.shots) == 2
        assert reads == [((r.uuid, 1), b"map")]
        assert len(proxy.tickets) == 1
        assert all(req.headers["X-RoundLocker-Hole"] == proxy.issued[1] for req in proxy.requests)

        now = engine.ai.ticket_until + 1
        engine.ai.clock = lambda: now
        caplog.set_level("DEBUG", logger="commentator")
        calls = len(proxy.requests)
        assert await engine._complete("preshot-line", engine.live_llm, "tee", []) == "{}"
        assert await engine.speech.prepare(Line("pbp", "Next up.")) is None
        assert await engine._await_minimap(asyncio.create_task(engine._read_minimap(290, True)), False) is None
        assert "Skipping paired minimap" in caplog.text and "Minimap read failed" not in caplog.text
        assert "carried_ticket" in engine.ai.quiet and len(proxy.requests) == calls
        assert len(proxy.tickets) == 1

        # Without a primed log the LM swing can still get a local row; it can't buy a ticket.
        await engine.handle_shot(shot())
        assert engine.state.shots[-1].shot_id and len(engine.state.shots) == 3 and len(proxy.tickets) == 1
        await engine.handle_shot(credited(engine, 1))  # GSPro filed this on the old hole, not the HUD's hole 2
        assert engine.state.shots[-1].shot_id and len(proxy.tickets) == 1
        # If both exist, the stored round-file match wins over the fire's own score line.
        with monkeypatch.context() as m:
            m.setattr(engine, "_file_holes", lambda: {engine.state.shots[-1].shot_id: 1})
            await engine.handle_shot(credited(engine, 2))
            assert len(proxy.tickets) == 1
            m.setattr(engine, "_file_holes", lambda: {engine.state.shots[-1].shot_id: 2})
            await engine.handle_shot(credited(engine, 1))
        await drained()
        assert [t["seq"] for t in proxy.tickets] == [1, 2] and not engine.ai.quiet
        engine._wrapped_hole = "Hole 2"  # the scorecard aired the wrap; the banner airs the intro
        proxy.line_text["segment"] = "Now to the last tee."
        await change(2)
        await drained()
        assert aired[-1] == "Now to the last tee." and len(proxy.tickets) == 2
        assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[2]
        await engine.handle_shot(credited(engine, 3))
        await drained()
        assert len(proxy.tickets) == 3
        await change(3)
        await drained()
        assert aired[-1] == "Thanks for joining us."
        assert proxy.requests[-1].headers["X-RoundLocker-Hole"] == proxy.issued[3]
        await asyncio.gather(*engine._bg_tasks)
        assert engine.ai.hole is None and len(proxy.tickets) == 3
        assert aired.count("Welcome to the course.") == 1
    finally:
        voice.cancel()
        await asyncio.gather(voice, return_exceptions=True)
        await engine.ai.close()
        engine.store.db.close()


@pytest.mark.parametrize("null_booth", [False, True])
async def test_recording_booth_recovers_after_startup_failure_or_later_grant(proxy, null_booth):
    proxy.sync_responses.append(httpx.Response(200, json={"booth": None}) if null_booth else httpx.Response(503))
    cfg = profile_config(commentary={"enabled": True}, source={"type": "gspro_log"})
    booth = await _open_paired_engine(cfg)
    assert booth.commentary_unavailable is None and booth.health.status() == (None, [])
    assert not cloud_booth.ai_issues
    waits = []
    async def backoff(delay):
        assert not booth.commentary_on and booth.speech.muted
        reason = "No booth allowance" if null_booth else "http_503"
        assert reason in booth.commentary_unavailable and reason in cloud_booth.ai_issues[0][1]
        assert not proxy.requests and not proxy.passes and not proxy.tickets
        waits.append(delay)
    await booth._connect_booth(sleep=backoff)
    assert waits == [300 if null_booth else 1]
    assert booth.commentary_on and not booth.speech.muted and not cloud_booth.ai_issues
    assert booth.commentary_unavailable is None
    await booth.ai.close()
    booth.store.db.close()


async def test_count_both_partners_on_a_scramble_teams_shared_profile(proxy):
    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}, health={"enabled": False}))
    try:
        await booth._connect_booth()
        # The first player's drive lands before the engine has finished starting this round.
        booth.gspro.mode = "range"
        await booth.handle_shot(credited(booth, 1, "Team profile"))
        assert not proxy.tickets and booth.state.shots[-1].round_id is None
        r = booth._build_round(["Team profile"], None, {}, False)
        r.format = "scramble"
        r.sides[0].players = ["Ann", "Bob"]
        booth._start_round(r)
        await finish_background(booth)
        assert booth.state.shots[-1].round_id == r.id
        assert proxy.tickets == [{"round_id": r.uuid, "seq": 1, "players": 2}]
    finally:
        await booth.ai.close()
        booth.store.db.close()


@pytest.mark.parametrize("resume_seq", [1, 7])
async def test_late_opening_admission_and_resuming_the_same_round(proxy, resume_seq):
    cfg = profile_config(source={"type": "gspro_log", "gspro_log_truth": False}, health={"enabled": False},
                         screen={"ocr": False, "send_images": False})
    proxy.line_text = {"opener": "Welcome to the course.", "live": "A fine strike."}
    booth = await _open_paired_engine(cfg)
    hud = Hud(player_text="Ann", shot_number=1, course="Wynn", lie="Tee")
    try:
        await booth._connect_booth()
        booth.set_commentary(False)
        await booth.handle_round_start(RoundStartEvent(hud=hud))
        uuid = booth.round.uuid
        for stroke in (1, 2):
            await booth.handle_shot(credited(booth, 1, strokes=stroke))
        assert len(booth.state.shots) == 2 and not proxy.tickets and not proxy.requests
        booth.set_commentary(True)
        await finish_background(booth)
        assert proxy.tickets == [{"round_id": uuid, "seq": 1, "players": 1}]
        assert booth.store.db.execute("SELECT text FROM lines WHERE record_uuid = ? AND kind = 'opener'",
                                      (uuid,)).fetchone()[0] == "Welcome to the course."
    finally:
        await booth.ai.close()
        booth.store.db.close()

    booth = await _open_paired_engine(cfg)
    try:
        await booth._connect_booth()
        booth.gspro.first_hole, booth.gspro.current_hole = 0, resume_seq - 1
        await booth.handle_round_start(RoundStartEvent(hud=Hud(player_text="Ann", course="Wynn", shot_number=2),
                                                      joined=True))
        await finish_background(booth)
        assert (booth.round.uuid, booth.round.seq) == (uuid, resume_seq)
        assert len(proxy.tickets) == 1 and booth.ai.hole is None
        await booth.handle_shot(credited(booth, resume_seq, strokes=3))
        await finish_background(booth)
        assert [t["seq"] for t in proxy.tickets] == [1, resume_seq]
        openers = [req for req in proxy.requests if json.loads(req.content).get("role") == "opener"]
        assert len(openers) == 1 and openers[0].headers["X-RoundLocker-Hole"] == proxy.issued[1]
    finally:
        await booth.ai.close()
        booth.store.db.close()


async def test_the_proxy_client_keeps_idle_connections_for_60s(proxy, monkeypatch):
    built = []
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: built.append(kw) or real(**kw))
    session = CloudAI(cloud.startup)
    try:
        limits = built[0]["limits"]
        assert (limits.keepalive_expiry, limits.max_connections, limits.max_keepalive_connections) == (60, 100, 20)
    finally:
        await session.close()


class _Body(httpx.AsyncByteStream):
    def __init__(self, data, tail=None):
        self.data, self.tail, self.ended = data, tail, False

    async def __aiter__(self):
        yield self.data
        if self.tail == "broken":
            raise httpx.ReadError("connection lost")
        if self.tail == "stalled":
            await asyncio.sleep(60)
        self.ended = True


@pytest.mark.parametrize("tail", [None, "broken", "stalled"])
async def test_speech_reads_its_response_to_the_end_so_the_connection_is_kept(proxy, ai, monkeypatch, tail):
    from commentator.tts import shotcast_tts
    monkeypatch.setattr(shotcast_tts, "DRAIN_S", 0.05)
    ai.select("round", 1, 1)
    body = _Body(frame("A", b"\0\0") + frame("E", {"chars": 1, "cost_usd": .001}), tail)
    proxy.responses.append(httpx.Response(200, stream=body))
    served = {}
    tts = shotcast_tts.ShotcastTTS(SimpleNamespace(google_speaking_rate=1), ai)
    blocks = [b async for b in tts.stream("X", "v", served=served)]
    # the clip survives a broken or stalled tail: it's whole and already paid for
    assert len(blocks) == 1 and served["billed_chars"] == 1 and body.ended == (tail is None)
