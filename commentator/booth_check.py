"""What the self-hosted booth needs to talk, and a test of it end to end.

`needs` works out every API key the config uses (each kind of call's model, the voices and their
fallbacks, the Jev minimap read) and `missing` which of them aren't set, so a booth missing one says
which and what for, all at once. `test` tries each model once and has each commentator say a line
through the speakers, with what went wrong in plain words and what to do about it. Used by the
tray's Test the booth, its setup wizard and `roundlocker test-booth`.
"""
from __future__ import annotations

import asyncio
import inspect
import io
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping

from .config import Config, LLMConfig

log = logging.getLogger(__name__)

# A model provider's key; ollama (on the PC) needs none.
MODEL_KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "openrouter": "OPENROUTER_API_KEY"}
# A voice provider's key; kokoro (on the PC) and console need none.
VOICE_KEYS = {"openai": "OPENAI_API_KEY", "google": "GOOGLE_TTS_API_KEY", "azure": "AZURE_SPEECH_KEY"}

KEY_NAMES = {
    "OPENAI_API_KEY": "OpenAI",
    "ANTHROPIC_API_KEY": "Anthropic (Claude)",
    "OPENROUTER_API_KEY": "OpenRouter",
    "GOOGLE_TTS_API_KEY": "Google Text-to-Speech",
    "AZURE_SPEECH_KEY": "Azure Speech",
    "TYPESAFE_API_KEY": "TypeSafe (Jev)",
}
# Where to make each key.
KEY_URLS = {
    "OPENAI_API_KEY": "https://platform.openai.com/api-keys",
    "ANTHROPIC_API_KEY": "https://console.anthropic.com/settings/keys",
    "OPENROUTER_API_KEY": "https://openrouter.ai/settings/keys",
    "GOOGLE_TTS_API_KEY": "https://console.cloud.google.com/apis/library/texttospeech.googleapis.com",
    "AZURE_SPEECH_KEY": "https://portal.azure.com/#create/Microsoft.CognitiveServicesSpeechServices",
    "TYPESAFE_API_KEY": "https://typesafe.ai",
}
# Where to add credit, for the providers that need it before a key works.
BILLING_URLS = {
    "openai": "https://platform.openai.com/settings/organization/billing",
    "anthropic": "https://console.anthropic.com/settings/billing",
    "openrouter": "https://openrouter.ai/settings/credits",
}
PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "openrouter": "OpenRouter", "ollama": "Ollama",
                  "typesafe": "TypeSafe", "google": "Google", "azure": "Azure", "kokoro": "Kokoro (on this PC)", "console": "Console (prints only)"}

ROLE_NAMES = {
    "live": "live lines", "segment": "between-hole wraps", "flight": "flight calls", "preshot": "setup lines",
    "round": "round calls", "opener": "the opener", "closer": "the sign-off", "news": "asides", "chat": "chat takes",
}


@dataclass(frozen=True)
class Need:
    key: str
    uses: tuple[str, ...]
    # The booth can't talk without it (a model's or a voice's); else just a feature is off (Jev).
    required: bool = True

    @property
    def name(self) -> str:
        return KEY_NAMES.get(self.key, self.key)


def model_groups(cfg: Config) -> list[tuple[LLMConfig, list[str]]]:
    """Every model the booth builds, each once with the kinds of call (ROLE_NAMES keys) that use it.
    Any setting can matter (effort, tier or routing refused, a token limit or timeout too small for a
    whole answer), so a model set up any other way is its own entry. None with every line canned."""
    if cfg.canned.model_free:
        return []
    roles = {"live": cfg.llm.live, "segment": cfg.segment_llm, "flight": cfg.flight_llm,
             "preshot": cfg.preshot_llm, "round": cfg.round_llm, "opener": cfg.opener_llm, "closer": cfg.closer_llm,
             **({"news": cfg.news_llm} if cfg.asides_on else {}),
             **({"chat": cfg.llm.chat} if cfg.chat.enabled else {})}
    groups: dict[str, tuple[LLMConfig, list[str]]] = {}
    for role, llm in roles.items():
        key = json.dumps(llm.model_dump(exclude={"vision"}), sort_keys=True, default=str)
        if key in groups:
            groups[key][1].append(role)
            if llm.vision and not groups[key][0].vision:   # (one that sees screenshots is tried with one)
                groups[key] = (llm, groups[key][1])
        else:
            groups[key] = (llm, [role])
    return list(groups.values())


def voice_providers(cfg: Config) -> list[str]:
    """Every voice the booth can use, as tts.build_tts picks them: the provider, then its fallbacks."""
    tts = cfg.tts
    if tts.provider == "shotcast":
        return []
    if not tts.fallback or tts.provider not in VOICE_KEYS:
        return [tts.provider]
    return list(dict.fromkeys([*tts.tiers, tts.paid_provider]))


def needs(cfg: Config) -> list[Need]:
    """The API keys the config uses, in order, each with what it's for."""
    uses: dict[str, list[str]] = {}
    required: dict[str, bool] = {}

    def add(key: str | None, what: str, must: bool = True) -> None:
        if key:
            if what not in uses.setdefault(key, []):
                uses[key].append(what)
            required[key] = required.get(key, False) or must
    for llm, roles in model_groups(cfg):
        for role in roles:
            add(MODEL_KEYS.get(llm.provider), ROLE_NAMES[role])
    # Every line canned in the pack's voices: the voice is left for the few stock lines, and without it they go unsaid.
    voiced = not (cfg.canned.model_free and cfg.canned.voice == "pack")
    for provider in voice_providers(cfg):
        add(VOICE_KEYS.get(provider), "voices" if provider == cfg.tts.provider else f"{provider} fallback voices", voiced)
    if cfg.minimap.provider == "jev" and not cfg.canned.model_free:   # (every line canned: no Jev read)
        add("OPENROUTER_API_KEY" if cfg.minimap.via == "openrouter" else "TYPESAFE_API_KEY",
            "the Jev minimap read", must=False)
    return [Need(k, tuple(v), required[k]) for k, v in uses.items()]


def has_credentials(client) -> bool:
    """Whether an AsyncAnthropic client found anything to sign in with: a key, a token, a login, or
    its own auth header (ANTHROPIC_CUSTOM_HEADERS)."""
    def given(v) -> bool:
        return bool(v.strip()) if isinstance(v, str) else bool(v)
    if given(getattr(client, "api_key", None)) or given(getattr(client, "auth_token", None)) \
            or getattr(client, "credentials", None) is not None:
        return True
    headers = getattr(client, "default_headers", None) or {}
    def header(k: str, v) -> bool:
        if k.lower() == "x-api-key":
            return given(v)
        # ("Bearer " with a blank token, as the SDK makes of a blank ANTHROPIC_AUTH_TOKEN, is nothing)
        return k.lower() == "authorization" and isinstance(v, str) and len(v.split()) >= 2
    return any(header(k, v) for k, v in headers.items())


def _anthropic_login() -> bool:
    """Whether the Anthropic SDK finds credentials of its own without ANTHROPIC_API_KEY (a token, an
    `ant auth login` profile, federation), as AnthropicClient accepts them."""
    try:
        from anthropic import AsyncAnthropic

        # Without the key (it may be one being cleared), the SDK signs in with, in its order: a token
        # (a blank one ends the search with nothing), else what it finds itself, and any auth header.
        token = os.environ.get("ANTHROPIC_AUTH_TOKEN")
        if token and token.strip():
            return True
        found = None if token else _sdk_login(os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com")
        if found is not None:
            return found
        return has_credentials(AsyncAnthropic(api_key=""))   # (explicit and blank: headers only)
    except Exception:
        return False


def _sdk_login(base_url: str) -> bool | None:
    """The SDK's own sign-in search past the key and token (anthropic.lib.credentials._chain steps 3-5,
    which it skips while ANTHROPIC_API_KEY is set): a chosen profile (one it can't read stops the client
    starting: False), federation, the active profile. None: nothing found, so headers alone decide."""
    try:
        from anthropic.lib.credentials import _chain as chain

        def readable() -> bool:
            f = chain.CredentialsFile()
            f.bind_base_url(base_url)
            f.extra_headers()   # (reads the profile, as the SDK does on starting)
            return True
        if os.environ.get(chain.ENV_PROFILE) or os.environ.get(chain.ENV_CONFIG_DIR) \
                or chain._has_explicit_active_config():
            try:
                return readable()
            except Exception:
                log.debug("The chosen Anthropic profile can't be read", exc_info=True)
                return False
        if chain._build_federation_result(base_url=base_url) is not None:
            return True
        if chain._has_active_profile_config():
            try:
                return readable()
            except Exception:   # (the SDK passes over an unreadable one it wasn't told to use)
                pass
    except Exception:
        log.debug("Anthropic sign-in discovery failed", exc_info=True)
    return None


def missing(cfg: Config, env: Mapping[str, str] | None = None, logins: bool = True) -> list[Need]:
    """The keys the config uses that `env` (default: this process's environment) doesn't set.
    `logins`: an Anthropic login the SDK finds on its own counts as its key (self-hosted only)."""
    env = os.environ if env is None else env
    out = [n for n in needs(cfg) if not (env.get(n.key) or "").strip()]
    if logins and any(n.key == "ANTHROPIC_API_KEY" for n in out) and _anthropic_login():
        out = [n for n in out if n.key != "ANTHROPIC_API_KEY"]
    return out


def describe(gaps: list[Need]) -> str:
    """"ANTHROPIC_API_KEY (Anthropic (Claude): setup lines) and ..." for a message."""
    parts = [f"{n.key} ({n.name}: {', '.join(n.uses)})" for n in gaps]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def unavailable_reason(cfg: Config, exc: BaseException) -> str:
    """Why commentary can't start, for the booth's warning: every missing key at once when that's it
    (building the clients stops at the first), else the error."""
    gaps = [n for n in missing(cfg) if n.required]
    if gaps:
        return (f"it's missing {'an API key' if len(gaps) == 1 else 'API keys'}: {describe(gaps)}. "
                f"Add {'it' if len(gaps) == 1 else 'them'} with the tray's Set up the AI booth (or Settings, API keys)")
    return str(exc)


# ---- the test --------------------------------------------------------------------------------

@dataclass
class Result:
    """One line of the test: what was tried, and how it went (ok None: a note, not a check)."""
    title: str
    ok: bool | None
    detail: str = ""
    key: str | None = None        # the API key to fix, if that's the problem
    url: str | None = None        # where to fix it (add credit, make a key)
    extra: dict[str, Any] = field(default_factory=dict)


def _status(exc: BaseException) -> int | None:
    """The HTTP status an error carries: status_code (httpx, the SDKs, Azure's), or Google's `code`."""
    for obj in (exc, getattr(exc, "response", None)):
        for attr in ("status_code", "code"):
            code = getattr(obj, attr, None)
            if isinstance(code, int) and not isinstance(code, bool) and 100 <= code < 600:
                return code
    return None


def _body(exc: BaseException) -> str:
    resp = getattr(exc, "response", None)
    try:
        text = resp.text if resp is not None else ""
    except Exception:
        text = ""
    return f"{exc} {text}".lower()


def explain(exc: BaseException, provider: str, key: str | None = None, model: str | None = None,
            base_url: str | None = None, section: str = "llm") -> Result:
    """What an error from trying `provider` means, in plain words, with the fix (a Result to fill
    the title of). Covers the ones people hit setting up: no key, a key turned down, no credit on the
    account, a model the key can't use, Ollama not running, a package not in this install."""
    name = PROVIDER_NAMES.get(provider, provider)
    text = _body(exc)
    code = _status(exc)
    billing = BILLING_URLS.get(provider)
    if isinstance(exc, ModuleNotFoundError):
        if provider == "kokoro":
            return Result("", False, "Kokoro voices aren't in this install: they need the `local` extra and the two "
                          "model files (docs/setup.md). Pick another voice in Set up the AI booth.")
        return Result("", False, f"This install is missing the {exc.name!r} package (pip install -e \".[cloud]\").")
    # (the booth hands over on any 403, but only one that says so is surely the allowance)
    if type(exc).__name__ == "QuotaExhausted" and "quota" in text:
        return Result("", False, f"The {name} free allowance for this month is used up. Move the Speech resource "
                      "to the pay-as-you-go tier (S0) in the Azure portal, or pick another voice.", key=key,
                      url="https://portal.azure.com")
    if isinstance(exc, RuntimeError) and "is not set" in str(exc):
        return Result("", False, f"No key: {key or str(exc).split()[0]} is empty. Add it in Settings, API keys.", key=key)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timed out" in text or "timeout" in type(exc).__name__.lower():
        return Result("", False, f"{name} didn't answer in time. Check the internet connection and try again.")
    if code is None and provider == "ollama" and any(w in text for w in ("connect", "refused", "unreachable")):
        where = _safe_url(base_url or "http://localhost:11434")
        return Result("", False, f"Couldn't reach Ollama at {where}: is it installed (ollama.com) and running? "
                      f"Then pull the model: ollama pull {model}.", url="https://ollama.com/download")
    if code is None and any(w in text for w in ("connect", "name resolution", "getaddrinfo", "network")):
        return Result("", False, f"Couldn't reach {name}: check the internet connection (and any firewall).")
    if code in (401, 403):
        extra = (" For Google, the Cloud Text-to-Speech API must be on for the key's project."
                 if provider == "google" else "")
        return Result("", False, f"{name} turned the key down: check it was copied whole, with nothing "
                      f"before or after it.{extra}", key=key, url=KEY_URLS.get(key or ""))
    if code == 402 or "insufficient_quota" in text or "credit balance" in text or "insufficient credits" in text \
            or "billing" in text and code in (400, 429):
        return Result("", False, f"The {name} account has no credit. New API accounts need a payment method or "
                      "prepaid credit before any key works, even a brand new one.", key=key, url=billing)
    if code == 429:
        return Result("", False, f"{name} says too many requests: wait a minute and test again.")
    if code == 404 or ("model" in text and any(w in text for w in ("not found", "does not exist", "not_found",
                                                                    "invalid model", "no endpoints"))):
        if provider == "ollama":
            return Result("", False, f"Ollama doesn't have {model}: run  ollama pull {model}  then test again.")
        what = f"the model {model}" if model else "the voice or model asked for"
        return Result("", False, f"{name} doesn't offer {what} to this key ({section} in config.yaml), or "
                      "the account can't use it yet.")
    if code and code >= 500:
        return Result("", False, f"{name} is having trouble right now ({code}): try again in a few minutes.")
    if "header" in text and any(w in text for w in ("illegal", "invalid", "not a legal")) \
            or isinstance(exc, UnicodeEncodeError):
        return Result("", False, f"The {name} key has a character no key has (a space, a line break, or a hidden "
                      "one copied with it): paste it again in Settings, API keys.", key=key, url=KEY_URLS.get(key or ""))
    detail = redact(str(exc).strip() or type(exc).__name__)
    return Result("", False, f"{name}: {detail[:300]}", key=key if code == 400 else None)


def _safe_url(url: str) -> str:
    """The URL's scheme, host and port: not a user name and password written into it."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "") if parts.hostname else url
    except ValueError:
        return "the base_url in config.yaml"


SECRET_NAMES = ("ANTHROPIC_AUTH_TOKEN", "AWS_SECRET_ACCESS_KEY")


def redact(text: str) -> str:
    """`text` with any key in it (one set here, or after Bearer, or as key=) blanked: an error can quote
    the request it was for, and what the test shows can end up in a screenshot."""
    import re

    for name in (*KEY_NAMES, *SECRET_NAMES):
        value = (os.environ.get(name) or "").strip()
        if len(value) >= 8:
            text = text.replace(value, "\u2022\u2022\u2022")
    text = re.sub(r"://[^/\s@]+@", "://\u2022\u2022\u2022@", text)   # (user:password@ in a URL)
    text = re.sub(r"(?i)\b(bearer|basic)\s+[^\s'\"]+", "\\1 \u2022\u2022\u2022", text)
    return re.sub(r"(?i)\b(key|api[-_]?key|token)=[^&\s'\"]+", "\\1=\u2022\u2022\u2022", text)


TEST_SYSTEM = "You are checking a golf broadcast booth's connection. Reply with JSON only."
TEST_USER = "Say a short hello as the play-by-play commentator, under ten words."


def _tiny_jpeg(size: tuple[int, int] = (64, 36)) -> bytes:
    """A small green picture, for a model that's sent screenshots to show it takes one."""
    try:
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", size, (58, 124, 94)).save(buf, format="JPEG")
        return buf.getvalue()
    except Exception:
        return b""


def model_title(llm: LLMConfig, roles: list[str]) -> str:
    uses = ", ".join(ROLE_NAMES[r] for r in roles)
    return f"{uses[:1].upper()}{uses[1:]}: {PROVIDER_NAMES.get(llm.provider, llm.provider)} {llm.model}"


async def _aclose(client) -> None:
    """Close what a client made for its calls (an httpx or SDK client), before this test's event loop
    ends: each test runs in a loop of its own, and a connection left open outlives it."""
    for name in ("_http", "_client"):
        inner = getattr(client, name, None)
        close = (getattr(inner, "aclose", None) or getattr(inner, "close", None)
                 or getattr(getattr(inner, "transport", None), "close", None))   # (Google's)
        if close is None:
            continue
        try:
            done = close()
            if inspect.isawaitable(done):
                await done
        except Exception:
            log.debug("closing the test's %s failed", name, exc_info=True)


async def test_model(llm: LLMConfig, roles: list[str], speakers: list[str], build=None,
                     send_images: bool = True, stop=lambda: False) -> Result:
    """One model, asked for one short line (with a picture, when its calls send screenshots:
    screen.send_images on and a vision model). `stop`: Ollama's, checked again before it's asked."""
    from .prompts import output_schema

    if build is None:
        from .llm import build_llm as build
    title = model_title(llm, roles)
    key = MODEL_KEYS.get(llm.provider)
    started = time.perf_counter()
    client = None
    try:
        client = build(llm)
        if llm.provider == "ollama" and hasattr(client, "list_models"):
            models = await asyncio.wait_for(client.list_models(), 10)
            if llm.model not in models and f"{llm.model}:latest" not in models:
                return Result(title, False, f"Ollama doesn't have {llm.model}: run  ollama pull {llm.model}  "
                              "then test again.")
            if stop():   # (a round began meanwhile: Ollama is the booth's now)
                return Result(title, None, "Not tried: the test stopped.")
        images = [img] if send_images and llm.vision and (img := _tiny_jpeg()) else None
        res = await asyncio.wait_for(client.complete_json(TEST_SYSTEM, TEST_USER, output_schema(speakers),
                                                          images=images, cache=False),
                                     llm.timeout_seconds + 10)
    except Exception as e:
        r = explain(e, llm.provider, key, llm.model, llm.base_url)
        r.title = title
        return r
    finally:
        await _aclose(client)
    seconds = time.perf_counter() - started
    try:
        said = next((ln.get("text", "") for ln in json.loads(res.text).get("lines", []) if ln.get("text")), "")
    except (ValueError, AttributeError, TypeError):
        said = ""
    if not said:
        return Result(title, False, f"It answered in {seconds:.1f} s but with nothing usable (cut off, or "
                      "refused). Try again; if it keeps happening, the model may not suit this call.")
    return Result(title, True, f"Answered in {seconds:.1f} s: \u201c{said[:80]}\u201d")


TEST_LINES = {
    "pbp": "Testing, testing. This is {name}, in the RoundLocker booth.",
    "color": "And {name} here. If you can hear us both, the booth is good to go.",
}


def _test_line(speaker: str, name: str, first: bool) -> str:
    line = TEST_LINES.get(speaker) or (TEST_LINES["pbp"] if first else TEST_LINES["color"])
    return line.format(name=name)


async def test_jev(cfg: Config, client=None) -> Result:
    """The Jev minimap reader (minimap.provider: jev) asked about a small picture: a question and a box,
    one to each of the two models a read uses. It isn't the commentary's: without it the booth reads
    hazards with its preshot vision model instead."""
    from .minimap import MIN_SIDE, JevMinimap, _key_env

    title = "Jev (the minimap read)"
    key = _key_env(cfg.minimap.via)
    instead = " The booth still talks: it reads the minimap with its preshot model instead."
    if client is None and (why := JevMinimap.available(cfg.minimap.via)):
        return Result(title, None, f"Not running: {why}.{instead}", key=key if "isn't set" in why else None,
                      url=KEY_URLS.get(key) if "isn't set" in why else None)
    started = time.perf_counter()
    model = cfg.minimap.model
    made = None
    try:
        from typesafe_sdk import Box, Image as JevImage, Noul

        jev = JevMinimap(cfg.minimap, client=client)
        made = jev if client is None else None
        state = {"map": JevImage(_tiny_jpeg((MIN_SIDE, MIN_SIDE)))}   # (smaller: "Invalid image dimensions")

        async def ask(name: str, questions: dict) -> tuple[str, BaseException | None]:
            try:
                await asyncio.wait_for(jev._ask(name, state, questions), cfg.minimap.timeout_seconds + 10)
                return name, None
            except Exception as e:
                return JevMinimap.sent_model(cfg.minimap.via, name), e
        for model, error in await asyncio.gather(
                ask(cfg.minimap.model, {"green": Noul(instructions="Is `map` mostly green?")}),
                ask(cfg.minimap.box_model, {"middle": Box(instructions="The middle of `map`")})):
            if error is not None:
                raise error
    except Exception as e:
        r = explain(e, "openrouter" if cfg.minimap.via == "openrouter" else "typesafe", key, model,
                    section="minimap")
        r.title, r.ok, r.detail = title, None, r.detail + instead
        return r
    finally:
        await _aclose(made)
    return Result(title, True, f"Answered in {time.perf_counter() - started:.1f} s.")


async def _streamed(tts, text: str, voice: str, instructions: str | None, first_timeout: float = 30):
    """A line streamed whole, as one clip to play; TimeoutError if no audio comes within first_timeout."""
    import numpy as np

    from .tts.base import Audio

    stream = tts.stream(text, voice, instructions)
    try:
        try:
            blocks = [await asyncio.wait_for(anext(stream), first_timeout)]
        except StopAsyncIteration:
            blocks = []

        async def rest():
            blocks.extend([b async for b in stream])
        if blocks:
            await asyncio.wait_for(rest(), 30)
    finally:
        if hasattr(stream, "aclose"):
            await stream.aclose()
    if not any(len(b) for b in blocks):
        raise RuntimeError("the voice streamed no audio")
    return Audio(samples=np.concatenate(blocks), sample_rate=tts.stream_sample_rate)


FIRST_AUDIO_FLOOR_S = 5.0   # (tried one at a time here, not alongside: give each request longer than the booth)


class _Stopped(Exception):
    """The test was stopped (closed, replaced, or a round started) between a voice's tries."""


def _timed_out(e: BaseException) -> bool:
    """A request that took too long (ours or the provider's own timeout), as against one turned down."""
    import httpx

    return isinstance(e, (asyncio.TimeoutError, httpx.TimeoutException)) or type(e).__name__ == "APITimeoutError"


async def _voiced(cfg: Config, tts, streamed: bool, text: str, voice: str, instructions: str | None,
                  cancelled=lambda: False):
    """A line voiced as the booth voices it: a cloud voice's request that stalls (about 1 in 7 do,
    and never recover) is sent again, up to tts.retries more times, before it counts as failed."""
    remote = getattr(tts, "remote", False)
    tries = cfg.tts.retries + 1 if remote else 1
    for attempt in range(tries):
        if attempt and cancelled():
            raise _Stopped
        try:
            if streamed:
                return await _streamed(tts, text, voice, instructions, max(cfg.tts.first_audio_timeout_seconds, FIRST_AUDIO_FLOOR_S))
            return await asyncio.wait_for(tts.synthesize(text, voice, instructions), 10 if remote else 30)
        except Exception as e:
            if not _timed_out(e) or attempt == tries - 1:
                raise


def _voice_title(cfg: Config, provider: str | None) -> str:
    return f"Voices: {PROVIDER_NAMES.get(provider, provider)}" + (
        "" if provider == cfg.tts.provider else " (a fallback)")


async def test_voice(cfg: Config, provider: str, play, make=None, cancelled=lambda: False) -> Result:
    """Each commentator says a line in `provider`'s voices, through the speakers."""
    if make is None:
        from .tts import _one as make
    title = _voice_title(cfg, provider)
    key = VOICE_KEYS.get(provider)
    names = []
    started = time.perf_counter()
    tts = None
    try:
        tts = make(cfg.tts, provider)
        # (as the booth voices live lines: streamed, when tts.stream is on, a different call to some)
        streamed = cfg.tts.stream and getattr(tts, "remote", False) and hasattr(tts, "stream")
        for i, (speaker, persona) in enumerate(cfg.personas.items()):
            if cancelled():
                break
            voice, instructions = cfg.tts.voice_for(provider, speaker, cfg.commentary.language)
            line = _test_line(speaker, persona.name, i == 0)
            audio = await _voiced(cfg, tts, streamed, line, voice, instructions, cancelled)
            if audio is None:
                return Result(title, None, "This voice only prints lines (no sound): pick a real voice to hear the booth.")
            if cancelled():
                break
            await play(audio)
            names.append(persona.name)
        if len(names) < len(cfg.personas):
            return Result(title, None, "Stopped before every commentator spoke.", extra={"interrupted": True})
    except _Stopped:
        return Result(title, None, "Stopped before every commentator spoke.", extra={"interrupted": True})
    except Exception as e:
        r = explain(e, provider, key, cfg.tts.openai_model if provider == "openai" else None, section="tts")
        r.title = title
        if type(e).__name__ == "QuotaExhausted" and "quota" in _body(e):   # (as explain: surely the allowance)
            r.extra["quota"] = provider
        return r
    finally:
        await _aclose(tts)
    return Result(title, True, f"{' and '.join(names)} spoke ({time.perf_counter() - started:.1f} s).",
                  extra={"spoke": True})


def round_now(log_dir, since: float | None = None) -> bool | None:
    """Whether the booth is in a round (or still talking after one), from the status it keeps in
    log_dir/round.json; None when that can't be told (no status, or none written lately, or before
    `since`: a booth since restarted hasn't said)."""
    from pathlib import Path

    from .config import ROUND_STATUS, ROUND_STATUS_EVERY_S

    try:
        status = json.loads((Path(log_dir) / ROUND_STATUS).read_text(encoding="utf-8"))
        if time.time() - float(status["updated"]) > 4 * ROUND_STATUS_EVERY_S:   # (the booth may have stopped)
            return None
        if since is not None and float(status["updated"]) < since:
            return None
        return bool(status["round"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


ROUND_STARTED = "A round started, so the test stopped before playing anything more: test the sound between rounds."


def chime():
    """A short two-note chime, to check the speakers with no voice to hear."""
    import numpy as np

    from .tts.base import Audio

    rate = 24_000
    parts = []
    for freq in (660.0, 880.0):
        t = np.arange(int(rate * 0.25)) / rate
        parts.append((0.3 * np.sin(2 * np.pi * freq * t) * np.minimum(1, (0.25 - t) * 20)).astype("float32"))
    return Audio(samples=np.concatenate(parts), sample_rate=rate)


async def test(cfg: Config, report: Callable[[Result], None], paired: bool = False,
               play: Callable[[Any], Awaitable[None]] | None = None, build=None, make=None,
               cancelled: Callable[[], bool] = lambda: False, jev=None,
               in_round: Callable[[], bool | None] | None = None) -> list[Result]:
    """The whole booth: each model (and Jev, if it reads the minimap), then each voice through the
    speakers (or, with no voice working, a chime to check them). `report` hears each Result as it's
    known. Paired with RoundLocker Cloud, the models and voices are the cloud's: just the speakers.
    `cancelled`: the test was replaced or closed; nothing more is played (or paid for) once it is.
    `in_round`: whether a round is on (default: the booth's round.json); nothing is played over one."""
    if in_round is None:
        def in_round():
            return round_now(cfg.log_dir)

    def stop() -> bool:
        return cancelled() or in_round() is True
    if play is None:
        from .speech import play
    results: list[Result] = []
    interrupted = False

    def tell(r: Result) -> None:
        r.detail = redact(r.detail)
        results.append(r)
        report(r)
    if paired:
        tell(Result("Models and voices", None, "RoundLocker Cloud supplies them while this PC is paired: no keys to check."))
    else:
        if not cfg.commentary.enabled:
            tell(Result("The AI booth is off", None, "Turn it on from the tray once these pass; until then it "
                        "records shots without talking."))
        speakers = list(cfg.personas)
        # One Ollama answers one request at a time: its models are tried in turn, each timed from its start.
        turns: dict[str, asyncio.Lock] = {}

        async def probe(llm: LLMConfig, roles: list[str]) -> Result:
            if cancelled():   # (closed before it began: nothing to pay for)
                return Result(model_title(llm, roles), None, "Not tried: the test stopped.")
            if llm.provider != "ollama":
                return await test_model(llm, roles, speakers, build, cfg.screen.send_images)
            async with turns.setdefault((llm.base_url or "http://localhost:11434").rstrip("/"), asyncio.Lock()):
                if stop():   # (waited its turn past the test's end, or into a round: leave Ollama be)
                    return Result(model_title(llm, roles), None, "Not tried: the test stopped.")
                return await test_model(llm, roles, speakers, build, cfg.screen.send_images, stop)
        checks = [probe(llm, roles) for llm, roles in model_groups(cfg)]
        if cfg.minimap.provider == "jev" and not cfg.canned.model_free and not cancelled():
            checks.append(test_jev(cfg, jev))
        for done in asyncio.as_completed(checks):
            tell(await done)
        spent: list[Result] = []
        optional = {n.key for n in missing(cfg, logins=False) if not n.required}
        for provider in voice_providers(cfg):
            if stop():
                break
            if VOICE_KEYS.get(provider) in optional:   # every line canned in the pack's voices
                tell(Result(_voice_title(cfg, provider), None, "Not needed: every line is canned in the pack's "
                            "voices. Without its key the few stock lines go unsaid."))
                continue
            r = await test_voice(cfg, provider, play, make, stop)
            if r.extra.get("interrupted"):
                interrupted = True
                break
            if r.ok is False and r.extra.get("quota"):
                spent.append(r)   # (told once the paid voice's result says what it means)
            else:
                tell(r)
        # A spent free allowance hands the line to the paid voice (tts/tiered.py): fine, if that one spoke.
        paid = cfg.tts.paid_provider
        paid_ok = any(r.extra.get("spoke") and r.title == _voice_title(cfg, paid) for r in results)
        for r in spent:
            if paid_ok and r.extra["quota"] != paid:
                r.ok = None
                r.detail += f" Until it's back, the booth hands over to {PROVIDER_NAMES.get(paid, paid)}, which spoke."
            tell(r)
    if cancelled():
        return results
    if interrupted or in_round() is True:
        tell(Result("Sound", None, ROUND_STARTED, extra={"interrupted": True}))
        return results
    if not any(r.extra.get("spoke") for r in results):
        try:
            await play(chime())
            tell(Result("Speakers", True, "Played a chime.", extra={"chime": True}))
        except Exception as e:
            tell(Result("Speakers", False, f"Couldn't play a sound: {e}"))
    return results


NOT_HEARD = ("The booth plays to Windows' default sound output. Click the speaker by the clock and check "
             "the output device is the one you're listening on (GSPro may use another, like a projector's "
             "HDMI), and that Python isn't muted in the volume mixer. Then test again.")
