import asyncio
import io
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from commentator import booth_check, booth_presets, booth_ui, dotenv, tray
from commentator.config import Config


@pytest.fixture(autouse=True)
def system_env(monkeypatch):
    """The environment the system set (what dotenv.reload_env puts back), started empty here."""
    system = {}
    monkeypatch.setattr(dotenv, "_SYSTEM", system)
    monkeypatch.setattr(dotenv, "_from_files", set())
    return system


def config(**data) -> Config:
    return Config.model_validate(data)


DEFAULT = {"llm": {"live": {"provider": "openai", "model": "gpt-6-luna"},
                   "preshot": {"provider": "anthropic", "model": "claude-haiku-5-5", "vision": True}}}


def test_the_default_setup_needs_both_keys_and_says_what_each_is_for():
    needs = {n.key: n for n in booth_check.needs(config(**DEFAULT))}
    assert set(needs) == {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
    assert needs["ANTHROPIC_API_KEY"].uses == ("setup lines",)
    assert "voices" in needs["OPENAI_API_KEY"].uses and "live lines" in needs["OPENAI_API_KEY"].uses


def test_missing_lists_every_key_at_once_with_fallback_voices_and_jev_optional():
    cfg = config(**DEFAULT, tts={"provider": "google", "fallback": ["azure"]},
                 minimap={"provider": "jev"})
    gaps = booth_check.missing(cfg, {"OPENAI_API_KEY": "sk"}, logins=False)
    assert [(n.key, n.required) for n in gaps] == [
        ("ANTHROPIC_API_KEY", True), ("GOOGLE_TTS_API_KEY", True), ("AZURE_SPEECH_KEY", True),
        ("TYPESAFE_API_KEY", False)]
    assert booth_check.missing(cfg, {"OPENAI_API_KEY": "sk", "ANTHROPIC_API_KEY": " "}, logins=False)[0].key \
        == "ANTHROPIC_API_KEY"   # (blank isn't set)


def test_local_models_and_voices_need_no_keys():
    cfg = config(llm={"live": {"provider": "ollama", "model": "qwen3:8b"}}, tts={"provider": "kokoro"})
    assert booth_check.needs(cfg) == []


def test_every_line_canned_needs_no_model_key_and_the_voice_only_when_it_speaks_them():
    cheapest = config(**DEFAULT, canned={"preset": "cheapest"})
    assert [(n.key, n.uses, n.required) for n in booth_check.needs(cheapest)] == [
        ("OPENAI_API_KEY", ("voices",), False)]
    live = config(**DEFAULT, canned={"preset": "cheapest", "voice": "live"})
    assert [(n.key, n.required) for n in booth_check.needs(live)] == [("OPENAI_API_KEY", True)]
    assert "TYPESAFE_API_KEY" not in {n.key for n in booth_check.needs(
        config(**DEFAULT, canned={"preset": "cheapest"}, minimap={"provider": "jev"}))}
    assert {n.key for n in booth_check.needs(config(**DEFAULT, canned={"preset": "cheaper"}))} \
        == {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}


def test_a_booth_that_cant_start_names_every_missing_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(booth_check, "_anthropic_login", lambda: False)
    reason = booth_check.unavailable_reason(config(**DEFAULT), RuntimeError("OPENAI_API_KEY is not set"))
    assert "OPENAI_API_KEY" in reason and "ANTHROPIC_API_KEY" in reason and "Set up the AI booth" in reason
    monkeypatch.setenv("OPENAI_API_KEY", "sk")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk")
    assert booth_check.unavailable_reason(config(**DEFAULT), RuntimeError("boom")) == "boom"


def _http_error(code: int, body: str = "") -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://api.example.com")
    return httpx.HTTPStatusError("bad", request=req, response=httpx.Response(code, text=body, request=req))


@pytest.mark.parametrize("exc, provider, words, url", [
    (_http_error(401), "openai", "turned the key down", "https://platform.openai.com/api-keys"),
    (_http_error(429, '{"error": {"code": "insufficient_quota"}}'), "openai", "no credit",
     booth_check.BILLING_URLS["openai"]),
    (type("APIStatusError", (Exception,), {"status_code": 400})(
        "Your credit balance is too low to access the Anthropic API"), "anthropic", "no credit",
     booth_check.BILLING_URLS["anthropic"]),
    (_http_error(404, "model not found"), "openai", "doesn't offer the model", None),
    (httpx.ConnectError("Connection refused"), "ollama", "Couldn't reach Ollama", "https://ollama.com/download"),
    (RuntimeError("OPENAI_API_KEY is not set"), "openai", "No key", None),
])
def test_errors_are_explained_with_the_fix(exc, provider, words, url):
    r = booth_check.explain(exc, provider, booth_check.MODEL_KEYS.get(provider), "m")
    assert r.ok is False and words in r.detail and r.url == url


class FakeLLM:
    def __init__(self, cfg, fail=None):
        self.cfg, self.fail, self.images = cfg, fail, None

    async def complete_json(self, system, user, schema, images=None, cache=True):
        self.images = images
        if self.fail:
            raise self.fail
        return SimpleNamespace(text='{"lines": [{"speaker": "pbp", "text": "Hello from the booth."}]}')


class FakeTTS:
    def __init__(self):
        self.said = []

    async def synthesize(self, text, voice, instructions=None):
        self.said.append((text, voice))
        return SimpleNamespace(samples=[0.0], sample_rate=24000)


def test_the_test_tries_each_model_once_then_both_voices_out_loud():
    built, played, tts = [], [], FakeTTS()

    def build(llm):
        client = FakeLLM(llm, _http_error(401) if llm.provider == "anthropic" else None)
        built.append(client)
        return client

    async def play(audio):
        played.append(audio)
    seen = []
    results = asyncio.run(booth_check.test(config(**DEFAULT, screen={"send_images": True}), seen.append, play=play,
                                           build=build, make=lambda cfg, provider: tts))
    assert seen == results
    by_title = {r.title.split(":")[0]: r for r in results}
    assert by_title["Setup lines"].ok is False and by_title["Setup lines"].key == "ANTHROPIC_API_KEY"
    assert any(r.ok and "Hello from the booth" in r.detail for r in results)
    assert next(c for c in built if c.cfg.vision).images   # (a vision model gets a picture)
    assert [s[1] for s in tts.said] == ["fable", "ballad"] and len(played) == 2
    assert not any(r.extra.get("chime") for r in results)


def test_a_paired_test_plays_a_chime_and_skips_the_models():
    played = []

    async def play(audio):
        played.append(audio)
    results = asyncio.run(booth_check.test(config(), lambda r: None, paired=True, play=play,
                                           build=lambda llm: pytest.fail("no models paired")))
    assert results[-1].extra.get("chime") and len(played) == 1


@pytest.mark.parametrize("text", [p.id for p in booth_presets.TEXT])
@pytest.mark.parametrize("voice", [p.id for p in booth_presets.VOICES])
def test_each_setup_needs_just_the_keys_it_says(text, voice):
    base = "llm:\n  segment: {provider: openai, model: x}\ntts:\n  provider: google\n  fallback: [azure]\n" \
           + ("minimap:\n  provider: jev\n" if text == "ollama" else "")   # (the local one sends nothing out)
    cfg = Config.model_validate(yaml.safe_load(booth_presets.apply(base, text, voice, "eastus")))
    assert sorted(n.key for n in booth_check.needs(cfg)) == sorted(booth_presets.keys(text, voice))
    assert cfg.commentary.enabled and cfg.llm.segment is None and not cfg.tts.fallback


def test_saving_a_setup_keeps_the_old_config_and_sets_the_keys(tmp_path, monkeypatch):
    from commentator.booth_ui import save_setup

    (tmp_path / "config.yaml").write_text("# mine\ncommentary:\n  enabled: false\n", encoding="utf-8")
    (tmp_path / ".env").write_text("NTFY_TOPIC=t\nAZURE_SPEECH_KEY=old\n", encoding="utf-8")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("AZURE_SPEECH_KEY", raising=False)
    dotenv.load_env(tmp_path / ".env")
    save_setup(tmp_path, "anthropic", "azure", {"ANTHROPIC_API_KEY": "sk-ant", "AZURE_SPEECH_KEY": ""}, "westus")
    assert (tmp_path / "config.before-setup.yaml.bak").read_text(encoding="utf-8").startswith("# mine")
    cfg = Config.model_validate(yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8")))
    assert cfg.llm.live.provider == "anthropic" and cfg.tts.azure_region == "westus" and cfg.commentary.enabled
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "ANTHROPIC_API_KEY=sk-ant" in env and "NTFY_TOPIC=t" in env and "old" not in env   # (cleared)
    import os
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant" and "AZURE_SPEECH_KEY" not in os.environ


def _tray(tmp_path, **more):
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({**DEFAULT, "commentary": {"enabled": False}}),
                                          encoding="utf-8")
    app = SimpleNamespace(home=tmp_path, cloud=None, web_settings=lambda: None, cfg=config(**DEFAULT),
                          setup=[], restarted=[], asked=[], **more)
    app._commentary_on = lambda: tray.Tray._commentary_on(app)
    app.settings_saved = lambda: setattr(app, "cfg", Config.model_validate(
        yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))))
    app.setup_booth = lambda *_: app.setup.append(1)
    app.restart_booth = lambda *_: app.restarted.append(1)
    app._missing_keys = lambda: tray.Tray._missing_keys(app)
    app.reread_files = lambda: tray.Tray.reread_files(app)
    app.reread_env = lambda: tray.Tray.reread_env(app)
    app._refresh = lambda: None
    return app


def test_turning_the_booth_on_without_its_keys_opens_the_setup(tmp_path, monkeypatch, system_env):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk")
    system_env["OPENAI_API_KEY"] = "sk"
    monkeypatch.setattr(booth_check, "_anthropic_login", lambda: False)
    app = _tray(tmp_path)
    tray.Tray.toggle_commentary(app)
    assert app.setup == [1] and app.restarted == [1] and app._asked_keys == {"ANTHROPIC_API_KEY"}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk")
    system_env["ANTHROPIC_API_KEY"] = "sk"
    tray.Tray.toggle_commentary(app)   # off
    tray.Tray.toggle_commentary(app)   # on, keys all there
    assert app.setup == [1] and len(app.restarted) == 3


def test_keys_and_config_edited_by_hand_count_without_restarting_the_tray(tmp_path, monkeypatch, system_env):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk")
    system_env["OPENAI_API_KEY"] = "sk"
    monkeypatch.setattr(booth_check, "_anthropic_login", lambda: False)
    app = _tray(tmp_path)
    assert [n.key for n in tray.Tray._missing_keys(app)] == ["ANTHROPIC_API_KEY"]
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-ant\nOPENAI_API_KEY=mine\n", encoding="utf-8")
    assert tray.Tray._missing_keys(app) == []
    import os
    (tmp_path / ".env").write_text("", encoding="utf-8")   # (both taken out again)
    assert [n.key for n in tray.Tray._missing_keys(app)] == ["ANTHROPIC_API_KEY"]
    assert os.environ["OPENAI_API_KEY"] == "sk"   # (the system's again)
    (tmp_path / "config.yaml").write_text("llm: [", encoding="utf-8")
    assert "config.yaml couldn't be read" in tray.Tray.reread_files(app)
    (tmp_path / ".env").write_text("K=v", encoding="utf-16")
    assert tray.Tray.reread_files(app).startswith(".env couldn't be read")


def test_a_replaced_test_plays_nothing_more():
    played, stop = [], []

    async def play(audio):
        played.append(audio)
        stop.append(1)   # (closed while the first commentator spoke)
    results = asyncio.run(booth_check.test(config(), lambda r: None, play=play, cancelled=lambda: bool(stop),
                                           build=lambda llm: FakeLLM(llm), make=lambda cfg, p: FakeTTS()))
    assert len(played) == 1 and not any(r.extra.get("chime") for r in results)


class StreamingTTS(FakeTTS):
    remote, stream_sample_rate = True, 24_000

    async def stream(self, text, voice, instructions=None):
        raise RuntimeError("streaming refused")
        yield


def test_every_line_canned_in_the_packs_voices_skips_a_voice_with_no_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    made = []
    results = asyncio.run(booth_check.test(config(canned={"preset": "cheapest"}), lambda r: None, play=_quiet,
                                           build=lambda llm: FakeLLM(llm), make=lambda c, p: made.append(p)))
    voices = next(r for r in results if r.title.startswith("Voices"))
    assert voices.ok is None and "Not needed" in voices.detail and made == []
    assert all(r.ok is not False for r in results)


def test_a_streamed_voice_is_tested_streaming_as_the_booth_uses_it():
    results = asyncio.run(booth_check.test(config(), lambda r: None, play=_quiet, build=lambda llm: FakeLLM(llm),
                                           make=lambda c, p: StreamingTTS()))
    voices = next(r for r in results if r.title.startswith("Voices"))
    assert voices.ok is False and "streaming refused" in voices.detail
    calm = config(tts={"stream": False})
    results = asyncio.run(booth_check.test(calm, lambda r: None, play=_quiet, build=lambda llm: FakeLLM(llm),
                                           make=lambda c, p: StreamingTTS()))
    assert next(r for r in results if r.title.startswith("Voices")).ok is True


class FakeJev:
    def __init__(self, error=None):
        self.error, self.asked = error, []

    async def system_one(self, **kw):
        self.asked.append(kw)
        if self.error:
            raise self.error
        return SimpleNamespace(answers={})


def test_jev_is_tested_when_it_reads_the_minimap_and_a_failure_doesnt_fail_the_booth():
    pytest.importorskip("typesafe_sdk")
    cfg = config(minimap={"provider": "jev"})

    def run(jev):
        return asyncio.run(booth_check.test(cfg, lambda r: None, play=_quiet, build=lambda llm: FakeLLM(llm),
                                            make=lambda c, p: FakeTTS(), jev=jev))
    jev = FakeJev()
    ok = next(r for r in run(jev) if r.title.startswith("Jev"))
    assert ok.ok is True and {a["model"] for a in jev.asked} == {cfg.minimap.model, cfg.minimap.box_model}
    from PIL import Image
    from commentator.minimap import MIN_SIDE
    assert min(Image.open(io.BytesIO(jev.asked[0]["state"]["map"].data)).size) >= MIN_SIDE   # (Jev's smallest)
    class BoxlessJev(FakeJev):
        async def system_one(self, **kw):
            if kw["model"] == cfg.minimap.box_model:
                raise _http_error(404, "model not found")
            return await super().system_one(**kw)
    cfg.minimap.box_model = "jev-box-gone"
    gone = next(r for r in run(BoxlessJev()) if r.title.startswith("Jev"))
    assert gone.ok is None and "jev-box-gone" in gone.detail
    bad = next(r for r in run(FakeJev(_http_error(401))) if r.title.startswith("Jev"))
    assert bad.ok is None and bad.key == "TYPESAFE_API_KEY" and "still talks" in bad.detail
    cfg = config()   # (minimap read by the preshot model: no Jev)
    assert not any(r.title.startswith("Jev") for r in run(pytest.fail))


async def _quiet(audio):
    pass


def test_a_ready_booth_missing_keys_asks_once_for_each_set(tmp_path, monkeypatch, system_env):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk")
    system_env["OPENAI_API_KEY"] = "sk"
    monkeypatch.setattr(booth_check, "_anthropic_login", lambda: False)
    app = _tray(tmp_path)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({**DEFAULT}), encoding="utf-8")
    app.ui = SimpleNamespace(ok=True, choose=lambda text, choices: app.asked.append(text) or 0)
    tray.Tray.ask_for_keys(app)
    tray.Tray.ask_for_keys(app)
    assert len(app.asked) == 1 and "ANTHROPIC_API_KEY" in app.asked[0] and app.setup == [1]
    monkeypatch.delenv("OPENAI_API_KEY")
    del system_env["OPENAI_API_KEY"]
    tray.Tray.ask_for_keys(app)
    assert len(app.asked) == 2


@pytest.mark.parametrize("between, restarted", [(False, [1]), (None, [])])
def test_turning_the_booth_off_from_the_missing_keys_prompt_stops_it_asking(tmp_path, monkeypatch, system_env,
                                                                         between, restarted):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    system_env.pop("OPENAI_API_KEY", None)
    monkeypatch.setattr(booth_check, "_anthropic_login", lambda: False)
    app = _tray(tmp_path, booth=SimpleNamespace(state="running", launched=0.0, proc=None,
                                                _lock=__import__("threading").RLock()))
    app.booth.restart = lambda: app.restarted.append(1)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({**DEFAULT}), encoding="utf-8")
    app.ui = SimpleNamespace(ok=True, choose=lambda text, choices: app.asked.append(text) or 1)
    app.outside_booth = lambda: False
    app.round_in_progress = lambda since=None: between
    app.commentary_off = lambda: tray.Tray.commentary_off(app)
    app.restart_if_between_rounds = lambda: tray.Tray.restart_if_between_rounds(app)
    app.restart_unchanged = lambda proc: tray.Tray.restart_unchanged(app, proc)
    app._quit_lock, app._stop = __import__("threading").Lock(), __import__("threading").Event()
    tray.Tray.ask_for_keys(app)
    assert not app._commentary_on() and app.setup == [] and app.restarted == restarted
    app._asked_keys = None   # (as after RoundLocker restarts)
    tray.Tray.ask_for_keys(app)
    assert len(app.asked) == 1


def test_an_anthropic_auth_header_counts_as_a_login():
    assert booth_check.has_credentials(SimpleNamespace(api_key=None, default_headers={"Authorization": "Bearer x"}))
    assert not booth_check.has_credentials(SimpleNamespace(api_key=None, default_headers={"Authorization": ""}))
    assert not booth_check.has_credentials(SimpleNamespace(api_key="   ", auth_token=None, credentials=None))


def test_restarting_with_an_unreadable_env_keeps_the_running_booth(tmp_path):
    app = _tray(tmp_path, booth=SimpleNamespace(state="running", restart=lambda: pytest.fail("stopped it")),
                info=lambda text: app.asked.append(text))
    app.reread_env = lambda: tray.Tray.reread_env(app)
    (tmp_path / ".env").write_text("K=v", encoding="utf-16")
    tray.Tray.restart_booth(app)
    assert ".env couldn't be read" in app.asked[0]


def test_a_blank_anthropic_token_isnt_a_login(monkeypatch):
    from anthropic import AsyncAnthropic

    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_CUSTOM_HEADERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "   ")
    assert not booth_check.has_credentials(AsyncAnthropic())
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    assert booth_check.has_credentials(AsyncAnthropic())


def test_google_and_azure_refusals_point_at_their_keys():
    from google.api_core.exceptions import PermissionDenied

    from commentator.tts.azure_tts import AzureSpeechError, QuotaExhausted

    google = booth_check.explain(PermissionDenied("API key not valid"), "google", "GOOGLE_TTS_API_KEY")
    azure = booth_check.explain(AzureSpeechError("Azure Speech 401: ", 401), "azure", "AZURE_SPEECH_KEY")
    assert google.key == "GOOGLE_TTS_API_KEY" and azure.key == "AZURE_SPEECH_KEY" and "turned the key down" in azure.detail
    spent = booth_check.explain(QuotaExhausted("Azure Speech 403: Out of call volume quota", 403), "azure",
                                "AZURE_SPEECH_KEY")
    denied = booth_check.explain(QuotaExhausted("Azure Speech 403: Forbidden", 403), "azure", "AZURE_SPEECH_KEY")
    assert "allowance" in spent.detail and "allowance" not in denied.detail and denied.key == "AZURE_SPEECH_KEY"


def test_an_azure_region_is_only_a_region():
    from pydantic import ValidationError

    from commentator.config import azure_region_name

    assert Config.model_validate({"tts": {"azure_region": "East US"}}).tts.azure_region == "eastus"
    assert azure_region_name("  ") == "eastus"
    assert Config.model_validate(yaml.safe_load("tts:\n  azure_region:\n")).tts.azure_region == "eastus"
    with pytest.raises(ValidationError):
        Config.model_validate({"tts": {"azure_region": "evil.example/"}})


def test_a_model_gets_a_picture_only_when_the_booth_sends_screenshots():
    built = []

    def build(llm):
        built.append(FakeLLM(llm))
        return built[-1]
    asyncio.run(booth_check.test(config(**DEFAULT), lambda r: None, play=_quiet, build=build,
                                 make=lambda c, p: FakeTTS()))
    assert built and not any(c.images for c in built)


def test_a_spent_free_voice_that_hands_over_to_a_working_paid_one_doesnt_fail_the_booth():
    from commentator.tts.azure_tts import QuotaExhausted

    class Spent(FakeTTS):
        async def synthesize(self, text, voice, instructions=None):
            raise QuotaExhausted("Azure Speech 403: Out of call volume quota", 403)
    cfg = config(tts={"provider": "azure", "fallback": ["google"], "paid": "google", "stream": False})
    voices = {"azure": Spent(), "google": FakeTTS()}
    told = []
    results = asyncio.run(booth_check.test(cfg, told.append, play=_quiet, build=lambda llm: FakeLLM(llm),
                                           make=lambda c, p: voices[p]))
    azure = next(r for r in told if r.title == "Voices: Azure")
    assert azure.ok is None and "hands over to Google" in azure.detail and told == results
    unpaid = config(tts={"provider": "azure", "fallback": ["google"], "stream": False})   # (paid: azure itself)
    results = asyncio.run(booth_check.test(unpaid, lambda r: None, play=_quiet, build=lambda llm: FakeLLM(llm),
                                           make=lambda c, p: voices[p]))
    assert next(r for r in results if r.title == "Voices: Azure").ok is False
    voices["google"] = Spent()
    results = asyncio.run(booth_check.test(cfg, lambda r: None, play=_quiet, build=lambda llm: FakeLLM(llm),
                                           make=lambda c, p: voices[p]))
    assert next(r for r in results if r.title == "Voices: Azure").ok is False


def test_a_plain_azure_denial_fails_even_with_a_working_paid_voice():
    from commentator.tts.azure_tts import QuotaExhausted

    class Denied(FakeTTS):
        async def synthesize(self, text, voice, instructions=None):
            raise QuotaExhausted("Azure Speech 403: Forbidden", 403)
    cfg = config(tts={"provider": "azure", "fallback": ["google"], "paid": "google", "stream": False})
    voices = {"azure": Denied(), "google": FakeTTS()}
    results = asyncio.run(booth_check.test(cfg, lambda r: None, play=_quiet, build=lambda llm: FakeLLM(llm),
                                           make=lambda c, p: voices[p]))
    assert next(r for r in results if r.title == "Voices: Azure").ok is False


def test_a_round_starting_mid_test_stops_the_sound():
    played, rounds = [], iter([False, True])

    async def play(audio):
        played.append(audio)
    results = asyncio.run(booth_check.test(config(), lambda r: None, play=play, build=lambda llm: FakeLLM(llm),
                                           make=lambda c, p: FakeTTS(), in_round=lambda: next(rounds, True)))
    assert played == [] and results[-1].detail == booth_check.ROUND_STARTED
    assert results[-1].extra["interrupted"] and not any(r.extra.get("spoke") for r in results)


@pytest.mark.parametrize("linked", [False, True])
def test_save_setup_puts_env_back_when_config_cant_be_replaced(tmp_path, monkeypatch, linked):
    shared = tmp_path / "shared.env"
    shared.write_text("OPENAI_API_KEY=old\n", encoding="utf-8")
    if not linked:
        shared.rename(tmp_path / ".env")
    else:
        try:
            (tmp_path / ".env").symlink_to(shared)
        except OSError:
            pytest.skip("no symlinks here (Windows without the privilege)")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (tmp_path / "config.yaml").write_text("", encoding="utf-8")
    real = os.replace

    def replace(src, dst):
        if Path(dst).name == "config.yaml":
            raise PermissionError("read-only")
        real(src, dst)
    monkeypatch.setattr(booth_ui.os, "replace", replace)
    with pytest.raises(PermissionError):
        booth_ui.save_setup(tmp_path, "openai", "openai", {"OPENAI_API_KEY": "new"})
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "OPENAI_API_KEY=old\n"
    assert (tmp_path / ".env").is_symlink() == linked
    assert not list(tmp_path.glob("*.saving"))


def test_save_setup_leaves_an_unchanged_env_alone_when_config_fails(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("", encoding="utf-8")
    real = os.replace

    def replace(src, dst):
        if Path(dst).name == "config.yaml":
            (tmp_path / ".env").write_text("OPENAI_API_KEY=theirs\n", encoding="utf-8")   # (saved meanwhile)
            raise PermissionError("read-only")
        real(src, dst)
    monkeypatch.setattr(booth_ui.os, "replace", replace)
    with pytest.raises(PermissionError):
        booth_ui.save_setup(tmp_path, "openai", "openai", {})
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "OPENAI_API_KEY=theirs\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_save_setup_keeps_env_private(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OPENAI_API_KEY=old\n", encoding="utf-8")
    env.chmod(0o600)
    booth_ui.save_setup(tmp_path, "openai", "openai", {"OPENAI_API_KEY": "new"})
    assert env.stat().st_mode & 0o777 == 0o600 and "new" in env.read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.saving"))


def test_a_stalled_voice_request_is_sent_again_as_the_booth_does(monkeypatch):
    import numpy as np

    class Stalls:
        remote, stream_sample_rate, calls = True, 24000, 0

        async def stream(self, text, voice, instructions=None):
            Stalls.calls += 1
            if Stalls.calls == 1:
                await asyncio.sleep(3600)   # (a stalled request: nothing, ever)
            yield np.zeros(10, dtype=np.float32)
    cfg = config()
    cfg.tts.first_audio_timeout_seconds = 0.01
    monkeypatch.setattr(booth_check, "FIRST_AUDIO_FLOOR_S", 0.01)
    audio = asyncio.run(booth_check._voiced(cfg, Stalls(), True, "hi", "v", None))
    assert Stalls.calls == 2 and len(audio.samples) == 10


def test_a_provider_timeout_is_retried_but_not_once_the_test_is_stopped():
    class Slow:
        remote, calls = True, 0

        async def synthesize(self, text, voice, instructions=None):
            Slow.calls += 1
            if Slow.calls == 1:
                raise httpx.ReadTimeout("slow")
            return "clip"
    assert asyncio.run(booth_check._voiced(config(), Slow(), False, "hi", "v", None)) == "clip"
    Slow.calls = 0
    with pytest.raises(booth_check._Stopped):
        asyncio.run(booth_check._voiced(config(), Slow(), False, "hi", "v", None, cancelled=lambda: True))
    assert Slow.calls == 1


def test_the_command_prompt_gets_the_system_value_not_the_files(monkeypatch):
    monkeypatch.setattr(dotenv, "_SYSTEM", {"OPENAI_API_KEY": "system"})
    monkeypatch.setattr(dotenv, "_from_files", {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"})
    env = dotenv.without_files({"OPENAI_API_KEY": "file", "ANTHROPIC_API_KEY": "file", "PATH": "p"})
    assert env == {"OPENAI_API_KEY": "system", "PATH": "p"}


def test_a_key_saved_by_settings_is_taken_out_of_the_command_prompt_with_the_files(monkeypatch):
    monkeypatch.setattr(dotenv, "_SYSTEM", {})
    monkeypatch.setattr(dotenv, "_from_files", set())
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    dotenv.set_from_file("GEMINI_API_KEY", "typed")
    assert "GEMINI_API_KEY" not in dotenv.without_files(dict(os.environ))


def test_a_self_hosted_booth_isnt_handed_a_key_taken_out_of_env(tmp_path, monkeypatch):
    monkeypatch.setattr(dotenv, "_SYSTEM", {})
    monkeypatch.setattr(dotenv, "_from_files", {"GEMINI_API_KEY"})
    monkeypatch.setenv("GEMINI_API_KEY", "deleted")
    (tmp_path / "logs").mkdir()
    started = []
    booth = tray.Booth(tmp_path, popen=lambda *a, **kw: started.append(kw) or SimpleNamespace(poll=lambda: None))
    (tmp_path / "config.yaml").write_text("log_dir: elsewhere\n", encoding="utf-8")
    booth._spawn()
    assert "GEMINI_API_KEY" not in started[0]["env"]
    assert booth.log_dirs == {"elsewhere"}   # (watched for its rounds, whatever config.yaml says later)


@pytest.mark.parametrize("state, launched, outside, restarted", [
    ("other", 0.0, False, False), ("running", 0.0, False, True),
    ("running", 2e9, False, False),   # (its word is from before it started: not this booth's)
    ("running", 0.0, True, False),    # (the word could be the outside booth's)
    ("running", 0.0, None, False)])   # (couldn't tell whether there is one)
def test_save_and_test_restarts_only_a_booth_this_tray_started_known_between_rounds(monkeypatch, state, launched,
                                                                                    outside, restarted):
    calls = []
    monkeypatch.setattr(booth_ui, "open_test", lambda *a, **kw: calls.append("test"))
    said = lambda since=None: None if since and since > 1e9 else False   # noqa: E731 (written at 1e9)
    tray_ = SimpleNamespace(booth=SimpleNamespace(state=state, launched=launched), round_in_progress=said,
                            outside_booth=lambda: outside,
                            restart_unchanged=lambda proc: calls.append("restart") or True,
                            info=lambda m: calls.append("info"))
    booth_ui.SetupWizard._restart_then_test(SimpleNamespace(ui=None, tray=tray_))
    assert ("restart" in calls) is restarted


def test_windows_env_names_match_in_any_case(monkeypatch):
    from commentator import settings_files

    monkeypatch.setattr(settings_files.os, "name", "nt")
    assert settings_files.set_env("openai_api_key=old\n", "OPENAI_API_KEY", "") == "OPENAI_API_KEY=\n"


def test_a_round_in_the_old_log_dir_still_counts_after_log_dir_changes(tmp_path):
    import json
    import time

    from commentator.config import ROUND_STATUS

    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    (old / ROUND_STATUS).write_text(json.dumps({"round": True, "updated": time.time()}), encoding="utf-8")
    t = SimpleNamespace(cfg=SimpleNamespace(log_dir=old))
    t.cfg = SimpleNamespace(log_dir=new)
    t._log_dirs = {str(old)}
    assert tray.Tray.round_in_progress(t) is True


def test_a_role_with_its_own_token_limit_is_probed_with_it():
    cfg = config(llm={"live": {"provider": "openai", "model": "m"},
                      "flight": {"provider": "openai", "model": "m", "max_tokens": 50}})
    limits = sorted(llm.max_tokens for llm, _ in booth_check.model_groups(cfg))
    assert 50 in limits and len(limits) == 2


def test_a_role_with_its_own_timeout_is_probed_with_it():
    cfg = config(llm={"live": {"provider": "ollama", "model": "m"},
                      "flight": {"provider": "ollama", "model": "m", "timeout_seconds": 0.5}})
    assert len(booth_check.model_groups(cfg)) == 2


def test_a_key_pasted_with_a_hidden_character_is_caught_before_its_check():
    assert booth_ui.pasted_wrong("sk-abc\u200b") and booth_ui.pasted_wrong("sk-a\nbc")
    assert booth_ui.pasted_wrong(" sk-abc ") is None


def test_an_error_never_shows_a_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-value")
    shown = booth_check.explain(RuntimeError("weird: sk-secret-value; Bearer other-token; ?key=abc123"), "openai")
    assert "secret" not in shown.detail and "other-token" not in shown.detail and "abc123" not in shown.detail
    bad = booth_check.explain(ValueError("Illegal header value b'Bearer sk-secret-value '"), "openai",
                              "OPENAI_API_KEY")
    assert "secret" not in bad.detail and "paste it again" in bad.detail


def test_an_ollama_url_with_a_password_isnt_shown():
    r = booth_check.explain(httpx.ConnectError("connection refused"), "ollama", model="m",
                            base_url="https://booth:demo-password@example.invalid:8443")
    assert "demo-password" not in r.detail and "example.invalid:8443" in r.detail
    assert "demo-password" not in booth_check.redact("GET https://booth:demo-password@x/api failed")


def test_models_on_one_ollama_are_tried_in_turn():
    running, most = 0, 0

    class Slow(FakeLLM):
        async def complete_json(self, *a, **kw):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1
            return await super().complete_json(*a, **kw)
    cfg = config(llm={"live": {"provider": "ollama", "model": "a"}, "flight": {"provider": "ollama", "model": "b"}})
    asyncio.run(booth_check.test(cfg, lambda r: None, play=_quiet, build=lambda llm: Slow(llm),
                                 make=lambda c, p: FakeTTS(), in_round=lambda: False))
    assert most == 1


def test_a_queued_ollama_model_isnt_asked_once_a_round_starts():
    asked = []

    class Slow(FakeLLM):
        async def complete_json(self, *a, **kw):
            asked.append(self.cfg.model)
            await asyncio.sleep(0.01)
            return await super().complete_json(*a, **kw)
    cfg = config(llm={"live": {"provider": "ollama", "model": "a"}, "flight": {"provider": "ollama", "model": "b"}})
    asyncio.run(booth_check.test(cfg, lambda r: None, play=_quiet, build=lambda llm: Slow(llm),
                                 make=lambda c, p: FakeTTS(), in_round=lambda: bool(asked)))   # (starts with the first)
    assert len(asked) == 1


def _no_anthropic_env(monkeypatch, tmp_path):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_PROFILE",
              "ANTHROPIC_CONFIG_DIR", "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))   # (no profile on disk)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))


def test_an_anthropic_profile_counts_even_with_a_key_being_cleared(monkeypatch, tmp_path):
    pytest.importorskip("anthropic.lib.credentials._chain", reason="an Anthropic SDK without profiles")
    _no_anthropic_env(monkeypatch, tmp_path)
    assert booth_check._anthropic_login() is False
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-being-cleared")
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "ant"))
    monkeypatch.setenv("ANTHROPIC_PROFILE", "work")
    assert booth_check._anthropic_login() is False   # (a profile that isn't there signs nothing in)
    (tmp_path / "ant" / "configs").mkdir(parents=True)
    (tmp_path / "ant" / "configs" / "work.json").write_text('{"authentication": {"type": "user_oauth"}}')
    (tmp_path / "ant" / "configs" / "work.json").chmod(0o600)
    assert booth_check._anthropic_login() is True


def test_a_blank_anthropic_token_is_no_sign_in(monkeypatch, tmp_path):
    _no_anthropic_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "   ")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "anthropic-beta: x")   # (no sign-in in it)
    assert booth_check._anthropic_login() is False


def test_setup_opens_on_config_yaml_as_it_is_now():
    told, reread = [], []
    app = SimpleNamespace(reread_files=lambda: reread.append(1) or "config.yaml couldn't be read", info=told.append)
    booth_ui.open_setup(SimpleNamespace(call=lambda fn: pytest.fail("opened on old settings")), app)
    assert reread and "config.yaml couldn't be read" in told[0]


def test_a_key_cleared_from_env_but_set_elsewhere_is_found(monkeypatch, tmp_path):
    from commentator import dotenv

    code = tmp_path / "code"
    code.mkdir()
    (code / ".env").write_text("GEMINI_API_KEY=from-code\n", encoding="utf-8")
    monkeypatch.setattr(dotenv, "CODE_ENV", code / ".env")
    monkeypatch.setattr(dotenv, "_SYSTEM", {"OPENAI_API_KEY": "sk-system", "ANTHROPIC_API_KEY": " "})
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)   # (put back after the save below sets it)
    home = tmp_path / "home"
    assert "environment variables" in booth_ui.kept_by("OPENAI_API_KEY", home)
    assert str(code / ".env") in booth_ui.kept_by("GEMINI_API_KEY", home)
    assert booth_ui.kept_by("ANTHROPIC_API_KEY", home) is None
    assert booth_ui.kept_by("GEMINI_API_KEY", code) is None   # (that .env is home's own: cleared too)
    home.mkdir()
    try:
        (home / ".env").symlink_to(code / ".env")   # (saving writes through the link: cleared in both)
    except OSError:
        pytest.skip("no symlinks here (Windows without the privilege)")
    assert booth_ui.kept_by("GEMINI_API_KEY", home) is None
    booth_ui.save_setup(home, "openai", "openai", {"GEMINI_API_KEY": ""})
    assert (home / ".env").is_symlink() and "from-code" not in (code / ".env").read_text(encoding="utf-8")


def test_setup_writes_a_linked_config_yaml_where_it_points_with_its_env_beside_it(tmp_path, monkeypatch):
    real, home = tmp_path / "real", tmp_path / "home"
    real.mkdir()
    home.mkdir()
    (real / "config.yaml").write_text("", encoding="utf-8")
    try:
        (home / "config.yaml").symlink_to(real / "config.yaml")
    except OSError:
        pytest.skip("no symlinks here (Windows without the privilege)")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    booth_ui.save_setup(home, "openai", "openai", {"OPENAI_API_KEY": "sk-new"})
    assert (home / "config.yaml").is_symlink() and "openai" in (real / "config.yaml").read_text(encoding="utf-8")
    assert "sk-new" in (real / ".env").read_text(encoding="utf-8") and not (home / ".env").exists()


def test_a_booth_started_outside_the_tray_is_seen_when_asked(monkeypatch):
    app = SimpleNamespace(booth=SimpleNamespace(proc=SimpleNamespace(pid=7)))
    # (the tray's own, as a venv runs it: its python.exe, and the real one that hands over to)
    monkeypatch.setattr(tray, "booth_processes", lambda: [(7, 1), (8, 7)])
    assert not tray.Tray.outside_booth(app)
    monkeypatch.setattr(tray, "booth_processes", lambda: [(7, 1), (8, 7), (9, 2)])
    assert tray.Tray.outside_booth(app)


@pytest.mark.parametrize("line, booth", [
    (r'"C:\Py\python.exe" -m commentator run --config config.yaml', True),
    (r'"C:\Py\python.exe" "C:\Py\Scripts\shotcast.exe" run', True),
    (r'"C:\Py\python.exe" "C:\Py\Scripts\roundlocker.exe" -v run', True),
    (r'C:\Py\python.exe C:\Py\Scripts\roundlocker run', True),
    (r'C:\Py\python.exe C:\Py\Scripts\roundlocker run', True),
    (r'"C:\Py\python.exe" "C:\Py\Scripts\shotcast.exe" -c other.yaml run', True),
    (r'"C:\Py\python.exe" "C:\Py\Scripts\shotcast.exe" -v run', True),
    (r'"C:\Py\python.exe" "C:\Py\Scripts\shotcast.exe" test-booth -c run.yaml', False),
    (r'"C:\Py\python.exe" "C:\Py\Scripts\shotcast.exe" -c run.yaml stats-web', False),
    (r'"C:\Py\python.exe" -m commentator stats-web -c run.yaml', False),
    (r'"C:\Users\me\AppData\Local\Programs\RoundLocker\python\pythonw.exe" -m commentator tray', False),
    (r'"C:\Py\python.exe" "C:\Py\Scripts\shotcast.exe" test-booth', False),
])
def test_a_booth_is_known_by_its_command_line_however_it_was_started(line, booth):
    import re

    assert bool(re.search(tray.BOOTH_COMMAND, line, re.I)) == booth   # (PowerShell's -match ignores case)


def test_a_test_closed_before_it_starts_asks_no_model(monkeypatch):
    asked = []

    class Paid(FakeLLM):
        async def complete_json(self, *a, **kw):
            asked.append(1)
            return await super().complete_json(*a, **kw)
    asyncio.run(booth_check.test(config(), lambda r: None, play=_quiet, build=lambda llm: Paid(llm),
                                 make=lambda c, p: FakeTTS(), cancelled=lambda: True, in_round=lambda: False))
    assert not asked


def test_ollama_isnt_asked_if_a_round_starts_while_its_models_are_listed():
    asked, rounds = [], []

    class Local(FakeLLM):
        async def list_models(self):
            rounds.append(True)
            return [self.cfg.model]

        async def complete_json(self, *a, **kw):
            asked.append(1)
            return await super().complete_json(*a, **kw)
    cfg = config(llm={"live": {"provider": "ollama", "model": "m"}})
    asyncio.run(booth_check.test(cfg, lambda r: None, play=_quiet, build=lambda llm: Local(llm),
                                 make=lambda c, p: FakeTTS(), in_round=lambda: bool(rounds)))
    assert not asked


def test_a_failed_windows_process_check_isnt_taken_for_no_booth(monkeypatch):
    monkeypatch.setattr(tray.os, "name", "nt")
    answers = iter([SimpleNamespace(returncode=1, stdout="", stderr="Get-CimInstance: access denied"),
                    SimpleNamespace(returncode=0, stdout="7\n1\n8\n7\n", stderr="")])
    monkeypatch.setattr(tray.subprocess, "run", lambda *a, **kw: next(answers))
    assert tray.booth_processes() is None
    assert tray.booth_processes() == [(7, 1), (8, 7)]
    monkeypatch.setattr(tray, "booth_processes", lambda: None)
    assert tray.Tray.outside_booth(SimpleNamespace(booth=None)) is None


@pytest.mark.parametrize("state, said, answer", [
    ("running", None, True), ("starting", None, True), ("running", False, False),
    ("stopped", None, None), ("crashed", None, None), ("running", True, True)])
def test_with_its_own_booth_up_the_tray_tests_only_when_told_no_round_is_on(state, said, answer):
    window = SimpleNamespace(tray=SimpleNamespace(round_in_progress=lambda since=None: said,
                                                  booth=SimpleNamespace(state=state, launched=1.0)))
    window.round_status = lambda: booth_ui.TestWindow.round_status(window)
    assert booth_ui.TestWindow.in_round(window) is answer


def test_a_restarted_booths_word_counts_not_the_one_before_it(tmp_path):
    from commentator.config import ROUND_STATUS

    (tmp_path / ROUND_STATUS).write_text(json.dumps({"round": False, "updated": time.time() - 5}))
    assert booth_check.round_now(tmp_path) is False
    assert booth_check.round_now(tmp_path, since=time.time() - 2) is None   # (written before it started)


def test_the_openrouter_setup_keeps_luna_on_direct_openai():
    text = booth_presets.apply(yaml.safe_dump({**DEFAULT}), "openrouter", "google")
    cfg = Config.model_validate(yaml.safe_load(text))
    assert (cfg.llm.live.provider, cfg.flight_llm.provider, cfg.preshot_llm.provider) == ("openai", "openai", "openrouter")
    assert booth_presets.keys("openrouter", "google") == ["OPENROUTER_API_KEY", "OPENAI_API_KEY", "GOOGLE_TTS_API_KEY"]


@pytest.mark.parametrize("quitting, replaced, restarted", [
    (False, False, [1]), (True, False, []), (False, True, [])])
def test_a_booth_is_not_restarted_once_quit_began_or_it_changed_while_checked(tmp_path, quitting, replaced,
                                                                            restarted):
    import threading

    app = _tray(tmp_path, booth=SimpleNamespace(state="running", launched=0.0, proc=object(), _lock=threading.RLock()))
    app.booth.restart = lambda: app.restarted.append(1)
    app._quit_lock, app._stop = threading.Lock(), threading.Event()
    app.round_in_progress = lambda since=None: False
    app.restart_unchanged = lambda proc: tray.Tray.restart_unchanged(app, proc)

    def outside():   # (the slow Windows check, during which Quit or a restart can happen)
        if quitting:
            app._stop.set()
        if replaced:
            app.booth.proc = object()
        return False
    app.outside_booth = outside
    assert tray.Tray.restart_if_between_rounds(app) is bool(restarted)
    assert app.restarted == restarted


@pytest.mark.parametrize("text", [p.id for p in booth_presets.TEXT])
def test_the_setup_reopens_on_the_text_setup_saved(text):
    cfg = Config.model_validate(yaml.safe_load(booth_presets.apply(yaml.safe_dump({**DEFAULT}), text, "openai")))
    assert booth_ui.current_text(cfg) == text


def test_the_tray_menu_keeps_the_booth_items_together_and_the_switches_in_options(monkeypatch):
    import sys
    import types

    def item(text, action=None, *a, **kw):
        return (text, action.items if isinstance(action, Menu) else None)

    class Menu:
        SEPARATOR = ("---", None)

        def __init__(self, *items):
            self.items = list(items)

    class App:
        cloud, version = None, "1"

        def __getattr__(self, name):
            return lambda *a: name

    monkeypatch.setitem(sys.modules, "pystray", types.SimpleNamespace(MenuItem=item, Menu=Menu))
    top = tray.Tray.menu(App()).items
    texts = [t if isinstance(t, str) else "(changes)" for t, _ in top]
    i = texts.index("Restart the booth")
    assert texts[i - 1] == texts[i + 4] == "---"
    assert texts[i + 2:i + 4] == ["Test the booth...", "Set up the AI booth..."]
    options = dict(top)["Options"]
    assert [t for t, _ in options] == ["Check for updates automatically",
                                       "Install updates automatically (as RoundLocker starts, or when nobody's playing)",
                                       "Start with Windows", "Notify when the booth is ready"]
    assert not set(texts) & {t for t, _ in options}
