"""A paired booth's settings from RoundLocker Cloud (commentator/cloud_settings.py, engine/web_settings.py):
the website-owned ones are the app's defaults with the kept document laid over them, the PC's and the
service's stay the profile's; fetched only when the sync's revision moves, the last good copy kept
through failures; taken up between rounds; and nothing of it self-hosted or replaying."""
import asyncio
import json
import sys

import httpx
import pytest
import yaml

from commentator import cloud, cloud_leagues, cloud_settings
from commentator.config import Config, load_config
from tests.test_cloud import API, FakeAPI, mock_http, paired_cfg
from tests.test_cloud_leagues import L1, Leagues, _cl, _sync

DOC = {"commentary": {"language": "fr"},
       "personas": {"pbp": {"name": "Ian", "style": "Calm, polished play-by-play voice."}},
       "tts": {"openai_voices": {"pbp": "onyx"}, "provider": "azure"},   # (the voice provider: the service's)
       "news": {"enabled": True}, "chat": {"max_words": 20}}


class Booth(Leagues):
    """The cloud's league routes, and its booth settings: GET /api/settings (booth_settings.py) and the
    sync's `settings_revision`."""

    def __init__(self, api):
        super().__init__(api)
        self.revision, self.settings = 0, {}

    def save(self, settings, league=None):   # (an admin saves the booth on the site)
        if league is not None:
            return super().save(league)
        self.revision, self.settings = self.revision + 1, settings

    def __call__(self, req):
        path = req.url.path
        if path != "/api/settings":
            got = super().__call__(req)
            if path == "/api/sync" and got is not None and got.status_code == 200:
                return httpx.Response(200, json=got.json() | {"settings_revision": self.revision})
            return got
        if req.headers.get("X-RoundLocker-Device") not in self.api.access:
            return httpx.Response(401, json={"error": "access_token_invalid", "action": "retry", "message": "no"})
        self.calls.append((path, req.headers.get("If-None-Match")))
        if path in self.answers:
            return self.answers.pop(path)
        return httpx.Response(200, json={"format": 1, "revision": self.revision, "settings": self.settings,
                                         "updated_at": None})


@pytest.fixture(autouse=True)
def _a_run_of_its_own(monkeypatch):
    monkeypatch.setattr(cloud_settings, "_LEFT", set())   # (what this process has left: per test)


@pytest.fixture
def api(monkeypatch):
    fake = FakeAPI()
    mock_http(monkeypatch, fake)
    return fake


@pytest.fixture
def booth(tmp_path, api):
    """A paired PC's profile, its config.yaml set by hand, and the cloud's routes."""
    paired_cfg(tmp_path, api)
    prof = cloud.locate()
    own = yaml.safe_load(prof.config.read_text())
    own["commentary"] |= {"language": "de", "opener": False}
    own["personas"] = {"pbp": {"name": "Pia", "style": "x"}, "color": {"name": "Cole", "style": "y"}}
    own["tts"] |= {"provider": "google", "openai_voices": {"pbp": "alloy", "color": "echo"}, "speed": 1.3}
    own["llm"]["live"]["model"] = "my-own-model"
    own["screen"] = {"monitor": 2}
    prof.config.write_text(yaml.safe_dump(own))
    return prof, Booth(api)


def _cfg(prof, **kw):
    return cloud.booth_config(load_config(prof.config), prof, **kw)


def _keep(logs, revision, settings, bound):
    logs.mkdir(parents=True, exist_ok=True)
    cloud_settings.path_for(logs).write_text(json.dumps(
        {"v": 1, "bound": list(bound), "revision": revision, "settings": settings}))


# ---- laid over the profile's config, by owner ---------------------------------------------------------

def test_before_the_first_save_the_profiles_own_config_stands(booth):
    prof, b = booth
    done = _sync(prof)
    assert done.settings is None and ("/api/settings", None) not in b.calls   # (revision 0: never saved)
    assert not cloud_settings.path_for(prof.logs).exists()
    cfg = _cfg(prof)
    assert cfg.commentary.language == "de" and not cfg.commentary.opener and cfg.personas["color"].name == "Cole"
    assert cfg.tts.openai_voices == {"pbp": "alloy", "color": "echo"} and cfg.tts.speed == 1.3
    assert cloud_settings.started is None


def test_the_website_owned_settings_are_the_defaults_with_the_document_over_them(booth):
    prof, b = booth
    b.save(DOC | {"tts": DOC["tts"] | {"google_voices": {"pbp": "en-US-Chirp3-HD-Charon"}}})
    assert _sync(prof).settings == 1
    cfg, d = _cfg(prof), Config()
    # web, set: the document's; a section field by field, a field's value (a map) whole
    assert cfg.commentary.language == "fr" and cfg.news.enabled
    assert cfg.tts.openai_voices == {"pbp": "onyx"}
    assert cfg.tts.voice_for(cfg.tts.provider, "pbp", cfg.commentary.language) == ("fr-FR-Chirp3-HD-Charon", None)
    # web, not set: the app's default, not the profile's
    assert cfg.commentary.opener is d.commentary.opener and cfg.tts.speed == d.tts.speed
    # personas whole: the document's roles only
    assert list(cfg.personas) == ["pbp"] and cfg.personas["pbp"].name == "Ian"
    # Routes are the service's; capture stays the PC's.
    assert cfg.tts.provider == cfg.llm.live.provider == "shotcast" and cfg.screen.monitor == 2
    assert cfg.log_dir == str(prof.logs)
    # the chat's settings from the document; it's on with the stream (off here) unless they turn it off
    assert cfg.chat.max_words == 20 and not cfg.chat.enabled and cfg.chat.table is None
    assert cloud_settings.started[0] == 1


def _stream(prof, on=True):
    own = yaml.safe_load(prof.config.read_text())
    own["live"] = {"enabled": on}
    prof.config.write_text(yaml.safe_dump(own))


@pytest.mark.parametrize("doc", [{}, {"live": {"enabled": False, "with_rounds": False}}])
def test_the_stream_is_each_bays_own_whatever_the_document_says(booth, doc):
    """(The owner's default, 2026-11-28: in cloud mode `live` is the bay's own setting; the cloud's
    paid-bay rules decide whether it may stream.) The chat goes with the stream."""
    prof, b = booth
    _stream(prof)
    _keep(prof.logs, 1, doc, prof.bound)
    cfg = _cfg(prof)
    assert cfg.live.enabled and cfg.live.with_rounds and cfg.chat.enabled
    _stream(prof, False)
    _keep(prof.logs, 2, {"live": {"enabled": True}}, prof.bound)
    assert not _cfg(prof).live.enabled and not _cfg(prof).chat.enabled
    assert "live" not in cloud_settings.web_fields() and not cloud_settings.owned(("live", "enabled"))


def test_the_chat_goes_with_the_stream_unless_the_document_turns_it_off(booth):
    prof, b = booth
    _stream(prof)
    _keep(prof.logs, 1, {"chat": {"max_words": 20}}, prof.bound)
    assert _cfg(prof).chat.enabled and _cfg(prof).chat.max_words == 20
    _keep(prof.logs, 2, {"chat": {"enabled": False}}, prof.bound)
    assert not _cfg(prof).chat.enabled


@pytest.mark.parametrize("bad", [{"personas": {}}, {"tts": {"voices": {}}}, {"tts": {"openai_voices": {}}},
                                 {"tts": {"google_voices": {}}}, {"tts": {"azure_voices": {}}},
                                 {"commentary": {"tone": "unknown"}}])
def test_a_document_the_booth_couldnt_run_is_refused_and_the_last_good_stays(booth, bad):
    prof, b = booth
    with pytest.raises(cloud_settings.Bad):
        cloud_settings.parse(bad)
    b.save(DOC)
    _sync(prof)
    b.save(bad)
    done = _sync(prof)
    assert done.settings is None and "settings" in done.settings_failed
    assert json.loads(cloud_settings.path_for(prof.logs).read_text())["revision"] == 1


def test_the_config_laid_at_start_is_each_booth_configs_own(booth):
    prof, b = booth
    _keep(prof.logs, 1, DOC, prof.bound)
    _cfg(prof)
    assert cloud_settings.started[0] == 1
    _cfg(prof, replay=True)
    assert cloud_settings.started is None


def test_a_kept_document_this_app_cant_take_or_another_pairings_isnt_used(booth, caplog):
    prof, b = booth
    _keep(prof.logs, 3, {"commentary": {"language": 7}}, prof.bound)   # (a newer app's, say)
    assert _cfg(prof).commentary.language == "de" and cloud_settings.started is None
    assert "can't be used" in caplog.text
    _keep(prof.logs, 3, DOC, ["https://elsewhere", "t9", "d9"])
    assert _cfg(prof).commentary.language == "de"


def test_unknown_keys_are_ignored_and_league_file_isnt_a_booth_setting():
    cfg = cloud_settings.parse({"league_file": "x.json", "commentary": {"language": "fr", "newer": 1}, "newer": {}})
    assert cfg.league_file is None and cfg.commentary.language == "fr"
    assert "league_file" not in cloud_settings.web_fields()
    with pytest.raises(cloud_settings.Bad):
        cloud_settings.parse({"commentary": "fr"})


def test_the_models_stay_the_services_after_openrouter():
    """#49 (OpenRouter for every model call) added llm.provider openrouter, llm.*.openrouter and
    minimap.via: all of them the service's, so the document never chooses a model."""
    fields = cloud_settings.web_fields()
    assert "llm" not in fields and "minimap" not in fields
    assert "provider" not in fields["tts"] and "openai_model" not in fields["tts"]
    cfg = cloud_settings.parse({"llm": {"live": {"provider": "openrouter"}}, "minimap": {"via": "openrouter"}})
    assert cfg.llm.live.provider == Config().llm.live.provider and cfg.minimap.via == "typesafe"


# ---- the sync ---------------------------------------------------------------------------------------

def test_the_settings_are_fetched_only_when_the_revision_moves(booth):
    prof, b = booth
    b.save(DOC)
    assert _sync(prof).settings == 1
    assert [c for c in b.calls if c[0] == "/api/settings"] == [("/api/settings", None)]
    b.calls.clear()
    assert _sync(prof).settings is None and all(c[0] != "/api/settings" for c in b.calls)   # (no ETag: not asked)
    b.save({"commentary": {"language": "es"}})
    assert _sync(prof).settings == 2
    kept = json.loads(cloud_settings.path_for(prof.logs).read_text())
    assert kept == {"v": 1, "bound": list(prof.bound), "revision": 2, "settings": {"commentary": {"language": "es"}}}


@pytest.mark.parametrize("answer", [
    httpx.Response(500, json={"detail": "boom"}),
    httpx.Response(403, json={"error": "not_in_plan", "action": "fix", "message": "no booth settings"}),
    httpx.Response(404, text="a proxy's page"),
    httpx.Response(200, text="not json"),
    httpx.Response(200, json={"format": 1, "revision": 2}),                                   # (not whole)
    httpx.Response(200, json={"format": 1, "revision": 2, "settings": {"news": {"enabled": "maybe"}}}),
    httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "rate_limited"}),
])
def test_a_failed_fetch_keeps_the_last_good_copy_and_asks_again_next_time(booth, answer):
    prof, b = booth
    lg = b
    lg.add(L1)
    b.save(DOC)
    _sync(prof)
    before = cloud_settings.path_for(prof.logs).read_bytes()
    b.save({"commentary": {"language": "es"}})
    b.answers["/api/settings"] = answer
    done = _sync(prof)
    assert done.settings is None and done.settings_failed and done.pairs == 1   # (the leagues' sync stands)
    assert cloud_settings.path_for(prof.logs).read_bytes() == before
    assert _cfg(prof).commentary.language == "fr"
    assert _sync(prof).settings == 2 and _cfg(prof).commentary.language == "es"


def test_a_format_this_app_doesnt_read_is_left(booth, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="commentator.cloud_settings")
    prof, b = booth
    b.save(DOC)
    b.answers["/api/settings"] = httpx.Response(200, json={"format": 2, "revision": 1, "settings": {}})
    done = _sync(prof)
    assert done.settings is None and not done.settings_failed and not cloud_settings.path_for(prof.logs).exists()
    assert "doesn't read" in caplog.text
    b.calls.clear()
    _sync(prof)   # (once a run for that revision: not asked again)
    assert all(c[0] != "/api/settings" for c in b.calls)
    b.save(DOC)
    assert _sync(prof).settings == 2


def test_a_fetched_revision_newer_than_the_syncs_is_kept_as_its_own(booth):
    prof, b = booth
    b.save(DOC)
    b.save({"commentary": {"language": "es"}})
    real = b.__call__

    def behind(req):   # (the sync read before the second save)
        got = real(req)
        if req.url.path == "/api/sync":
            return httpx.Response(200, json=got.json() | {"settings_revision": 1})
        return got
    b.api.hook = behind
    assert _sync(prof).settings == 2
    b.calls.clear()
    b.api.hook = b
    assert _sync(prof).settings is None and all(c[0] != "/api/settings" for c in b.calls)
    assert _cfg(prof).commentary.language == "es"


def test_a_429_on_the_settings_says_settings(booth):
    prof, b = booth
    b.add(L1)
    b.save(DOC)
    b.answers["/api/settings"] = httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "rate_limited"})
    done = _sync(prof)
    assert "settings allowance" in done.settings_failed and "league" not in done.settings_failed
    assert done.pairs == 1


def test_the_settings_are_fetched_even_when_the_kept_leagues_cant_be_read(booth):
    prof, b = booth
    b.save(DOC)
    (cloud_leagues.folder_for(prof.logs) / cloud_leagues.SETUPS).mkdir(parents=True)   # (reading it fails)
    with pytest.raises(OSError):
        _sync(prof)
    assert json.loads(cloud_settings.path_for(prof.logs).read_text())["revision"] == 1


def test_forgetting_waits_for_a_sync_under_way(booth):
    from commentator.locks import file_lock

    prof, b = booth
    b.save(DOC)
    _sync(prof)
    with file_lock(cloud_leagues.lock_path(cloud_leagues.folder_for(prof.logs)), 5, "test"):
        with pytest.raises(TimeoutError):
            cloud_settings.forget(prof.logs, wait=0.2)
    assert cloud_settings.forget(prof.logs) and not cloud_settings.path_for(prof.logs).exists()


def test_the_cloud_sync_command_says_so(booth, capsys):
    prof, b = booth
    b.save(DOC)
    cloud.main(["sync"])
    assert "Booth settings: revision 1 kept" in capsys.readouterr().out
    b.save({})
    b.answers["/api/settings"] = httpx.Response(500, json={"detail": "boom"})
    with pytest.raises(SystemExit, match="the booth settings"):
        cloud.main(["sync"])


def test_unpairing_deletes_the_kept_settings(booth):
    prof, b = booth
    b.save(DOC)
    _sync(prof)
    cloud.main(["unpair"])
    assert not cloud_settings.path_for(prof.logs).exists()


# ---- taken up between rounds ---------------------------------------------------------------------------

BOUND = ("https://api.test", "tn_1", "dv_1")


def _paired_engine(tmp_path, monkeypatch, settings=None, *, prof=None):
    from tests.test_round import _engine

    e = _engine(tmp_path)
    e.cfg.source.type = "gspro"
    if prof is None:
        prof = cloud.Profile(home=tmp_path, bound=BOUND)
    monkeypatch.setattr(cloud, "startup", prof)
    monkeypatch.setattr(cloud_settings, "started", None)
    if settings is not None:
        _keep(prof.logs, 1, settings, prof.bound)
        assert cloud_settings.lay(e.cfg, prof) is not None   # (as booth_config does at start)
    e._start_league_picks()
    e._start_web_settings()
    return e


async def test_a_new_document_is_taken_up_as_the_next_round_is_picked_never_before(tmp_path, monkeypatch):
    from commentator.engine.core import Engine

    async def no_news(self):   # (no feed is read in a test)
        pass

    monkeypatch.setattr(Engine, "_news_loop", no_news)
    e = _paired_engine(tmp_path, monkeypatch, DOC)
    assert e._web_settings["revision"] == 1 and e.cfg.personas["pbp"].name == "Ian"
    tts = e.cfg.tts
    _keep(tmp_path / "logs", 2, {"personas": {"pbp": {"name": "Ian", "style": "calm"},
                                              "color": {"name": "Rex", "style": "wry"}},
                                 "commentary": {"language": "es"}, "tts": {"openai_voices": {"pbp": "sage"}},
                                 "news": {"enabled": True, "per_nine": 1}}, BOUND)
    assert e.cfg.commentary.language == "fr" and "Rex" not in e._persona_names and e.news is None
    e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert e._web_settings["revision"] == 2
    assert e.cfg.commentary.language == "es" and e.speakers == ["pbp", "color"] and "Rex" in e._persona_names
    assert "Rex" in e._system_practice and set(e.schema["properties"]["lines"]["items"]["properties"]["speaker"]["enum"]) \
        == {"pbp", "color"}
    assert e.cfg.tts is tts and tts.openai_voices == {"pbp": "sage"}   # (the voice reads the same object)
    assert e.news is not None and e._news_task is not None and e.cfg.news.per_nine == 1
    e._pick_round(["MikeD", "Sarah"], "Pebble Beach")   # (nothing new: nothing done)
    assert e._web_settings["revision"] == 2


async def test_tone_synced_mid_round_first_reaches_the_model_on_the_next_round(tmp_path, booth, monkeypatch):
    from unittest.mock import AsyncMock

    from commentator.hud import Hud
    from commentator.models import RoundEndEvent, Shot, ShotEvent
    from commentator.prompts import BOOTH_TONES
    from tests.test_cloud_league import _start

    prof, b = booth
    e = _paired_engine(tmp_path, monkeypatch, prof=prof)
    commentary = {"opener": False, "interest_threshold": 0}   # every shot gets a model call
    b.save({"commentary": commentary})
    assert _sync(prof).settings == 1
    first = await _start(e, others=())
    assert first and not first.ended
    b.save({"commentary": commentary | {"tone": "roast"}})
    assert _sync(prof).settings == 2

    capture = AsyncMock(wraps=e.live_llm.complete_json)
    monkeypatch.setattr(e.live_llm, "complete_json", capture)

    async def drive(tone):
        capture.reset_mock()
        tee = Hud(player_text="MikeD E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards", lie="tee")
        await e.handle_shot(ShotEvent(shot=Shot(club="DR", carry=250), hud_hint=tee, impact_hud_hint=tee, landed=True))
        assert e.state.shots[-1].round_id == e.round.id
        assert capture.await_count and all(BOOTH_TONES[tone] in call.args[0] for call in capture.await_args_list)

    await drive("broadcast")
    await e.handle_round_end(RoundEndEvent(reason="quit early", abandoned=True))
    second = await _start(e, others=())
    assert first.ended and second.id != first.id
    await drive("roast")


async def test_only_what_the_document_changed_is_taken_up(tmp_path, monkeypatch):
    e = _paired_engine(tmp_path, monkeypatch, {"commentary": {"language": "fr"}})
    e.set_commentary(False)   # (the overlay's switch, or --no-commentary: the booth's own)
    _keep(tmp_path / "logs", 2, {"commentary": {"language": "fr"}, "trivia": {"per_round": 1}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert not e.commentary_on and e.cfg.trivia.per_round == 1
    _keep(tmp_path / "logs", 3, {"commentary": {"language": "fr", "enabled": False}}, BOUND)
    e.set_commentary(True)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert not e.commentary_on   # (turned off on the web)


async def test_the_first_document_lands_on_a_booth_started_on_its_own_config(tmp_path, monkeypatch):
    e = _paired_engine(tmp_path, monkeypatch)
    assert e._web_settings["revision"] == 0
    e.cfg.commentary.language = "de"
    e._web_settings["values"]["commentary.language"] = "de"
    _keep(tmp_path / "logs", 1, {"weather": {"enabled": False}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert e.cfg.commentary.language == "en"   # (the app's default: the document doesn't set it)


async def test_the_stream_and_chat_wait_for_the_next_start(tmp_path, monkeypatch):
    e = _paired_engine(tmp_path, monkeypatch, {})
    _keep(tmp_path / "logs", 2, {"live": {"enabled": True}, "chat": {"max_words": 20}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert not e.cfg.live.enabled and e.cfg.chat.max_words != 20 and e._web_settings["revision"] == 2


async def test_an_opener_written_under_the_old_settings_is_written_again(tmp_path, monkeypatch):
    from types import SimpleNamespace

    e = _paired_engine(tmp_path, monkeypatch, DOC)
    e._pending_opening, e._opener_prepared_for, gen = SimpleNamespace(aired=False), frozenset({"mike"}), e._opener_gen
    _keep(tmp_path / "logs", 2, {"personas": {"host": {"name": "Bea", "style": "bright"}},
                                 "tts": {"voices": {"host": "af_bella"}, "openai_voices": {"host": "sage"},
                                         "google_voices": {"host": "g"}, "azure_voices": {"host": "a"}}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert e._pending_opening is None and e._opener_gen == gen + 1 and e._opener_prepared_for == frozenset()
    assert e.speakers == ["host"] and "Bea" in e._system_practice
    aired = e._pending_opening = SimpleNamespace(aired=True)   # (one that played over the load stays)
    _keep(tmp_path / "logs", 3, {"personas": {"host": {"name": "Bo", "style": "bright"}},
                                 "tts": {"voices": {"host": "af_bella"}, "openai_voices": {"host": "sage"},
                                         "google_voices": {"host": "g"}, "azure_voices": {"host": "a"}}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert e._pending_opening is aired and e._persona_names == ["Bo"]


async def test_a_take_up_that_fails_still_picks_the_round_and_is_tried_again(tmp_path, monkeypatch, caplog):
    from commentator.engine.core import Engine

    e = _paired_engine(tmp_path, monkeypatch, DOC)
    real, calls = Engine._settings_changed, []

    def once(self, *a):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(self, *a)
    monkeypatch.setattr(Engine, "_settings_changed", once)
    _keep(tmp_path / "logs", 2, {"commentary": {"language": "es"}}, BOUND)
    assert e._pick_round(["MikeD"], "Pebble Beach") is not None
    assert e._web_settings["revision"] == 1 and "couldn't be taken up" in caplog.text
    e._pick_round(["MikeD"], "Pebble Beach")
    assert e._web_settings["revision"] == 2 and len(calls) == 2 and e.cfg.commentary.language == "es"


async def test_commentary_and_news_turned_on_in_one_revision(tmp_path, monkeypatch):
    from commentator.engine.core import Engine

    async def idle(self):
        await asyncio.sleep(3600)
    monkeypatch.setattr(Engine, "_news_loop", idle)
    e = _paired_engine(tmp_path, monkeypatch, {"commentary": {"enabled": False}})
    e.set_commentary(False)
    _keep(tmp_path / "logs", 2, {"commentary": {"enabled": True}, "news": {"enabled": True}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    await asyncio.sleep(0)
    assert e.commentary_on and e.news is not None
    news = [t for t in asyncio.all_tasks() if t.get_name() == "news" and not t.done()]
    assert news == [e._news_task]   # (one loop: set_commentary's own was replaced)
    _keep(tmp_path / "logs", 3, {"commentary": {"enabled": True}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    await asyncio.sleep(0)
    assert e.news is None and not [t for t in asyncio.all_tasks() if t.get_name() == "news" and not t.done()]


async def test_the_weather_loop_starts_again_for_a_new_place(tmp_path, monkeypatch):
    from commentator.engine.core import Engine

    async def idle(self):
        await asyncio.sleep(3600)
    monkeypatch.setattr(Engine, "_weather_loop", idle)
    e = _paired_engine(tmp_path, monkeypatch, {})
    _keep(tmp_path / "logs", 2, {"weather": {"enabled": True, "location": "Boston"}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    first = e._weather_task
    assert e.weather is not None and first is not None
    _keep(tmp_path / "logs", 3, {"weather": {"enabled": True, "location": "Denver"}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    await asyncio.sleep(0)
    assert first.cancelled() and e._weather_task is not first and e.weather.location == "Denver"


async def test_a_recording_only_booth_waits_for_its_next_start_to_go_on_air(tmp_path, monkeypatch, caplog):
    import logging
    from types import SimpleNamespace

    caplog.set_level(logging.INFO)
    e = _paired_engine(tmp_path, monkeypatch, {"commentary": {"enabled": False}})
    e.set_commentary(False)
    e.live_llm = SimpleNamespace(provider="off")   # (as __main__'s recording engine has it)
    _keep(tmp_path / "logs", 2, {"commentary": {"enabled": True}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert not e.commentary_on and "when it starts again" in caplog.text


async def test_asides_turned_on_get_their_own_model_and_the_altitudes_are_replaced(tmp_path, monkeypatch):
    from commentator import llm
    from commentator.config import LLMConfig

    e = _paired_engine(tmp_path, monkeypatch, {"commentary": {"course_altitude_ft": {"Wynn": 2080, "Old": 50}}})
    e.carry.altitude = dict(e.cfg.commentary.course_altitude_ft) | {"Played": 900}   # (one read in play)
    e.cfg.llm.news = LLMConfig()
    built = []
    monkeypatch.setattr(llm, "build_llm", lambda c: built.append(c) or "news model")
    _keep(tmp_path / "logs", 2, {"trivia": {"enabled": True}, "commentary": {"course_altitude_ft": {"Wynn": 2100}}},
          BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert e.news_llm == "news model" and built == [e.cfg.llm.news]
    assert e.carry.altitude == {"Wynn": 2100, "Played": 900}


def test_the_health_warning_says_commentary_is_on_on_the_website(tmp_path, monkeypatch):
    from commentator.engine.core import Engine
    from tests.test_round import _engine

    real = Engine.__init__
    monkeypatch.setattr(cloud_settings, "started", (1, {}))
    monkeypatch.setattr(Engine, "__init__", lambda self, **kw: real(self, **kw | {"commentary_unavailable": "no key"}))
    e = _engine(tmp_path)
    assert "Commentary is on in the booth settings on the website" in e.health.status()[1][0]


# ---- self-hosted, replaying ------------------------------------------------------------------------------

def test_self_hosted_or_replaying_nothing_runs_no_file_is_made_and_the_module_isnt_imported(tmp_path, api, monkeypatch):
    from tests.test_round import _engine

    import commentator

    monkeypatch.delitem(sys.modules, "commentator.cloud_settings")
    monkeypatch.delattr(commentator, "cloud_settings")   # (else `from . import` finds it without importing)
    cfg = Config(log_dir=str(tmp_path / "self"))
    assert cloud.booth_config(cfg, None) is cfg
    e = _engine(tmp_path / "self")   # (cloud.startup None: self-hosted)
    e._start_web_settings()
    e._pick_round(["MikeD"], "Pebble Beach")
    assert e._web_settings is None and "commentator.cloud_settings" not in sys.modules

    paired_cfg(tmp_path / "paired", api)
    monkeypatch.delitem(sys.modules, "commentator.cloud_settings", raising=False)
    monkeypatch.delattr(commentator, "cloud_settings", raising=False)
    prof = cloud.locate()
    _keep(prof.logs, 1, DOC, prof.bound)
    monkeypatch.setattr(cloud, "startup", prof)
    assert _cfg(prof, replay=True).commentary.language == "en"   # (`run --replay`: the profile's own)
    e = _engine(tmp_path / "replay")
    e.cfg.source.type = "replay"
    e._start_web_settings()
    assert e._web_settings is None and "commentator.cloud_settings" not in sys.modules


def test_a_paired_booths_sync_without_settings_makes_no_file(booth):
    prof, b = booth
    b.add(L1)
    cloud_leagues.sync(_cl(prof), prof.logs)
    assert not cloud_settings.path_for(prof.logs).exists()



# ---- the tray ---------------------------------------------------------------------------------------------

def _tray(prof, monkeypatch):
    from commentator import tray

    opened, told = [], []
    monkeypatch.setattr(tray.webbrowser, "open", opened.append)
    monkeypatch.setattr(tray, "AutoPublisher", lambda *a, **kw: None)
    t = tray.Tray(prof.home, load_config(prof.config), paired=prof)
    t.info = told.append
    t.booth.state = "running"
    return t, opened, told


def test_the_paired_trays_ai_switch_is_on_the_website_once_it_sets_the_booth(booth, monkeypatch):
    prof, b = booth
    t, opened, told = _tray(prof, monkeypatch)
    assert t.web_settings() is None and "website" not in t.status()   # (nothing kept: config.yaml's, as before)
    _keep(prof.logs, 1, {"commentary": {"enabled": False}}, prof.bound)
    before = prof.config.read_text()
    restarted = []
    t.restart_booth = lambda *a: restarted.append(1)
    t.toggle_commentary()
    assert prof.config.read_text() == before and restarted == []
    assert opened == [f"{API}/leagues/lg1/#booth"] and "on the website" in told[0]
    assert not t._commentary_on() and t.status().startswith("Recording shots (set on the website)")
    _keep(prof.logs, 2, {}, prof.bound)   # (on: the app's default)
    assert t._commentary_on() and t.status().startswith("Commentary on (set on the website)")


def test_paired_tray_switch_does_not_prompt_for_keys_before_website_settings(booth, monkeypatch):
    prof, _ = booth
    own = yaml.safe_load(prof.config.read_text())
    own["commentary"]["enabled"] = False
    prof.config.write_text(yaml.safe_dump(own))
    t, _, told = _tray(prof, monkeypatch)
    restarted = []
    t.restart_booth = lambda: restarted.append(True)
    t.settings = lambda *a: pytest.fail("paired booth asked for provider keys")
    t.toggle_commentary()
    assert restarted and t._commentary_on() and not told


def test_the_paired_settings_show_the_websites_settings_read_only(booth):
    from commentator import tray_ui

    prof, b = booth
    web = cloud_settings.parse({"commentary": {"language": "fr"}, "personas": {"pbp": {"name": "Ian", "style": "x"}}})
    assert tray_ui.web_text(web, ("commentary", "language"), "choice:en|fr") == "fr (set on the website)"
    assert tray_ui.web_text(web, ("commentary", "enabled"), "bool") == "on (set on the website)"
    assert tray_ui.web_text(web, ("personas", "pbp", "name"), "str") == "Ian (set on the website)"
    assert tray_ui.web_text(web, ("personas", "color", "name"), "str").startswith("none")
    for keys in (("llm", "live", "model"), ("tts", "provider"), ("screen", "monitor"), ("live", "enabled")):
        assert tray_ui.web_text(web, keys, "str") is None   # (the PC's and the service's: edited here)
    tray_ui.check_paired_changes({("commentary", "language"): "de"}, {})   # (none kept: config.yaml's)
    with pytest.raises(ValueError, match="Set on the website"):
        tray_ui.check_paired_changes({("commentary", "language"): "de"}, {}, web=True)
    with pytest.raises(ValueError, match="Not used while"):
        tray_ui.check_paired_changes({("llm", "live", "model"): "x", ("tts", "provider"): "google"}, {}, web=True)
