import asyncio
import hashlib
import json

import httpx
import pytest

from commentator import cloud, cloud_booth
from commentator.__main__ import _build_engine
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

    def device(self, req):
        if req.url.path not in ("/api/sync", "/api/devices/ai/pass", "/api/devices/ai/holes"):
            return None
        assert req.headers[cloud.DEVICE_HEADER].startswith("a")
        assert "X-Shotcast-AI-Pass" not in req.headers
        if req.url.path == "/api/sync":
            return httpx.Response(200, json={"booth": self.booth})
        if req.url.path.endswith("/pass"):
            assert req.content == b""
            self.passes += 1
            return httpx.Response(200, json={"pass": f"p{self.passes}", "expires_in": 600,
                                             "finish_only": self.finish_only})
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
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**(kw | {"transport": httpx.MockTransport(proxy.infer)})))
    return proxy


@pytest.fixture
async def ai(proxy):
    session = CloudAI.open(cloud.startup)
    try:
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
async def test_refused_roster_increase_silences_all_calls_until_next_hole(proxy, ai, status, code, action):
    ai.select("round", 1, 1)
    await ai.admit()
    ai.select("round", 1, 2)
    proxy.admissions.append(refuse(status, code, action))
    await ai.admit()
    assert code in cloud_booth.ai_issues[0][1]
    for path in ("line", "vision", "speak"):
        with pytest.raises(Quiet, match=code):
            await ai.post(path, {}, chat=path == "line")
    assert not proxy.requests and not proxy.passes and len(proxy.tickets) == 2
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


def frame(kind, value):
    payload = value if isinstance(value, bytes) else json.dumps(value).encode()
    return kind.encode() + len(payload).to_bytes(4, "big") + payload


@pytest.mark.parametrize("broken", [False, True])
async def test_speech_plays_first_block_before_terminal_frame_and_records_receipt(proxy, ai, broken):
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
            yield (frame("X", {"error": "provider_error", "message": "interrupted"}) if broken else
                   frame("E", {"chars": 8, "audio_s": 0.1, "cost_usd": 0.00024}))

    proxy.responses.append(httpx.Response(200, stream=Chunks()))
    ai.select("r", 1, 1)
    cfg = profile_config(tts={"stream": False, "google_voices": {"color": "en-US-Chirp3-HD-Charon"}})
    queue = SpeechQueue(cfg, build_tts(cfg.tts, ai=ai))
    queue.usage = UsageLog(cfg.log_dir)
    ok, clip = await queue._synthesize(Line("color", "Bonjour"), live=True)
    assert ok and isinstance(clip, StreamedAudio) and clip.sample_rate == 24000
    assert clip.started.is_set() and not clip.finished.is_set() and clip.prebuffer == 0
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
        assert row["outcome"] != "ok" and "cost_usd" not in row and row["chars"] == 7
        assert row["est_cost_usd"] == 0.00021  # estimated by Google characters when there's no receipt
    else:
        assert row["outcome"] == "ok" and row["chars"] == 8
        assert row["cost_usd"] == row["est_cost_usd"] == 0.00024


async def test_minimap_sends_whole_side_in_one_request_and_parses_answers(proxy, ai):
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
        "answers": {"water": {"type": "noul", "noul": 0.9}, "sand": {"type": "noul", "noul": 0.3}},
        "usage": {"in": 32, "out": 5, "cost_usd": 0.001}, "model": "jev-preset", "latency_s": .3}))
    answers = await reader._ask("unused", state, qs)
    req, = proxy.requests
    assert req.url.path == "/ai/v1/vision"
    assert json.loads(req.content) == {"state": {k: str(v) for k, v in state.items()}, "assets": _inline_assets(state),
                                       "questions": {k: {"type": "noul", "instructions": v.instructions} for k, v in qs.items()}}
    assert isinstance(answers["water"], sdk.NoulAnswer) and answers["water"].noul == .9
    usage = json.loads(reader.usage.path.read_text())
    assert usage["cost_usd"] == usage["est_cost_usd"] == .001
    assert (usage["provider"], usage["model"], usage["input_tokens"], usage["output_tokens"]) == ("shotcast", "jev-preset", 32, 5)


async def test_paired_booth_uses_only_the_proxy_and_admits_actual_play(proxy, monkeypatch):
    from commentator.llm.shotcast_client import ShotcastClient
    from commentator.cloud_vision import ProxyVision
    from commentator.models import HoleChangeEvent
    from commentator.tts.shotcast_tts import ShotcastTTS

    for key in cloud.ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    cfg = profile_config(source={"type": "gspro_log"}, health={"enabled": False},
                         commentary={"enabled": True, "segments_on_hole_change": False},
                         tts={"provider": "azure", "fallback": ["openai"]})
    engine = _build_engine(cfg)
    try:
        for role in ("live", "flight", "preshot", "segment", "opener", "closer", "news", "chat"):
            client = getattr(engine, f"{role}_llm")
            assert isinstance(client, ShotcastClient) and client.role == role and client.ai is engine.ai
        assert isinstance(engine.speech.tts, ShotcastTTS) and engine.speech.tts.ai is engine.ai
        assert isinstance(engine.minimap._client, ProxyVision) and engine.minimap._client.ai is engine.ai
        assert engine.commentary_on and not proxy.tickets  # setup alone doesn't buy a hole
        r = engine._build_round(["Ann"], None, {}, False)
        engine._start_round(r)
        await asyncio.gather(*engine._bg_tasks)
        proxy.admissions.append(refuse(403, "allowance_used", "wait"))
        engine._add_to_round(r, "Bob", None)
        await asyncio.gather(*engine._bg_tasks)
        assert engine.speech.muted and "allowance_used" in cloud_booth.ai_issues[0][1]
        cloud_booth.Uploads(cfg, cloud.startup)._health()
        tray_status = json.loads((cloud.startup.logs / cloud_booth.HEALTH).read_text())
        assert any("allowance_used" in issue["message"] for issue in tray_status["issues"])
        assert await engine._complete("shot", engine.live_llm, "tee", []) == "{}" and not proxy.requests
        engine.state.current_hole = "Hole 1"
        await engine.handle_hole_change(HoleChangeEvent(previous="Hole 1", current="Hole 2"))
        await asyncio.gather(*engine._bg_tasks)
        assert not engine.speech.muted and not cloud_booth.ai_issues
        assert proxy.tickets == [{"round_id": r.uuid, "seq": seq, "players": players}
                                 for seq, players in [(1, 1), (1, 2), (2, 2)]]
    finally:
        await engine.ai.close()
        engine.store.db.close()


def test_no_account_booth_builds_recording_only_and_explains_why(proxy):
    proxy.booth = None
    cfg = profile_config(commentary={"enabled": True}, source={"type": "gspro_log"})
    booth = _build_engine(cfg)
    assert not booth.commentary_on and "No booth allowance" in booth.commentary_unavailable
    assert cloud_booth.ai_issues and not proxy.requests and not proxy.passes and not proxy.tickets
    booth.store.db.close()
