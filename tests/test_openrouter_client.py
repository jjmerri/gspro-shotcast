import asyncio
import json

import httpx
import pytest

from commentator.config import LLMConfig
from commentator.llm import build_llm
from commentator.llm.openrouter_client import OpenRouterClient
from commentator.llm.schema import _union_count
from commentator.prompts import preshot_branch_schema
from commentator.usage import UsageLog, estimate_cost


def _client(monkeypatch, reply=None, **cfg):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    c = build_llm(LLMConfig(provider="openrouter", **cfg))
    assert isinstance(c, OpenRouterClient)
    sent = []

    def handle(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=reply or {
            "choices": [{"finish_reason": "stop", "message": {"content": '{"lines": []}'}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.0012,
                      "prompt_tokens_details": {"cached_tokens": 80, "cache_write_tokens": 0}}})

    c._http = httpx.AsyncClient(base_url="https://openrouter.test/api/v1", transport=httpx.MockTransport(handle))
    return c, sent


def test_request_carries_routing_reasoning_and_strict_schema(monkeypatch):
    c, sent = _client(monkeypatch, model="openai/gpt-6-luna", effort="none", service_tier="fast",
                      openrouter={"order": ["openai"], "require_parameters": True})
    r = asyncio.run(c.complete_json("sys", "user", {"type": "object"}))
    body = sent[0]
    assert body["model"] == "openai/gpt-6-luna"
    assert body["provider"] == {"order": ["openai"], "require_parameters": True}
    assert body["reasoning"] == {"effort": "none", "exclude": True}
    assert body["service_tier"] == "fast"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert "temperature" not in body and "cache_control" not in body["messages"][0]["content"][0]
    assert (r.text, r.input_tokens, r.cache_read_tokens, r.cost_usd) == ('{"lines": []}', 100, 80, 0.0012)


def test_service_tier_is_sent_only_when_set(monkeypatch):
    c, sent = _client(monkeypatch, model="openai/gpt-6-luna")
    asyncio.run(c.complete_json("sys", "user", {"type": "object"}))
    assert "service_tier" not in sent[0] and "provider" not in sent[0]


def test_claude_caches_the_system_prompt_and_fits_its_union_limit(monkeypatch):
    c, sent = _client(monkeypatch, model="anthropic/claude-haiku-5.5", effort="low")
    asyncio.run(c.complete_json("sys", "user", preshot_branch_schema(["Nigel", "Duke"])))
    assert sent[0]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert _union_count(sent[0]["response_format"]["json_schema"]["schema"]) == 0
    asyncio.run(c.complete_json("sys", "user", {"type": "object"}, cache=False))
    assert "cache_control" not in sent[1]["messages"][0]["content"][0]


def test_openai_skips_caching_when_asked(monkeypatch):
    c, sent = _client(monkeypatch, model="openai/gpt-6.2-sol")
    asyncio.run(c.complete_json("sys", "user", {"type": "object"}, cache=False))
    assert sent[0]["prompt_cache_options"] == {"mode": "explicit"}


def test_images_go_only_to_a_vision_model(monkeypatch):
    c, sent = _client(monkeypatch, model="anthropic/claude-haiku-5.5", vision=True)
    asyncio.run(c.complete_json("sys", "user", {"type": "object"}, images=[b"jpg"]))
    assert [p["type"] for p in sent[0]["messages"][1]["content"]] == ["text", "image_url"]


def test_cut_off_reply_is_silence(monkeypatch):
    c, _ = _client(monkeypatch, model="openai/gpt-6-luna", reply={
        "choices": [{"finish_reason": "length", "message": {"content": '{"lines": ['}}], "usage": {}})
    assert asyncio.run(c.complete_json("sys", "user", {"type": "object"})).text == ""


def test_text_after_the_json_reply_is_dropped(monkeypatch):
    # Seen live: openai/gpt-6-luna via OpenRouter ran on past its strict-schema reply.
    junk = '{"lines": [{"speaker": "pbp", "text": "ready"}]} રાજકોટ\n\n{"lines": [{"spe'
    c, _ = _client(monkeypatch, model="openai/gpt-6-luna", reply={
        "choices": [{"finish_reason": "stop", "message": {"content": junk}}], "usage": {}})
    assert asyncio.run(c.complete_json("sys", "user", {"type": "object"})).text == \
        '{"lines": [{"speaker": "pbp", "text": "ready"}]}'


def test_own_provider_key_bills_the_providers_cost_too(monkeypatch):
    c, _ = _client(monkeypatch, model="openai/gpt-6-luna", reply={
        "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
        "usage": {"cost": 0.0001, "is_byok": True, "cost_details": {"upstream_inference_cost": 0.002}}})
    assert asyncio.run(c.complete_json("sys", "user", {"type": "object"})).cost_usd == pytest.approx(0.0021)


def test_usage_logs_what_openrouter_billed(monkeypatch, tmp_path):
    c, _ = _client(monkeypatch, model="openai/gpt-6-luna")
    log = UsageLog(str(tmp_path))
    log.record("live", c, asyncio.run(c.complete_json("sys", "user", {"type": "object"})))
    row = json.loads((tmp_path / "usage.jsonl").read_text())
    assert row["provider"] == "openrouter" and row["cost_usd"] == row["est_cost_usd"] == 0.0012


def test_unbilled_call_is_estimated_from_the_vendors_price():
    r = {"input_tokens": 1_000_000, "output_tokens": 0}
    assert estimate_cost("openai/gpt-6-luna:nitro", r) == estimate_cost("gpt-6-luna", r) > 0
    assert estimate_cost("anthropic/claude-haiku-5.5", r) == estimate_cost("claude-haiku-5-5", r) > 0
    cached = {"input_tokens": 1_000_000, "cache_read_tokens": 1_000_000, "output_tokens": 0}
    assert estimate_cost("anthropic/claude-haiku-5.5", cached) == estimate_cost(
        "claude-haiku-5-5", {**cached, "input_tokens": 0})
    # Repricing an OpenRouter row as the direct model (cost --as-model) counts it the same way.
    assert estimate_cost("claude-haiku-5-5", {**cached, "provider": "openrouter"}) == estimate_cost(
        "claude-haiku-5-5", {**cached, "input_tokens": 0})
    # A direct Anthropic row priced by an OpenRouter id keeps its uncached input.
    direct = {**cached, "input_tokens": 400, "provider": "anthropic"}
    assert estimate_cost("anthropic/claude-haiku-5.5", direct) == estimate_cost("claude-haiku-5-5", direct)
