import pytest

from commentator import cloud
from commentator.__main__ import _build_engine
from commentator.config import Config


@pytest.mark.parametrize("jev_key", [False, True])
def test_self_hosted_booth_keeps_direct_clients_and_fallbacks(tmp_path, monkeypatch, jev_key):
    from commentator.llm.ollama_client import OllamaClient
    from commentator.llm.openai_client import OpenAIClient
    from commentator.minimap import JevMinimap
    from commentator.tts.azure_tts import AzureTTS
    from commentator.tts.openai_tts import OpenAITTS
    from commentator.tts.tiered import TieredTTS

    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setenv("AZURE_SPEECH_KEY", "fake")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    if jev_key:
        pytest.importorskip("typesafe_sdk")
        monkeypatch.setenv("TYPESAFE_API_KEY", "fake")
    cfg = Config.model_validate({
        "commentary": {"enabled": True}, "source": {"type": "gspro_log"},
        "llm": {"live": {"provider": "ollama"}, "segment": {"provider": "openai"}},
        "tts": {"provider": "azure", "fallback": ["openai"]},
        "minimap": {"provider": "jev"},
    })
    original = cfg.model_dump()
    assert cloud.booth_config(cfg, None) is cfg
    booth = _build_engine(cfg)
    assert isinstance(booth.live_llm, OllamaClient)
    assert booth.flight_llm is booth.preshot_llm is booth.live_llm
    assert isinstance(booth.segment_llm, OpenAIClient)
    assert isinstance(booth.opener_llm, OpenAIClient)
    assert isinstance(booth.closer_llm, OpenAIClient)
    assert booth.news_llm is booth.closer_llm
    assert isinstance(booth.speech.tts, TieredTTS)
    assert {k: type(v) for k, v in booth.speech.tts.backends.items()} == {"azure": AzureTTS, "openai": OpenAITTS}
    if jev_key:
        from typesafe_sdk import AsyncTypeSafeClient

        assert isinstance(booth.minimap, JevMinimap)
        assert isinstance(booth.minimap._client, AsyncTypeSafeClient)
    else:
        assert booth.minimap is None  # hazards fall back to preshot
    assert cfg.model_dump() == original
    booth.store.db.close()
