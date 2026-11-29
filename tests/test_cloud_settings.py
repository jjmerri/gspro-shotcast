"""A paired booth's settings from Shotcast Cloud (commentator/cloud_settings.py, engine/web_settings.py):
the website-owned ones are the app's defaults with the kept document laid over them, the PC's and the
service's stay the profile's; fetched only when the sync's revision moves, the last good copy kept
through failures; taken up between rounds; and nothing of it self-hosted or replaying."""
import json
import sys

import httpx
import pytest
import yaml

from commentator import cloud, cloud_leagues, cloud_settings
from commentator.config import Config, load_config
from tests.test_cloud import FakeAPI, mock_http, paired_cfg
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
        if req.headers.get("X-Shotcast-Device") not in self.api.access:
            return httpx.Response(401, json={"error": "access_token_invalid", "action": "retry", "message": "no"})
        self.calls.append((path, req.headers.get("If-None-Match")))
        if path in self.answers:
            return self.answers.pop(path)
        return httpx.Response(200, json={"format": 1, "revision": self.revision, "settings": self.settings,
                                         "updated_at": None})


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
    b.save(DOC)
    assert _sync(prof).settings == 1
    cfg, d = _cfg(prof), Config()
    # web, set: the document's; a section field by field, a field's value (a map) whole
    assert cfg.commentary.language == "fr" and cfg.news.enabled
    assert cfg.tts.openai_voices == {"pbp": "onyx"}
    # web, not set: the app's default, not the profile's
    assert cfg.commentary.opener is d.commentary.opener and cfg.tts.speed == d.tts.speed
    # personas whole: the document's roles only
    assert list(cfg.personas) == ["pbp"] and cfg.personas["pbp"].name == "Ian"
    # the service's and the PC's: the profile's, whatever the document says
    assert cfg.tts.provider == "google" and cfg.llm.live.model == "my-own-model" and cfg.screen.monitor == 2
    assert cfg.log_dir == str(prof.logs)
    # the chat's settings from the document; it's on with the stream (off here) unless they turn it off
    assert cfg.chat.max_words == 20 and not cfg.chat.enabled and cfg.chat.table is None
    assert cloud_settings.started[0] == 1


def test_the_chat_goes_with_the_stream_unless_the_document_turns_it_off(booth):
    prof, b = booth
    _keep(prof.logs, 1, {"live": {"enabled": True}}, prof.bound)
    assert _cfg(prof).live.enabled and _cfg(prof).chat.enabled
    _keep(prof.logs, 2, {"live": {"enabled": True}, "chat": {"enabled": False}}, prof.bound)
    assert not _cfg(prof).chat.enabled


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


def _paired_engine(tmp_path, monkeypatch, settings=None):
    from tests.test_round import _engine

    e = _engine(tmp_path)
    e.cfg.source.type = "gspro"
    prof = cloud.Profile(home=tmp_path, bound=BOUND)
    monkeypatch.setattr(cloud, "startup", prof)
    monkeypatch.setattr(cloud_settings, "started", None)
    if settings is not None:
        _keep(tmp_path / "logs", 1, settings, BOUND)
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
    # (a sync kept it mid-round: nothing changes till the next round is picked)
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
    _keep(tmp_path / "logs", 2, {"live": {"enabled": True}, "chat": {"max_words": 9}}, BOUND)
    e._pick_round(["MikeD"], "Pebble Beach")
    assert not e.cfg.live.enabled and e.cfg.chat.max_words != 9 and e._web_settings["revision"] == 2


# ---- self-hosted, replaying ------------------------------------------------------------------------------

def test_self_hosted_or_replaying_nothing_runs_no_file_is_made_and_the_module_isnt_imported(tmp_path, api, monkeypatch):
    from tests.test_round import _engine

    monkeypatch.delitem(sys.modules, "commentator.cloud_settings")
    cfg = Config(log_dir=str(tmp_path / "self"))
    assert cloud.booth_config(cfg, None) is cfg
    e = _engine(tmp_path / "self")   # (cloud.startup None: self-hosted)
    e._start_web_settings()
    e._pick_round(["MikeD"], "Pebble Beach")
    assert e._web_settings is None and "commentator.cloud_settings" not in sys.modules

    paired_cfg(tmp_path / "paired", api)
    monkeypatch.delitem(sys.modules, "commentator.cloud_settings", raising=False)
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

