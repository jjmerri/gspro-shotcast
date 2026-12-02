import asyncio
import hashlib
import json
import threading

import httpx
import pytest

from commentator import cloud, cloud_booth
from commentator.__main__ import _open_paired_engine
from commentator.cloud_ai import CloudAI, Quiet
from commentator.config import Config
from commentator.llm import build_llm
from tests.test_cloud import API, FakeAPI, mock_http, paired


LINE = {"text": '{"line":"Bon départ"}', "model": "chosen-by-account", "latency_s": 0.4,
        "usage": {"in": 51, "out": 9, "cache_read": 7, "cache_write": 3, "cost_usd": 0.00123}}


def refuse(status, code, action):
    return httpx.Response(status, json={"error": code, "action": action, "message": f"Booth: {code}"})


class Proxy:
    def __init__(self):
        self.booth = {"state": "paid", "preset": "full", "stopped": None}
        self.passes = 0
        self.finish_only = False
        self.tickets = []
        self.admissions = []
        self.requests = []
        self.responses = []
        self.sync_responses = []
        self.pass_roles = None

    def device(self, req):
        if req.url.path not in ("/api/sync", "/api/devices/ai/pass", "/api/devices/ai/holes"):
            return None
        assert req.headers[cloud.DEVICE_HEADER].startswith("a")
        assert "X-Shotcast-AI-Pass" not in req.headers
        if req.url.path == "/api/sync":
            assert threading.current_thread() is not threading.main_thread()
            if self.sync_responses:
                return self.sync_responses.pop(0)
            return httpx.Response(200, json={"booth": self.booth})
        if req.url.path.endswith("/pass"):
            assert req.content == b""
            self.passes += 1
            return httpx.Response(200, json={"pass": f"p{self.passes}", "expires_in": 600,
                                             "preset": self.booth["preset"], "finish_only": self.finish_only,
                                             **({"roles": self.pass_roles} if self.pass_roles is not None else {})})
        self.tickets.append(json.loads(req.content))
        if self.admissions:
            return self.admissions.pop(0)
        return httpx.Response(200, json={"ticket": f"t{len(self.tickets)}", "expires_in": 3600})

    def infer(self, req):
        assert str(req.url).startswith(API + "/ai/v1/")
        assert req.method == "POST" and cloud.DEVICE_HEADER not in req.headers and "authorization" not in req.headers
        assert req.headers["x-amz-content-sha256"] == hashlib.sha256(req.content).hexdigest()
        assert req.headers["content-type"] == "application/json"
        self.requests.append(req)
        if self.responses:
            return self.responses.pop(0)
        assert req.url.path == "/ai/v1/line"
        return httpx.Response(200, json=LINE)


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    backend, proxy = FakeAPI(), Proxy()
    monkeypatch.chdir(tmp_path)
    mock_http(monkeypatch, backend)
    prof = paired(backend)
    monkeypatch.setattr(cloud, "startup", prof)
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


async def test_chat_renews_a_pass_before_expiry_and_finish_only_requires_a_ticket(proxy, ai):
    now = 0
    ai.clock = lambda: now
    chat = build_llm(profile_config().llm.chat, ai=ai)
    await chat.complete_json("s", "u", {})
    now = 539
    await chat.complete_json("s", "u", {})
    assert proxy.passes == 1 and not proxy.tickets
    assert all("X-Shotcast-Hole" not in req.headers for req in proxy.requests)
    now = 540
    proxy.finish_only = True
    with pytest.raises(Quiet, match="No hole"):
        await chat.complete_json("s", "u", {})
    assert ai.finish_only and len(proxy.requests) == 2 and proxy.passes == 2
    ai.select("round", 3, 2)
    await ai.admit()
    await chat.complete_json("s", "u", {})
    assert proxy.requests[-1].headers["X-Shotcast-Hole"] == "t1"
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
    assert req.headers["X-Shotcast-Hole"] == "t1" and proxy.passes == 1
    ai.select("round", 2, 2)
    await ai.admit()
    ai.select("round", 2, 1)  # no refund or second ticket
    await client.complete_json("s", "u", {})
    assert proxy.requests[-1].headers["X-Shotcast-Hole"] == "t2"
    now = 3601
    await client.complete_json("s", "u", {})
    ai.select("round", 3, 1)
    await ai.admit()
    assert proxy.tickets == [{"round_id": "round", "seq": seq, "players": players}
                             for seq, players in [(2, 1), (2, 2), (2, 2), (3, 1)]]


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
    assert [r.headers["X-Shotcast-AI-Pass"] for r in proxy.requests] == ["p1", f"p{passes}"]
    assert all("images" not in json.loads(r.content) and r.headers["X-Shotcast-Hole"] == "t1" for r in proxy.requests)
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
    assert proxy.requests[-1].headers["X-Shotcast-Hole"] == "t1" and len(proxy.tickets) == 2
    ai.select("round", 2, 2)
    await ai.post("line", {})
    assert proxy.requests[-1].headers["X-Shotcast-Hole"] == "t3" and not cloud_booth.ai_issues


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


async def test_role_deadline_includes_retry_backoff(proxy, ai):
    ai.select("round", 1, 1)
    cfg = profile_config(llm={"closer": {"timeout_seconds": .1}})
    client = build_llm(cfg.llm.closer, ai=ai)
    limited = refuse(429, "rate_limited", "retry")
    limited.headers["Retry-After"] = "4"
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
    limited = refuse(429, "rate_limited", "retry")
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
    assert [r.headers["X-Shotcast-Hole"] for r in proxy.requests] == ["t1", "t2"]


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
    assert [r.headers["X-Shotcast-Hole"] for r in proxy.requests] == ["t1", "t2"]
    assert len(proxy.tickets) == 2


@pytest.mark.parametrize(("status", "code", "action"), [
    (422, "invalid_request", "fix"), (403, "league_suspended", "retry"), (403, "unknown-secret", "retry"),
])
async def test_other_admission_refusals_are_remembered_once(proxy, ai, caplog, status, code, action):
    proxy.admissions.append(refuse(status, code, action))
    ai.select("r", 1, 1)
    await ai.admit()
    await ai.admit()
    with pytest.raises(Quiet):
        await ai.post("line", {})
    assert len(proxy.tickets) == 1 and not proxy.requests
    assert caplog.text.count("Shotcast booth quiet:") == 1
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


async def test_malformed_refresh_does_not_expose_tokens_in_errors_logs_or_tray(proxy, ai, caplog):
    store = cloud.store()
    rec = store.read()
    rec["tokens"]["access_exp"] = 1
    store.write(rec)
    def malformed(req):
        if req.url.path.endswith("/refresh"):
            return httpx.Response(200, json={"refresh_token": "private-refresh", "access_token": "private-access"})
        return proxy.device(req)
    proxy.backend.hook = malformed
    with pytest.raises(cloud.Unreachable, match="invalid_refresh") as err:
        ai.device.access_token()
    ai.select("r", 1, 1)
    await ai.admit()
    assert "device_unavailable" in str(cloud_booth.ai_issues)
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


async def test_preset_switches_on_next_pass_and_explicit_roles_win(proxy):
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
        proxy.booth["preset"] = "full"
        ai.renew_at = 0
        await ai.post("line", {"role": "news"})
        assert booth.minimap is not None and booth.preshot_llm.cfg.vision
        proxy.pass_roles = ["chat", "speak"]
        ai.renew_at = 0
        with pytest.raises(Quiet, match="not_in_preset"):
            await ai.post("vision", {})
        assert booth.minimap is None and not booth.preshot_llm.cfg.vision
        assert len(proxy.requests) == 1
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
        assert proxy.requests[-1].headers["X-Shotcast-Hole"] == "t1"
        await ai.admit()
        assert not cloud_booth.ai_issues and ai.ticket == "t3"
    finally:
        await booth.ai.close()
        booth.store.db.close()


async def test_failed_build_closes_the_proxy_client(proxy, monkeypatch):
    seen = []
    def fail(cfg, ai):
        seen.append(ai.http)
        raise ValueError("private-build-detail")
    monkeypatch.setattr("commentator.__main__._build_paired_engine", fail)
    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}))
    assert seen[0].is_closed and "startup_failed" in booth.commentary_unavailable
    assert "private-build-detail" not in str(cloud_booth.ai_issues)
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


async def test_paired_booth_uses_only_the_proxy_and_admits_actual_play(proxy, monkeypatch):
    from commentator.llm.shotcast_client import ShotcastClient
    from commentator.cloud_vision import ProxyVision
    from commentator.hud import Hud
    from commentator.minimap import JevMinimap
    from commentator.models import HoleChangeEvent, Line, Shot, ShotEvent
    from commentator.tts.shotcast_tts import ShotcastTTS

    for key in cloud.ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    cfg = profile_config(source={"type": "gspro_log", "gspro_log_truth": False}, health={"enabled": False},
                         commentary={"enabled": True, "segments_on_hole_change": False},
                         tts={"provider": "azure", "fallback": ["openai"]})
    engine = await _open_paired_engine(cfg)
    await engine._connect_booth()
    try:
        for role in ("live", "flight", "preshot", "segment", "opener", "closer", "news", "chat"):
            client = getattr(engine, f"{role}_llm")
            assert isinstance(client, ShotcastClient) and client.role == role and client.ai is engine.ai
        assert isinstance(engine.speech.tts, ShotcastTTS) and engine.speech.tts.ai is engine.ai
        assert isinstance(engine.minimap._client, ProxyVision) and engine.minimap._client.ai is engine.ai
        assert engine.commentary_on and not proxy.tickets  # setup alone doesn't buy a hole
        assert await engine.speech.prepare(Line("pbp", "Warming up.")) is None
        assert not engine.usage.path.exists()
        r = engine._build_round(["Ann"], None, {}, False)
        engine._start_round(r)
        await asyncio.gather(*engine._bg_tasks)
        assert not proxy.tickets
        async def tee_shot():
            async with asyncio.timeout(4):
                await engine.handle_shot(ShotEvent(Shot(club="7I", carry=140), hud_hint=Hud(),
                                                    player_hint="Ann", landed=True))
                await asyncio.gather(*engine._bg_tasks)
        # A map already captured on the tee, flight and live lines all share the first admission.
        sentinel = object()
        async def read_map(reader, img, to_pin, tee):
            assert img is sentinel
            return await engine.ai.post("vision", {})
        monkeypatch.setattr(JevMinimap, "read", read_map)
        entered, release = threading.Event(), threading.Event()
        def delayed(req):
            if req.url.path.endswith("/holes") and not entered.is_set():
                entered.set()
                assert release.wait(5)
            return proxy.device(req)
        proxy.backend.hook = delayed
        # The response order doesn't matter here: the assertions are on dispatch and tickets.
        proxy.responses.extend(httpx.Response(200, json=LINE) for _ in range(6))
        mapping = asyncio.create_task(engine.minimap.read(sentinel))
        await asyncio.sleep(0)
        assert not mapping.done() and not entered.is_set()
        shot = asyncio.create_task(tee_shot())
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            calls = [asyncio.create_task(engine._complete(role, getattr(engine, f"{role}_llm"), "tee", []))
                     for role in ("live", "flight")]
            await asyncio.sleep(0)
            assert not proxy.requests and not mapping.done()
        finally:
            release.set()
        await asyncio.gather(*calls, mapping, shot)
        assert {req.url.path for req in proxy.requests} == {"/ai/v1/vision", "/ai/v1/line"}
        assert all(req.headers["X-Shotcast-Hole"] == "t1" for req in proxy.requests)
        proxy.admissions.append(refuse(403, "not_in_plan", "fix"))
        before = engine.speech._generation
        engine._add_to_round(r, "Bob", None)
        await asyncio.gather(*engine._bg_tasks)
        assert not engine.speech.muted and before == engine.speech._generation
        assert "Extra player not admitted" in cloud_booth.ai_issues[0][1]
        queued = ShotEvent(Shot(club="7I", carry=140), hud_hint=Hud(), player_hint="Ann", landed=True)
        engine._keep_buffer_frames(queued, asyncio.get_running_loop().time())
        engine.state.current_hole = "Hole 1"
        await engine.handle_hole_change(HoleChangeEvent(previous="Hole 1", current="Hole 2"))
        await engine.handle_shot(queued)  # arrived on 1, handled after the banner for 2
        await asyncio.gather(*engine._bg_tasks)
        assert not cloud_booth.ai_issues and len(proxy.tickets) == 2
        proxy.admissions.append(refuse(403, "allowance_used", "wait"))
        await tee_shot()
        assert engine.speech.muted
        cloud_booth.Uploads(cfg, cloud.startup)._health()
        tray_status = json.loads((cloud.startup.logs / cloud_booth.HEALTH).read_text())
        assert any("allowance_used" in issue["message"] for issue in tray_status["issues"])
        before = len(proxy.requests)
        monkeypatch.setattr(engine.prompt_log, "record", lambda *a, **k: pytest.fail("logged a quiet call"))
        assert await engine._complete("shot", engine.live_llm, "tee", []) == "{}" and len(proxy.requests) == before
        engine.ai.leave()
        assert not cloud_booth.ai_issues and not engine.speech.muted
        assert proxy.tickets == [{"round_id": r.uuid, "seq": seq, "players": players}
                                 for seq, players in [(1, 1), (1, 2), (2, 2)]]
    finally:
        await engine.ai.close()
        engine.store.db.close()


@pytest.mark.parametrize("null_booth", [False, True])
async def test_recording_booth_recovers_after_startup_failure_or_later_grant(proxy, null_booth):
    proxy.sync_responses.append(httpx.Response(200, json={"booth": None}) if null_booth else httpx.Response(503))
    cfg = profile_config(commentary={"enabled": True}, source={"type": "gspro_log"})
    booth = await _open_paired_engine(cfg)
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


@pytest.mark.parametrize(("game", "expected"), [("scramble", 2), ("alternate", 1)])
async def test_count_people_known_to_the_round_but_only_one_for_alternate_shared_profile(proxy, game, expected):
    booth = await _open_paired_engine(profile_config(source={"type": "gspro_log"}, health={"enabled": False}))
    try:
        await booth._connect_booth()
        r = booth._build_round(["Team profile"], None, {}, False)
        booth._start_round(r)
        r.format = game
        r.sides[0].players = ["Ann", "Bob"]
        booth._confirm(r)
        await asyncio.gather(*booth._bg_tasks)
        assert proxy.tickets == [{"round_id": r.uuid, "seq": 1, "players": expected}]
    finally:
        await booth.ai.close()
        booth.store.db.close()
