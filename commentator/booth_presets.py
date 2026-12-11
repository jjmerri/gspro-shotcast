"""The setups the tray's Set up the AI booth offers: which models write the lines, and whose voices
say them, each written into config.yaml as the blocks config.example.yaml documents (docs/booth.md,
"Choosing a setup")."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .settings_files import remove_yaml, set_yaml

SETUPS_DOC = "https://github.com/jjmerri/gspro-shotcast/blob/main/docs/booth.md#choosing-a-setup"
SETUP_DOC = "https://github.com/jjmerri/gspro-shotcast/blob/main/docs/setup.md"


@dataclass(frozen=True)
class Preset:
    id: str
    title: str
    blurb: str
    keys: tuple[str, ...]
    # config.yaml paths -> values to write; `drop`: paths to take out.
    values: dict[tuple[str, ...], Any] = field(default_factory=dict)
    drop: tuple[tuple[str, ...], ...] = ()
    # Needs something besides a key: Ollama installed, Kokoro's files.
    note: str = ""


def _gpt(model: str, effort: str, tier: str | None, **more) -> dict:
    return {"provider": "openai", "model": model, "effort": effort,
            **({"service_tier": tier} if tier else {}), **more}


def _claude(model: str, effort: str, **more) -> dict:
    return {"provider": "anthropic", "model": model, "effort": effort, **more}


def _via(model: str, effort: str, host: str | None = None, **more) -> dict:
    route = {"openrouter": {"order": [host], "require_parameters": True}} if host else {}
    return {"provider": "openrouter", "model": model, "effort": effort, **more, **route}


def _ollama(max_tokens: int) -> dict:
    return {"provider": "ollama", "model": "qwen3:8b", "effort": None, "service_tier": None, "max_tokens": max_tokens}


def _models(**roles: dict) -> dict[tuple[str, ...], Any]:
    return {("llm", role): value for role, value in roles.items()}


# Kinds of call a setup leaves to their defaults (each falls back to one it sets).
_UNSET = (("llm", "segment"), ("llm", "round"), ("llm", "news"))

TEXT = [
    Preset("mix", "OpenAI + Anthropic (recommended)",
           "The default: GPT for the fast lines, Claude Haiku reading each hole's screenshot. "
           "The best and quickest booth; two accounts to set up.",
           ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"),
           _models(live=_gpt("gpt-6-luna", "none", "fast", max_tokens=400),
                   flight=_gpt("gpt-6-luna", "none", "fast", max_tokens=900),
                   preshot=_claude("claude-haiku-5-5", "low", vision=True, max_tokens=900),
                   opener=_gpt("gpt-6.2-sol", "low", "fast"),
                   closer=_gpt("gpt-6.2-sol", "low", "default", max_tokens=2000),
                   chat=_gpt("gpt-6.2-sol", "low", "fast", max_tokens=700)), _UNSET),
    Preset("openai", "OpenAI only",
           "GPT for every call, so one OpenAI key covers the text and the voices. The screenshot read is "
           "GPT's instead of Claude's (less tested).",
           ("OPENAI_API_KEY",),
           _models(live=_gpt("gpt-6-luna", "none", "fast", max_tokens=400),
                   flight=_gpt("gpt-6-luna", "none", "fast", max_tokens=900),
                   preshot=_gpt("gpt-6-luna", "low", "fast", vision=True, max_tokens=900),
                   opener=_gpt("gpt-6.2-sol", "low", "fast"),
                   closer=_gpt("gpt-6.2-sol", "low", "default", max_tokens=2000),
                   chat=_gpt("gpt-6.2-sol", "low", "fast", max_tokens=700)), _UNSET),
    Preset("anthropic", "Anthropic (Claude) only",
           "Claude for every call. Pair it with Kokoro, Google or Azure voices to need no OpenAI key.",
           ("ANTHROPIC_API_KEY",),
           _models(live=_claude("claude-haiku-5-5", "none", max_tokens=400),
                   flight=_claude("claude-haiku-5-5", "none", max_tokens=900),
                   preshot=_claude("claude-haiku-5-5", "low", vision=True, max_tokens=900),
                   opener=_claude("claude-sonnet-5-5", "low"),
                   closer=_claude("claude-opus-5-5", "low", max_tokens=2000),
                   chat=_claude("claude-sonnet-5-5", "low", max_tokens=700)), _UNSET),
    Preset("openrouter", "OpenRouter + OpenAI",
           "Claude, the opener, the sign-off and chat through OpenRouter (one account and bill for those); "
           "the fast live and flight lines stay on direct OpenAI (through OpenRouter, GPT Luna writes each "
           "answer twice: about double the cost, and slower).",
           ("OPENROUTER_API_KEY", "OPENAI_API_KEY"),
           _models(live=_gpt("gpt-6-luna", "none", "fast", max_tokens=400),
                   flight=_gpt("gpt-6-luna", "none", "fast", max_tokens=900),
                   preshot=_via("anthropic/claude-haiku-5.5", "low", "anthropic", vision=True, max_tokens=900),
                   opener=_via("openai/gpt-6.2-sol", "low", service_tier="fast"),
                   closer=_via("openai/gpt-6.2-sol", "low", max_tokens=2000),
                   chat=_via("openai/gpt-6.2-sol", "low", max_tokens=700)), _UNSET),
    Preset("ollama", "Ollama (models on this PC, no key)",
           "Free and private, but well below the cloud models in quality and speed, and it needs a strong "
           "GPU beside GSPro. No screenshot read.",
           (),
           _models(live=_ollama(400), flight=_ollama(900), preshot=_ollama(900), opener=_ollama(900),
                   closer=_ollama(2000), chat=_ollama(700)) | {("minimap", "provider"): "llm"}, _UNSET,
           note="Install Ollama from ollama.com, then run  ollama pull qwen3:8b"),
]

VOICES = [
    Preset("openai", "OpenAI voices (recommended)", "Expressive voices, billed per line on the OpenAI account.",
           ("OPENAI_API_KEY",), {("tts", "provider"): "openai"}),
    Preset("google", "Google voices", "Chirp 3 HD voices: 1M characters free a month (a few dozen rounds), "
           "then billed. Turn on the Cloud Text-to-Speech API for the key's project.",
           ("GOOGLE_TTS_API_KEY",), {("tts", "provider"): "google"}),
    Preset("azure", "Azure voices", "Microsoft's neural voices: 0.5M characters free a month, then billed. "
           "Needs the Speech resource's region too.",
           ("AZURE_SPEECH_KEY",), {("tts", "provider"): "azure"}),
    Preset("kokoro", "Kokoro (voices on this PC, no key)", "Free, plainer delivery, uses the PC's CPU.",
           (), {("tts", "provider"): "kokoro"},
           note="Needs the `local` extra and the two model files in models/ (docs/setup.md)"),
]
_VOICE_DROP = (("tts", "fallback"), ("tts", "paid"))


def text(id: str) -> Preset:
    return next(p for p in TEXT if p.id == id)


def voice(id: str) -> Preset:
    return next(p for p in VOICES if p.id == id)


def kokoro_ready() -> bool:
    """Whether this install can voice with Kokoro (the Windows app is built without it)."""
    import importlib.util

    return importlib.util.find_spec("kokoro_onnx") is not None


def keys(text_id: str, voice_id: str) -> list[str]:
    return list(dict.fromkeys([*text(text_id).keys, *voice(voice_id).keys]))


def apply(config_text: str, text_id: str, voice_id: str, azure_region: str | None = None) -> str:
    """config.yaml's text with the setup's models and voices written in, its comments kept, and the
    booth turned on."""
    for preset in (text(text_id), voice(voice_id)):
        for path in (*preset.drop, *(_VOICE_DROP if preset in VOICES else ())):
            config_text = remove_yaml(config_text, path)
        for path, value in preset.values.items():
            config_text = set_yaml(config_text, path, value)
    if voice_id == "azure" and azure_region:
        config_text = set_yaml(config_text, ("tts", "azure_region"), azure_region.strip())
    return set_yaml(config_text, ("commentary", "enabled"), True)
