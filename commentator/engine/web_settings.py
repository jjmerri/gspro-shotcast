"""A paired booth's settings from the website, taken up between rounds (cloud_settings): a new
document kept by the league sync is laid over the running booth's config as the next round is picked,
never mid-round, and what the engine built from those settings at start is built again. A
self-hosted booth, or a replay, has none of this.

Part of Engine (commentator/engine/core.py), which is these parts together."""
import asyncio

from .common import log
from ..news import GolfNews
from ..prompts import output_schema
from ..scores import LiveScores
from ..trivia import CourseTrivia
from ..weather import Weather


class WebSettingsMixin:
    """The website's booth settings, taken up between rounds."""

    def _start_web_settings(self) -> None:
        """Paired (cloud.startup; not a replay): where the kept document is, and what booth_config laid
        over the config at start (else the config's own website-owned settings). Self-hosted, nothing."""
        from .. import cloud

        prof = cloud.startup
        if prof is None or self.cfg.source.type == "replay" or prof.bound is None or prof.damage:
            return
        from .. import cloud_settings

        rev, web = cloud_settings.started or (0, cloud_settings.values(self.cfg, cloud_settings.AT_START))
        self._web_settings = {"logs": prof.logs, "bound": prof.bound, "revision": rev,
                              "values": {k: v for k, v in web.items() if k.split(".", 1)[0] not in cloud_settings.AT_START}}

    def _take_up_settings(self) -> None:
        """Between rounds (as a round is picked: _pick_round): a newer document kept since the last
        one taken up is laid over the booth's config, only the settings it changes."""
        held = self._web_settings
        if held is None:
            return
        from .. import cloud_settings

        doc = cloud_settings.kept(held["logs"], held["bound"])
        if doc is None or doc["revision"] == held["revision"]:
            return
        try:
            new = cloud_settings.values(cloud_settings.parse(doc["settings"]), cloud_settings.AT_START)
        except Exception as e:   # noqa: BLE001 - what's taken up stands (and it's said once)
            held["revision"] = doc["revision"]
            log.warning("RoundLocker Cloud: booth settings revision %s can't be used (what's taken up stands): %s",
                        doc["revision"], e)
            return
        old = held["values"]
        changed = {k: v for k, v in new.items() if old.get(k) != v}
        log.info("RoundLocker Cloud: taking up booth settings revision %s%s", doc["revision"],
                 f": {', '.join(changed)}" if changed else " (nothing the booth uses changed)")
        try:
            if changed:
                cloud_settings.apply(self.cfg, changed)
                self._settings_changed({k.split(".", 1)[0] for k in changed}, changed, old)
        except Exception:   # (the round is picked all the same; the next pick tries this revision again)
            log.exception("RoundLocker Cloud: booth settings revision %s couldn't be taken up", doc["revision"])
            return
        held["revision"], held["values"] = doc["revision"], new

    def _settings_changed(self, sections: set[str], changed: dict, old: dict) -> None:
        """What the engine built from the changed settings at start, built again (Engine.__init__'s),
        and an opener written ahead under the old ones (its roster's) written again."""
        cfg = self.cfg
        p = self._pending_opening
        if p is not None and not p.aired:
            self._pending_opening = None
        self._opener_gen += 1   # (one still composing is dropped as it finishes)
        self._opener_prepared_for = frozenset()
        self.speakers = list(cfg.personas)
        self.packs.speakers = self.speakers
        self._persona_names = [p.name for p in cfg.personas.values()]
        self.schema = output_schema(self.speakers)
        self._use_league(self.league)   # (the prompts: the personas, the language)
        self._on_air_cache = None
        self.state.recent_lines_max = cfg.commentary.recent_lines
        if "commentary.course_altitude_ft" in changed:   # (the config's replaced; those read in play stay)
            for course in old.get("commentary.course_altitude_ft") or {}:
                self.carry.altitude.pop(course, None)
            self.carry.altitude.update(cfg.commentary.course_altitude_ft)
        self._putt_read_ok = (cfg.putt_read.enabled and self.screen is not None and cfg.screen.capture == "monitor")
        if "commentary.enabled" in changed:
            if getattr(self.live_llm, "provider", None) == "off":   # (a recording-only booth: no clients)
                log.info("RoundLocker Cloud: commentary %s on the web; this booth started recording only, so it "
                         "takes that up when it starts again", "on" if cfg.commentary.enabled else "off")
            else:
                self.set_commentary(cfg.commentary.enabled)
        on = self.commentary_on
        live_asides = on and not self.cfg.canned.model_free   # (every line canned: no aside reads them)
        if "news" in sections:
            if self._news_task is not None:
                self._news_task.cancel()
                self._news_task = None
            self.news = GolfNews(cfg.news.feeds, cfg.news.limit, max_age_days=cfg.news.max_age_days) \
                if cfg.news.enabled and live_asides else None
            if self.news is not None:
                self._news_task = asyncio.create_task(self._news_loop(), name="news")
        if "weather" in sections:
            if self._weather_task is not None:
                self._weather_task.cancel()
                self._weather_task = None
            w = cfg.weather
            self.weather = Weather(w.latitude, w.longitude, w.place, location=w.location, country=w.country) if (
                w.enabled and on and (w.location or (w.latitude is not None and w.longitude is not None))) else None
            if self.weather is not None:
                self._weather_task = asyncio.create_task(self._weather_loop(), name="weather")
        if "scores" in sections:
            self.scores = LiveScores(cfg.scores.tours, cfg.scores.teams) if cfg.scores.enabled and live_asides else None
        if "trivia" in sections:
            self.trivia = CourseTrivia(cfg.trivia.pages) if cfg.trivia.enabled and live_asides else None
        if cfg.asides_on and cfg.llm.news and self.news_llm is self.closer_llm:
            # Asides turned on since the start: their own model, as the start builds it (llm.news).
            try:
                from ..llm import build_llm

                self.news_llm = build_llm(cfg.llm.news)
            except Exception as e:   # noqa: BLE001 - (a key missing, say)
                log.warning("RoundLocker Cloud: the asides' model (llm.news) couldn't be built (%s); the closer's "
                            "writes them till the booth starts again", e)
