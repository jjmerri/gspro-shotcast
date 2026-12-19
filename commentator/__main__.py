import argparse
import asyncio
import contextlib
import time
import json
import logging
import os
import sys
from collections import Counter
from pathlib import Path

from . import appdir
from .config import REPORT_DROP_STACK, Config, load_config


def _setup_logging(verbose: bool, log_dir: str | None = None, name: str = "booth") -> None:
    handlers: list[logging.Handler] = []
    # No console under pythonw (the tray); the tray's booth logs to its file only, keeping its stderr
    # file for crashes.
    if sys.stderr is not None and not (log_dir and appdir.env("FILE_LOG_ONLY")):
        handlers.append(logging.StreamHandler())
    if log_dir:
        # A file copy, so a session can be reviewed afterwards (or watched remotely).
        Path(log_dir).mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(Path(log_dir) / f"{name}-{time.strftime('%Y-%m-%d')}.log", encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,  # a library (torch/kokoro) configures the root logger on import; without this
                     # basicConfig is a silent no-op and the file handler is never added
    )
    for noisy in ("httpx", "httpcore", "scapy.runtime"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # Kokoro's phonemizer warns on nearly every line about a word-count check that doesn't affect
    # audio, and resets its own level on each call, so a level change doesn't stick.
    logging.getLogger("phonemizer").disabled = True


def _overlay_wanted(cfg: Config) -> bool:
    return cfg.overlay.enabled and cfg.source.type != "replay"


async def _open_paired_engine(cfg: Config):
    from . import cloud, cloud_booth
    from .cloud_ai import CloudAI, Quiet
    from .store import SeasonCopyFailed

    if cfg.source.type == "replay":
        return _build_recording_engine(cfg, unavailable="Cloud allowances are for live holes, not replays")
    if cfg.commentary.enabled or _overlay_wanted(cfg):
        try:
            ai = CloudAI(cloud.startup)
            try:
                return _build_paired_engine(cfg, ai)
            except BaseException as exc:
                logging.getLogger("commentator").debug("Paired engine build failed (%s)", type(exc).__name__)
                await ai.close()
                raise
        except SeasonCopyFailed:
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, Quiet) else "RoundLocker booth unavailable (startup_failed)"
            cloud_booth.set_ai_issue(reason)
            logging.getLogger("commentator").warning("%s; recording only", reason)
            return _build_recording_engine(cfg, unavailable=reason)
    return _build_recording_engine(cfg)


def _build_engine(cfg: Config):
    if cfg.source.type == "replay":
        return _build_live_engine(cfg) if cfg.commentary.enabled else _build_recording_engine(cfg)
    # Commentary on, or off but switchable on from the overlay: build the real clients. If they can't
    # be built (missing API keys), record only. Commentary on in config.yaml keeps the overlay up with
    # a warning on it; off, the overlay is hidden since it couldn't go on air anyway.
    if cfg.commentary.enabled or _overlay_wanted(cfg):
        from .store import SeasonCopyFailed

        try:
            return _build_live_engine(cfg)
        except SeasonCopyFailed:
            raise
        except Exception as exc:
            if cfg.commentary.enabled:
                logging.getLogger("commentator").warning(
                    "Commentary is on but its clients can't be built (%s): recording only", exc)
                from .booth_check import unavailable_reason

                return _build_recording_engine(cfg, unavailable=unavailable_reason(cfg, exc))
            logging.getLogger("commentator").warning(
                "Commentary clients unavailable (%s): recording only, the ON AIR overlay is off", exc)
            cfg.overlay.enabled = False
    return _build_recording_engine(cfg)


def _build_recording_engine(cfg: Config, unavailable: str | None = None):
    """Recording only: no model or voice clients, so no API keys are needed. The engine never calls
    these (see Engine._complete); they only fill the slots."""
    from .engine import Engine
    from .league import League
    from .screen import Screen
    from .sources import build_source
    from .speech import SpeechQueue
    from .tts.console_tts import ConsoleTTS

    off = _off_llm(cfg.llm.live, "commentary is off")
    return Engine(
        cfg=cfg, league=League.load(cfg.league_file), source=build_source(cfg),
        live_llm=off, segment_llm=off, speech=SpeechQueue(cfg, ConsoleTTS()),
        screen=Screen(cfg.screen) if cfg.source.type != "replay" and cfg.screen.ocr else None,
        await_preshot=cfg.source.type == "replay",
        store=_store(cfg) if cfg.source.type != "replay" else None,
        health=_health(cfg), commentary_unavailable=unavailable,
    )


def _build_paired_engine(cfg: Config, ai):
    from .cloud_ai import ROLES
    from .engine.paired import PairedEngine, PairedSpeech
    from .league import League
    from .llm import build_llm
    from .screen import Screen
    from .sources import build_source
    from .tts import build_tts

    clients = {f"{role}_llm": build_llm(getattr(cfg.llm, role), ai=ai) for role in ROLES}
    return PairedEngine(
        ai=ai, cfg=cfg, league=League.load(cfg.league_file), source=build_source(cfg),
        **clients, round_llm=clients["segment_llm"], speech=PairedSpeech(cfg, build_tts(cfg.tts, ai=ai)),
        screen=Screen(cfg.screen) if cfg.screen.ocr or cfg.screen.send_images else None,
        store=_store(cfg), health=_health(cfg),
    )


def _off_llm(llm_cfg, why: str):
    """A model client that never calls out (it fails each call with `why`), for a slot nothing uses."""
    from .llm.base import LLMClient

    class _Off(LLMClient):
        provider = "off"

        async def complete_json(self, system, user, schema, images=None):
            raise RuntimeError(why)

    return _Off(llm_cfg.model_copy(update={"vision": False}))


def _build_live_engine(cfg: Config):
    from .engine import Engine
    from .league import League
    from .llm import build_llm as _build
    from .screen import Screen
    from .sources import build_source
    from .speech import SpeechQueue

    def build_llm(llm_cfg):
        if not cfg.canned.model_free:
            return _build(llm_cfg)
        # Every line canned: no model is called, so one that can't be built (no key) mustn't take
        # the booth off air. A pack that's missing leaves its lines quiet (the call fails).
        try:
            return _build(llm_cfg)
        except Exception as exc:
            logging.getLogger("commentator").info("Every line is canned; the %s model is off (%s)",
                                                  llm_cfg.model, exc)
            return _off_llm(llm_cfg, "every line is canned")

    live = build_llm(cfg.llm.live)
    needs_screen = cfg.source.type != "replay" and (cfg.screen.ocr or cfg.screen.send_images)
    return Engine(
        cfg=cfg,
        league=League.load(cfg.league_file),
        source=build_source(cfg),
        live_llm=live,
        segment_llm=build_llm(cfg.llm.segment) if cfg.llm.segment else live,
        flight_llm=build_llm(cfg.llm.flight) if cfg.llm.flight else live,
        preshot_llm=build_llm(cfg.llm.preshot) if cfg.llm.preshot else live,
        round_llm=build_llm(cfg.round_llm),
        opener_llm=build_llm(cfg.opener_llm),
        closer_llm=build_llm(cfg.closer_llm),
        # Only built when it's its own model and some aside needs it: else it's the closer's client,
        # and an unused model's missing key can't take the booth offline.
        news_llm=build_llm(cfg.llm.news) if cfg.llm.news and cfg.asides_on else None,
        chat_llm=_chat_llm(cfg),
        speech=SpeechQueue(cfg, _tts(cfg)),
        screen=Screen(cfg.screen) if needs_screen else None,
        await_preshot=cfg.source.type == "replay",
        # Replays are made-up shots; only live play goes into the season.
        store=_store(cfg) if cfg.source.type != "replay" else None,
        health=_health(cfg),
    )


def _tts(cfg: Config):
    """The booth's voice. With every line canned in the pack's voices, one that can't be built (no key)
    leaves just the few stock lines unvoiced, not the booth off air."""
    from .tts import build_tts

    if not (cfg.canned.model_free and cfg.canned.voice == "pack"):
        return build_tts(cfg.tts)
    try:
        return build_tts(cfg.tts)
    except Exception as exc:
        from .tts.console_tts import NoVoiceTTS

        logging.getLogger("commentator").info("Every line is canned; the %s voice is off (%s)", cfg.tts.provider, exc)
        return NoVoiceTTS(str(exc))


def _chat_llm(cfg: Config):
    """The chat's model, when the chat's on. A paired booth's chat (the cloud's, on with its stream,
    not something its owner turned on) is built only if it can be: a missing key turns the chat off
    rather than taking the booth's commentary offline. Unpaired, as before."""
    if not cfg.chat.enabled or cfg.canned.model_free:   # (every line canned: the booth takes no chat)
        return None
    from . import cloud
    from .llm import build_llm

    if cloud.startup is None or cloud.startup.problem or cfg.chat.table:
        return build_llm(cfg.llm.chat)
    try:
        return build_llm(cfg.llm.chat)
    except Exception as e:
        logging.getLogger("commentator").warning("The live chat is off: its model (llm.chat) can't be set up: %s", e)
        cfg.chat.enabled = False
        return None


def _store(cfg: Config):
    """The booth's season file, copied first if it's in an older format (backup.before_upgrade)."""
    from . import backup
    from .store import Store

    def copying() -> None:
        _booth_says("Copying the season file before upgrading it: the booth starts when it's done "
                    "(a few seconds on a big file).")
    return Store(cfg.db_path, backups=backup.folder(cfg), on_copy=copying, check_later=True)


def _booth_says(text: str, file: str | None = None) -> None:
    """Say what the booth is doing (or why it stopped): on the console and in the log, and to the tray
    in the file beside its ready file (config.BOOTH_NOTE, or `file`)."""
    from .config import BOOTH_NOTE

    logging.getLogger("commentator").warning(text)
    print(text, flush=True)
    if ready := appdir.env("READY_FILE"):
        try:
            Path(ready).with_name(file or BOOTH_NOTE).write_text(text, encoding="utf-8")
        except OSError:
            pass


def _health(cfg: Config):
    """Health checks persist next to the logs on a live source; a replay keeps them in memory."""
    from .health import Health
    from .notify import Notifier

    if cfg.source.type == "replay":
        return Health(None)
    health = Health(Path(cfg.log_dir) / "health.json")
    Notifier(cfg.notify).attach(health)
    return health


def cmd_notify_test(cfg: Config, args) -> None:
    """Send a test push to the phone (notify.provider and NTFY_TOPIC must be set)."""
    from .notify import Notifier

    n = Notifier(cfg.notify)
    if not n.enabled:
        sys.exit("Pushes are off: set NTFY_TOPIC in .env (and leave notify.provider at ntfy).")
    n.test()
    print(f"Sent a test push to {cfg.notify.server}/{n.topic[:4]}…")


def build_id() -> str:
    """The newest source timestamp in the app's packages (commentator and the shared scoring rules it
    imports): which deployed build is actually running."""
    import roundlocker_scoring

    pkgs = {Path(__file__).resolve().parent}
    if f := getattr(roundlocker_scoring, "__file__", None):   # (a frozen build may not say)
        pkgs.add(Path(f).resolve().parent)
    mtimes = [p.stat().st_mtime for pkg in pkgs for p in pkg.rglob("*.py")]
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(max(mtimes))) if mtimes else "unknown"


async def cmd_run(cfg: Config, args) -> None:
    if args.replay:
        cfg.source.type = "replay"
        cfg.source.replay_file = args.replay
    if args.console:
        cfg.tts.provider = "console"
    if args.no_commentary:
        cfg.commentary.enabled = False
    from .perf import tune

    tune(cfg.process_priority, cfg.max_cpu_cores)
    if cfg.perf_log:
        from . import perf_log

        perf_log.start(cfg.log_dir)
    try:
        await _run_booth(cfg)
    finally:
        if cfg.perf_log:
            perf_log.stop()   # writes what's queued: the last round's end


async def _run_booth(cfg: Config) -> None:
    bid = build_id()
    logging.getLogger("commentator").info("Booth build: %s", bid)
    from .config import BOOTH_STOP_CODE, BOOTH_STOPPED
    from .store import SeasonCopyFailed
    from .cloud_booth import tidy

    tidy(cfg)   # (paired: the profile's old logs go; self-hosted or replaying, nothing)
    try:
        engine = await _open_paired_engine(cfg) if cfg.llm.live.provider == "shotcast" else _build_engine(cfg)
    except SeasonCopyFailed as e:
        _booth_says(f"The booth didn't start: {e}", BOOTH_STOPPED)
        sys.exit(BOOTH_STOP_CODE)
    if engine.commentary_on:
        print(f"On air (build {bid}). Brain: {cfg.llm.live.provider}:{cfg.llm.live.model}  Voice: {cfg.tts.provider}  "
              f"Source: {cfg.source.type}. Ctrl+C to stop.", flush=True)
    else:
        print(f"Recording (build {bid}), commentary off: shots and rounds go to {cfg.db_path}. "
              f"Source: {cfg.source.type}. Ctrl+C to stop.", flush=True)
    if _overlay_wanted(cfg):
        from .overlay import OnAirOverlay

        loop = asyncio.get_running_loop()
        health = engine.health if cfg.health.enabled else None
        OnAirOverlay(cfg.overlay, is_on=lambda: engine.commentary_on,
                     toggle=lambda: loop.call_soon_threadsafe(
                         lambda: engine.set_commentary(not engine.commentary_on)),
                     health_status=health.status if health else None,
                     dismiss=health.dismiss if health else None,
                     where=engine.screen.monitor_rect if engine.screen and cfg.screen.follow_window else None,
                     showing=engine.screen.gspro_showing if engine.screen else None).start()
    from .cloud_booth import start as start_uploads

    # Paired with RoundLocker Cloud: settled rounds go up, and a venue's bay shows claim cards (unpaired: None).
    # (and the leagues brought up to date after rounds go up: cloud_leagues)
    uploads = start_uploads(cfg, where=engine.screen.monitor_rect if engine.screen else None,
                            on_sent=engine._leagues_after_upload)
    try:
        await engine.run()
    finally:
        if uploads is not None:
            uploads.cancel()


async def cmd_sniff(cfg: Config, args) -> None:
    from .sources.gspro_sniffer import GSProSniffer

    sniffer = GSProSniffer(port=args.port or cfg.source.port, iface=cfg.source.iface)
    print("Listening for GSPro Open Connect traffic. Hit a shot.")
    async for direction, msg in sniffer.raw_messages():
        if not args.heartbeats and (msg.get("ShotDataOptions") or {}).get("IsHeartBeat"):
            continue
        print(f"--- {direction}\n{json.dumps(msg, indent=1)}", flush=True)


def _load_image(path: str | None):
    if not path:
        return None
    from PIL import Image

    return Image.open(path).convert("RGB")


def cmd_calibrate(cfg: Config, args) -> None:
    import time

    from .screen import Screen

    if args.delay and not args.image:
        for n in range(int(args.delay), 0, -1):
            print(f"Grabbing in {n}s... (bring the screen you want to the front)", end="\r", flush=True)
            time.sleep(1)
        print(" " * 60, end="\r")
    stem = args.out or "calibrate"
    screen = Screen(cfg.screen)
    screen.ui = _log_ui(cfg)
    base = _load_image(args.image)
    out_dir = Path(cfg.log_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    grid = out_dir / f"{stem}.png"
    screen.calibration_image(base).save(grid)
    # A clean copy too, so the regions can be read off the grid without the drawn boxes in the way.
    raw = out_dir / f"{stem}_raw.png"
    (base if base is not None else screen.grab()).save(raw)
    print(f"Saved {grid} (100px grid + current regions) and {raw} (clean). The grid labels give "
          f"pixel coords; divide by the image size for fractional regions.")


def _log_ui(cfg: Config) -> str:
    """The setup menus (Screen.ui) of the GSPro whose log is being written now, from the head of it."""
    from .engine import gspro_ui
    from .sources.gspro_log import live_log

    path = live_log(cfg.source.gspro_log)
    version = None
    try:
        with open(Path(path).expanduser(), "rb") as f:
            head = f.read(200_000).decode("utf-8", "replace")
        version = next((ln.split(":", 1)[1].strip() for ln in head.splitlines() if ln.startswith("GSPro Version:")), None)
    except OSError:
        pass
    return gspro_ui(version, path)


def cmd_fixture(cfg: Config, args) -> None:
    """Save a regression fixture from real frames and GSPro's log, or check them against the fixtures.
    Each screen kind's frame the booth saved (log_dir/fixture-frame[-kind].png) is used, or --image
    with --kind for one frame."""
    from . import fixtures
    from .league import League
    from .screen import Screen

    frames: dict[str, str] = {}
    if not args.no_screen:
        if args.image:
            frames[args.kind or "shot"] = args.image
        else:
            for kind in fixtures.KIND_REGIONS if args.kind is None else [args.kind]:
                stem = "fixture-frame" if kind == "shot" else f"fixture-frame-{kind}"
                if (path := Path(cfg.log_dir) / f"{stem}.png").exists():
                    frames[kind] = str(path)
        if not frames:
            print("No saved frame: the booth saves one on each round's first full shot and on the scorecard "
                  "and setup tabs (or pass --image).")
    text = log_path = None
    if not args.no_log:
        try:
            from .sources.gspro_log import live_log

            log_path = args.log or live_log(cfg.source.gspro_log)
            text = Path(log_path).read_bytes().decode("utf-8", "replace")
        except OSError as e:
            print(f"Can't read GSPro's log: {e}")
    version = next((ln.split(":", 1)[1].strip() for ln in (text or "").splitlines()[:400]
                    if ln.startswith("GSPro Version:")), None)
    from .engine import gspro_ui

    screen = Screen(cfg.screen)
    screen.ui = gspro_ui(version, log_path) if text is not None else _log_ui(cfg)
    if args.action == "save":
        if not args.name:
            sys.exit("fixture save needs a NAME (e.g. 3.1.6.20-3450x2160)")
        names = list(League.load(cfg.league_file).players)
        for kind, image in frames.items():
            meta = {"gspro_version": version}
            side = Path(image).with_suffix(".json")
            if side.exists():
                meta = {**meta, **{k: v for k, v in json.loads(side.read_text()).items() if k in ("gspro_version", "course")}}
            name = args.name if kind == "shot" else f"{args.name}-{kind}"
            if meta.get("gspro_version"):
                screen.ui = gspro_ui(meta["gspro_version"])
            out = fixtures.save_screen(_load_image(image), screen, name, meta, kind=kind)
            print(f"Screen fixture ({kind}): {out}")
            print(json.dumps(json.loads((out / "fixture.json").read_text())["expected"], indent=1))
        if text is not None:
            out = fixtures.save_log(text, args.name, names)
            kinds = Counter(e["kind"] for e in json.loads((out / "expected.json").read_text()))
            print(f"Log fixture: {out} ({sum(kinds.values())} events: {dict(kinds)})")
        print("Look over the files before committing them (log names and user paths are replaced).")
        return
    problems = []
    for kind, image in frames.items():
        problems += fixtures.check_screen(_load_image(image), screen, kind=kind)
    if text is not None:
        problems += fixtures.check_log(text)
    print("\n".join(problems) if problems else "Matches the fixtures.")
    if problems:
        sys.exit(1)


def cmd_screen_check(cfg: Config, args) -> None:
    import time

    from . import fixtures, screencheck
    from .screen import Screen

    if args.delay and not args.image:
        for n in range(int(args.delay), 0, -1):
            print(f"Checking in {n}s... (bring the GSPro screen you want to the front)", end="\r", flush=True)
            time.sleep(1)
        print(" " * 70, end="\r")
    screen = Screen(cfg.screen)
    screen.ui = _log_ui(cfg)
    img = _load_image(args.image)
    if img is None:
        img = screen.grab()
    print("Reading the screen (one full OCR pass, a few seconds)...")
    rep = screencheck.run(screen, img)
    print(screencheck.format_report(rep))
    out_dir = Path(cfg.log_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if rep.kind:
        pic = out_dir / "screen-check.png"
        marked = screencheck.annotate(img, screen, rep)
        marked.thumbnail((1920, 1920))
        marked.save(pic)
        print(f"Saved {pic}: green boxes read, red ones are off their panel, yellow is where --fix moves them.")
    if args.bundle and rep.kind:
        name = f"{rep.kind}-{img.width}x{img.height}-{time.strftime('%Y%m%d-%H%M%S')}"
        out = fixtures.save_screen(img, screen, name, {}, root=out_dir / "screen-check", kind=rep.kind)
        (out / "report.txt").write_text(screencheck.format_report(rep) + "\n", encoding="utf-8")
        print(f"Saved {out} (the boxes' crops and what they read). They show player names; look them over "
              "before attaching them to an issue.")
    if args.fix:
        if not rep.moves:
            print("Nothing to fix from this screen.")
            return
        path = Path(args.config)
        key = screencheck.config_key(rep.ui)
        try:
            backup = screencheck.write_regions(path, rep.moves, key)
        except RuntimeError as exc:
            sys.exit(str(exc))
        print(f"Wrote {len(rep.moves)} region(s) to {path} under screen.{key}"
              + (f" (old file kept as {backup})" if backup else "")
              + ". Restart the booth to use them, and run screen-check on the other GSPro screens too.")


def cmd_ocr_test(cfg: Config, args) -> None:
    from dataclasses import asdict

    from .hud import describe
    from .screen import Screen

    if not cfg.screen.regions:
        sys.exit("No screen.regions configured.")
    hud = Screen(cfg.screen).read_hud(list(cfg.screen.regions), _load_image(args.image))
    for key, value in asdict(hud).items():
        print(f"{key:14} {value!r}")
    print("\nAs facts:", " ".join(describe(hud)) or "(none)")


async def cmd_say(cfg: Config, args) -> None:
    from .models import Line
    from .speech import SpeechQueue
    from .tts import build_tts

    if args.voice:  # audition a voice without editing config
        args.speaker = args.speaker or "pbp"
        cfg.tts.openai_voices[args.speaker] = args.voice
        cfg.tts.google_voices[args.speaker] = args.voice
        cfg.tts.voices[args.speaker] = args.voice
        print(f"Using voice {args.voice!r} for {args.speaker}")
    speech = SpeechQueue(cfg, build_tts(cfg.tts))
    task = asyncio.create_task(speech.run())
    # No --speaker: each commentator says it in turn, so every configured voice is heard.
    speakers = [args.speaker] if args.speaker else list(cfg.personas)
    speech.say([Line(speaker=k, text=args.text) for k in speakers])
    while not speech.is_idle():
        await asyncio.sleep(0.1)
    task.cancel()


async def cmd_banter(cfg: Config, args) -> None:
    """Fetch a live golf headline and play the booth's between-shots banter about it."""
    import random

    from .league import League
    from .llm import build_llm
    from .news import GolfNews
    from .prompts import aside_room, news_prompt, news_schema, parse_lines, system_prompt
    from .speech import SpeechQueue
    from .tts import build_tts

    if cfg.canned.model_free:
        sys.exit("Every line is canned (canned.preset: cheapest): the booth writes no headline banter.")
    news = GolfNews(cfg.news.feeds, cfg.news.limit, max_age_days=cfg.news.max_age_days)
    await news.refresh()
    if not news.headlines:
        sys.exit("No headlines fetched (check the feeds and network).")
    topic = news.pick(random.Random()) if not args.headline else news.headlines[args.headline % len(news.headlines)]
    topic = topic or news.headlines[0]
    print(f"Headline: {topic.title}\n  {topic.summary}\n")

    league = League.load(cfg.league_file)
    llm = build_llm(cfg.closer_llm)
    user, _ = news_prompt(topic=topic.as_fact())
    user += aside_room(cfg.commentary.aside_max_words)
    res = await llm.complete_json(system_prompt(cfg, league), user, news_schema(list(cfg.personas)))
    lines = parse_lines(res.text, list(cfg.personas), cfg.commentary.aside_max_words)
    data = json.loads(res.text)
    print(f"Held for: {data.get('trigger')}" + (f"\n  tie-in: {data['tie_in']}" if data.get("tie_in") else ""))
    for ln in lines:
        print(f"  {cfg.personas[ln.speaker].name}: {ln.text}")

    speech = SpeechQueue(cfg, build_tts(cfg.tts))
    task = asyncio.create_task(speech.run())
    speech.say(lines)
    while not speech.is_idle():
        await asyncio.sleep(0.1)
    task.cancel()


def cmd_import_league(cfg: Config, args) -> None:
    from .league_import import run_import

    league, hist = run_import(args.current, args.history, args.league_out, args.history_out)
    print(f"{args.league_out}: {len(league['teams'])} teams, {len(league['schedule'])} weeks "
          "(handicaps, notes and GSPro names already in the file were kept)")
    for season in hist["seasons"]:
        played = [t for t in season["teams"] if t["weeks"]]
        top = min(played, key=lambda t: t["rank"])["label"] if played else "no weeks played yet"
        print(f"  {season['year']}: {season['team_count']} teams, {max((len(t['weeks']) for t in season['teams']), default=0)} "
              f"weeks recorded, {'champions' if season['complete'] else 'leading'}: {top}")
    missing = [p["name"] for t in league["teams"] for p in t["players"] if p.get("handicap") is None]
    if missing:
        print(f"No handicap yet for {len(missing)} players; add them in {args.league_out} for net scoring.")
    if cfg.league_file != args.league_out:
        print(f"Point config.yaml at it: league_file: {args.league_out}")


def cmd_squabbit(cfg: Config, args) -> None:
    from .squabbit import SquabbitClient, SquabbitError

    def redact(v):
        if isinstance(v, dict):
            return {k: ("<redacted>" if "mail" in k.lower() else redact(x)) for k, x in v.items()}
        if isinstance(v, list):
            return [redact(x) for x in v]
        return v

    def show(label: str, fields: dict) -> None:
        print(f"\n{label}")
        for k, v in sorted(fields.items()):
            if k == "_id":
                continue
            v = "<redacted>" if "mail" in k.lower() else redact(v)
            s = json.dumps(v, default=str)
            print(f"  {k}: {s if args.full else (s[:120] + '...' if len(s) > 120 else s)}")

    if args.user:
        try:
            with SquabbitClient() as sq:
                doc = sq.document(f"users/{args.user}")
        except SquabbitError as e:
            sys.exit(str(e))
        show(f"users/{args.user}", doc or {})
        return

    if args.handicaps:
        from .league import League

        lg = League.load(cfg.league_file)
        ids = [p["squabbit_id"] for t in lg.data.get("teams", []) for p in t.get("players", []) if p.get("squabbit_id")]
        try:
            with SquabbitClient() as sq:
                updated = lg.apply_handicaps(sq.handicaps(ids))
        except SquabbitError as e:
            sys.exit(str(e))
        print(f"Applied {len(updated)} live handicaps from Squabbit:")
        for name in lg.players:
            h = lg.handicap(name)
            print(f"  {name:18} {h if h is not None else '(not set in Squabbit)'}")
        return

    from .league import League

    invite = args.invite or League.load(cfg.league_file).squabbit_invite
    if not invite:
        sys.exit("No invite code: pass --invite or set squabbit_invite in the league file.")

    if args.cards or args.validate:
        from .handicap import validate_season
        from .league import cards_path

        try:
            with SquabbitClient() as sq:
                league = sq.league_by_invite(invite)
                if not league:
                    sys.exit(f"No league found for invite code {invite}.")
                if args.cards:
                    cards = sq.week_cards(league["_id"])
                    out = cards_path(cfg.league_file)
                    out.write_text(json.dumps({"invite": invite, "league": league.get("name"), "weeks": cards},
                                              indent=2), encoding="utf-8")
                    print(f"Wrote {len(cards)} week cards for {league.get('name')} to {out}:")
                    for c in cards:
                        hc = c["handicap"]
                        print(f"  week {c['week']}: {c['course']} ({c['tee']['name']} {c['tee']['rating']}/"
                              f"{c['tee']['slope']}), {c['format']}, {c['holes']} holes from {c['start_hole']}; "
                              f"{'course handicap' if hc['use_course_handicap'] else 'index'} x "
                              f"{hc['allowances'] or 'the default allowance'}"
                              f"{', max index ' + str(hc['max_index']) if hc['max_index'] else ''}")
                    return
                items = [{"t": t, "rounds": sq.tournament_rounds(t["_id"]), "lb": sq.leaderboard(t["_id"])}
                         for t in sq.tournaments(league["_id"])]
                results = validate_season(items, sq.league_rounds(league["_id"]))
        except SquabbitError as e:
            sys.exit(str(e))
        if not results:
            print(f"{league.get('name')}: no scored team results on the leaderboards yet.")
            return
        total = sum(len(v) for v in results.values())
        good = sum(ours == theirs for v in results.values() for _, _, ours, theirs in v)
        print(f"{league.get('name')}: {good} of {total} team nets match Squabbit's leaderboards")
        for fmt, rows in sorted(results.items()):
            print(f"  {fmt:10} {sum(o == t for _, _, o, t in rows)}/{len(rows)}")
            for week, team, ours, theirs in rows:
                if ours != theirs:
                    print(f"    {week}, {team}: ours {ours:+d}, Squabbit {theirs:+d}")
        return

    try:
        with SquabbitClient() as sq:
            league = sq.league_by_invite(invite)
            if not league:
                sys.exit(f"No league found for invite code {invite}.")
            print(f"League {league['_id']}: {league.get('name', '?')}")
            tours = sq.tournaments(league["_id"])
            cards = sq.scorecards(args.tournament) if args.tournament else []
            if args.out:
                detail = next((t for t in tours if t["_id"] == args.tournament), None)
                dump = {"league": redact(league),
                        "tournaments": [redact(t) for t in tours],
                        "tournament_detail": redact(detail) if detail else None,
                        "scorecards": [redact(c) for c in cards]}
                Path(args.out).write_text(json.dumps(dump, indent=2, default=str), encoding="utf-8")
                print(f"Wrote {args.out} ({len(tours)} tournaments, {len(cards)} scorecards; emails redacted)")
                return
            show("league fields", league)
            print(f"\n{len(tours)} tournaments:")
            for t in tours:
                print(f"  {t['_id']}: {t.get('name', '?')}")
            if args.tournament:
                show("tournament fields", next((t for t in tours if t["_id"] == args.tournament), {}))
                print(f"\n{len(cards)} scorecards in {args.tournament}:")
                if cards:
                    show("sample scorecard fields", cards[0])
    except SquabbitError as e:
        sys.exit(str(e))


async def cmd_check(cfg: Config, args) -> None:
    from .league import League
    from .llm import build_llm
    from .prompts import output_schema

    league = League.load(cfg.league_file)
    if cfg.league_file:
        print(f"League: {league.name}, {len(league.players)} players ({cfg.league_file})")
    else:
        print("League: none set (fine: every round is practice, players go by their GSPro names)")
    from .booth_check import model_groups

    # Every model the booth can call, each tried once (roles sharing a model share the call).
    failed = False
    for llm_cfg, names in model_groups(cfg):
        provider, model = llm_cfg.provider, llm_cfg.model
        label = f"{'/'.join(names)}: {provider}:{model}"
        try:
            llm = build_llm(llm_cfg)
            if provider == "ollama":
                models = await llm.list_models()
                if model not in models and f"{model}:latest" not in models:
                    print(f"{label} not pulled. Run: ollama pull {model}")
                    failed = True
                    continue
            result = await llm.complete_json(
                "Reply with JSON only.", 'Say "ready" as the play-by-play speaker.', output_schema(list(cfg.personas))
            )
            print(f"{label} OK in {result.latency_seconds:.1f}s -> {result.text[:120]}")
        except ModuleNotFoundError as e:
            failed = True
            print(f"{label} FAILED: package {e.name!r} is missing. Run: pip install -e \".[capture,cloud]\"")
        except Exception as e:
            failed = True
            print(f"{label} FAILED: {type(e).__name__}: {str(e)[:300]}")
    if failed:
        sys.exit("Some models failed; check the API keys in .env and the model names in config.yaml.")


async def cmd_test_booth(cfg: Config, args) -> None:
    """The tray's Test the booth, in the terminal: keys, each model, then each voice out loud. Paired
    with RoundLocker Cloud, its models and voices are the cloud's: just the speakers, with a chime."""
    from . import booth_check, cloud

    paired = cloud.startup is not None
    if booth_check.round_now(cfg.log_dir):
        sys.exit("A round is in progress: test the booth between rounds, so the test lines don't talk over it.")
    gaps = [] if paired else booth_check.missing(cfg)
    for n in gaps:
        print(f"Missing {n.key} ({n.name}), for {', '.join(n.uses)}"
              f"{'' if n.required else ' (optional)'}: {booth_check.KEY_URLS.get(n.key, '')}")

    def report(r: booth_check.Result) -> None:
        mark = {True: "OK  ", False: "FAIL", None: "NOTE"}[r.ok]
        print(f"{mark} {r.title}: {r.detail}" + (f"\n       {r.url}" if r.url else ""), flush=True)
    results = await booth_check.test(cfg, report, paired=paired)
    if any(r.ok is False for r in results):
        sys.exit("The booth isn't ready: fix the FAIL lines above, then test again.")
    if any(r.extra.get("interrupted") for r in results):
        sys.exit("The test stopped for a round: test the booth again between rounds.")
    if any(r.extra.get("spoke") for r in results):
        print("The booth is ready. If you didn't hear both commentators: " + booth_check.NOT_HEARD)
    else:
        print("The speakers played a chime. If you didn't hear it: " + booth_check.NOT_HEARD)


async def cmd_eval(cfg: Config, args) -> None:
    """Replays a shot file several times with every shot commented and reports grounding failures."""
    import random
    import tempfile
    from collections import Counter

    from .engine import Engine
    from .league import League
    from .llm import build_llm
    from .sources.replay import ReplaySource
    from .speech import SpeechQueue
    from .tts.console_tts import ConsoleTTS

    if args.model:
        cfg.llm.live.model = args.model
        cfg.llm.segment = cfg.llm.flight = cfg.llm.preshot = None
    if args.vision:
        cfg.llm.live.vision = True
    cfg.tts.provider, cfg.tts.console_simulate_duration = "console", False   # (printed: a pack's clips too)
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.preshot_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    cfg.commentary.max_speech_backlog = 1000
    cfg.log_dir = tempfile.mkdtemp(prefix="commentator-eval-")
    cfg.source.type = "replay"
    if cfg.canned.model_free:   # (every line canned: no model, so no key needed)
        build_llm = lambda llm_cfg: _off_llm(llm_cfg, "every line is canned")  # noqa: E731
    live = build_llm(cfg.llm.live)
    totals: Counter[str] = Counter()
    rejections = []
    flight_times: list[float] = []
    for i in range(args.runs):
        print(f"\n=== run {i + 1}/{args.runs}", flush=True)
        engine = Engine(
            cfg=cfg, league=League.load(cfg.league_file), source=ReplaySource(args.replay, speed=1e6),
            live_llm=live, segment_llm=build_llm(cfg.segment_llm) if cfg.llm.segment else live,
            flight_llm=build_llm(cfg.flight_llm) if cfg.llm.flight else live,
            preshot_llm=build_llm(cfg.preshot_llm) if cfg.llm.preshot else live,
            speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(i), await_preshot=True,
        )
        await engine.run()
        totals.update(engine.stats)
        rejections += engine.rejections
        flight_times += engine.flight_latencies
    checked = totals["lines_ok"] + totals["lines_rejected"]
    usage = Path(cfg.log_dir) / "usage.jsonl"
    rows = [json.loads(l) for l in usage.read_text().splitlines() if l.strip()] if usage.exists() else []
    latencies = sorted(row["latency_s"] for row in rows if "latency_s" in row)
    print(f"\n=== {cfg.llm.live.provider}:{cfg.llm.live.model}, {args.runs} runs, "
          + (f"median call {latencies[len(latencies) // 2]:.1f}s" if latencies else "no model calls"))
    print(f"lines checked: {checked}, rejected: {totals['lines_rejected']} "
          f"({totals['lines_rejected'] / max(checked, 1):.0%}), retries: {totals['retries']}, "
          f"still bad after retry (silenced): {totals['dropped_after_retry']}")
    if flight_times or totals["flight_late"]:
        print(f"in-flight calls: {len(flight_times)} on time (slowest {max(flight_times, default=0):.1f}s), "
              f"{totals['flight_late']} missed their deadline (the ball's hang time, else "
              f"{cfg.commentary.flight_deadline_seconds:.1f}s)")
    for text, problems in rejections:
        print(f"  REJECTED {text!r}: {'; '.join(problems)}")


def cmd_review(cfg: Config, args) -> None:
    """A session's log as a readable timeline, then one summary row per shot."""
    import re

    path = Path(cfg.log_dir) / f"booth-{args.date or time.strftime('%Y-%m-%d')}.log"
    if not path.exists():
        sys.exit(f"No log at {path}")
    shots: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "HTTP Request" in line:
            continue
        if not args.summary:
            print(line)
        if m := re.search(r"\[shot (\d+)\] (.*)", line):
            info = shots.setdefault(m.group(1), {})
            body = m.group(2)
            if body.startswith("detected"):
                info["time"] = line[:8]
                lag = re.search(r"([\d.]+)s after GSPconnect", body)
                info["feed lag"] = f"{lag.group(1)}s" if lag else "-"
                info["club"] = re.search(r"club (\S+),", body).group(1)
            elif body.startswith("projection"):
                info["projected"] = body.split("-> ")[1].split(";")[0]
            elif body.startswith("mid-flight call"):
                info["call"] = re.search(r"after detection", body) and re.search(r"([\d.]+)s after detection", body).group(1) + "s"
                info["audio"] = "ready" if "audio ready" in body else "voiced late"
            elif body.startswith("final reading"):
                info["final"] = re.search(r"lie (\S+)", body).group(1)
                info["landed"] = "yes" if "landed=True" in body else "NO"
            elif body.startswith("by "):
                info["player"] = body.split()[1].rstrip(":")
    if shots:
        cols = ["time", "player", "club", "feed lag", "projected", "call", "audio", "final", "landed"]
        print("\n" + "  ".join(f"{c:>11}" for c in ["shot"] + cols))
        for n, info in shots.items():
            print("  ".join(f"{v:>11}" for v in [n] + [str(info.get(c, "-")) for c in cols]))


def cmd_stats(cfg: Config, args) -> None:
    from .store import Store

    if not Path(cfg.db_path).exists():
        sys.exit(f"No season database at {cfg.db_path} yet.")
    rows = Store(cfg.db_path).leaderboard()
    print(f"{'player':12} {'nights':>6} {'shots':>6} {'longest drive':>14} {'avg drive':>10} {'fairways':>9}")
    for r in rows:
        fw = f"{r['fairway_pct']:.0f}%" if r["fairway_pct"] is not None else "-"
        print(f"{r['player']:12} {r['nights']:>6} {r['shots']:>6} {r['longest_drive'] or '-':>14} "
              f"{r['avg_drive'] or '-':>10} {fw:>9}")


def cmd_stats_web(cfg: Config, args) -> None:
    from . import local_video
    from .stats_web import serve

    path = Path(args.db or cfg.db_path)
    if not path.exists():
        sys.exit(f"No season database at {path}: copy the booth's logs/season.db there (or pass --db).")
    # A fixed folder, so a window closed without cleanup doesn't leave a copy behind each time.
    serve(path, port=args.port, open_browser=not args.no_browser,
          names={key: persona.name for key, persona in cfg.personas.items()},
          site=Path(cfg.log_dir) / "stats-web-site", brand={**cfg.publish.brand, "league_file": cfg.league_file},
          videos=lambda: (local_video.folder(cfg.live), cfg.live.local_keep_days))


def cmd_backfill_log(cfg: Config, args) -> None:
    from .log_backfill import backfill

    path = Path(args.db or cfg.db_path)
    if not path.exists():
        sys.exit(f"No season database at {path}.")
    got = backfill(str(path), args.log, dry_run=args.dry_run, fix_starts=args.fix_starts)
    print(f"{'Would fill' if args.dry_run else 'Filled'}: {got['starts']} shot positions, {got['aims']} aims and "
          f"{got['hazards']} penalty-area entries, {got['picks']} scramble picks ({got['matched']} of {got['fires']} logged shots matched); "
          f"{got['layouts']} hole layouts."
          + (f" Corrected {got['fixed']} positions." if args.fix_starts else ""))


def cmd_snap_minimap(cfg: Config, args) -> None:
    from .minimap import snapshot
    from .screen import Screen
    from .store import Store

    path = Path(args.db or cfg.db_path)
    if not path.exists():
        sys.exit(f"No season database at {path}.")
    screen = Screen(cfg.screen)
    base = _load_image(args.image)
    screen.detect_mirror(base)
    region = screen.region("minimap")
    image, ball, pin = snapshot(screen.crop(base, region) if base is not None else screen.grab(region))
    store = Store(str(path), new_session=False)
    sid = args.session
    if sid is None:
        row = store.db.execute("SELECT MAX(id) FROM sessions").fetchone()
        sid = row[0] if row else None
    store.record_hole_image(args.course, args.hole, image, ball, pin, session_id=sid, replace=True)
    print(f"Kept the minimap of {args.course} hole {args.hole} for session {sid} ({len(image) // 1024} KB); "
          + ("ball and pin found." if pin else "the ball and pin weren't found, so the replay won't use it."))


def cmd_publish(cfg: Config, args) -> None:
    from . import stats_site

    path = Path(args.db or cfg.db_path)
    if not path.exists():
        sys.exit(f"No season database at {path}.")
    site = Path(args.out or Path(cfg.log_dir) / "stats-site")
    names = {key: persona.name for key, persona in cfg.personas.items()}
    if args.build_only:
        with stats_site.site_lock(site):   # (the data files are shared between builds of the site)
            version = stats_site.build(path, site, names, **cfg.publish.brand, league_file=cfg.league_file)
        print(f"Built {version} in {site}")
        return
    if not cfg.publish.bucket:
        sys.exit("Set publish.bucket in config.yaml first (docs/tracking.md#sharing-the-stats-page).")
    try:
        with stats_site.site_lock(site):
            version = stats_site.publish(path, site, cfg.publish.bucket, cfg.publish.prefix, cfg.publish.region,
                                         names, **cfg.publish.brand, league_file=cfg.league_file)
    except ImportError:
        sys.exit('Publishing needs boto3: pip install -e ".[publish]"')
    print(f"Published {version} to s3://{cfg.publish.bucket}/{cfg.publish.prefix}")


def cmd_backup(cfg: Config, args) -> None:
    from . import backup

    if not Path(cfg.db_path).exists():
        sys.exit(f"No season database at {cfg.db_path}.")
    path = backup.run(cfg, force=args.force)
    print(f"Backed up to {path}" if path else f"Unchanged since the last copy in {backup.folder(cfg)}")


def cmd_report(cfg: Config, args) -> None:
    from . import report

    from . import cloud

    path = report.build(cfg, Path(args.config), args.description or "", paired=cloud.startup is not None)
    print(f"Saved the problem report to {path}")
    if args.send:
        if not cfg.report.upload_url:
            sys.exit("No report.upload_url set, so there's nowhere to send it; send the zip some other way.")
        print(f"Sent. Your report code is {report.show_code(report.upload(path, cfg.report.upload_url))}")


def cmd_fetch_report(cfg: Config, args) -> None:
    from . import report

    try:
        path = report.fetch(args.code, Path(args.out), args.stack, args.region, args.profile)
    except ValueError as e:
        sys.exit(str(e))
    print(f"Saved {path}")


def cmd_restore(cfg: Config, args) -> None:
    from . import backup

    src = Path(args.file)
    if not src.exists():
        sys.exit(f"No backup at {src}.")
    try:
        saved = backup.restore(src, cfg.db_path, backup.folder(cfg))
    except PermissionError:
        sys.exit("The season file is in use: stop the booth first.")
    print(f"Restored {src.name} as {cfg.db_path}" + (f" (the file it replaced is saved as {saved})" if saved else ""))


def cmd_cost(cfg: Config, args) -> None:
    from .usage import summarize

    print(summarize(cfg.log_dir, weeks=args.weeks, as_model=args.as_model))


def _load_env(config: str, profile: bool = False) -> None:
    """The booth's own .env, so its keys aren't shared machine-wide: next to config.yaml (the
    Windows app's home folder), else next to the code (a checkout or ZIP). Values here override
    anything set system-wide. `profile`: a RoundLocker Cloud profile's, next to its config.yaml only."""
    from . import dotenv
    from .dotenv import load_env

    loaded: list[str] = []
    beside_code = dotenv.CODE_ENV
    beside_config = dotenv.beside_config(config)
    if profile:   # (only the AI and voice keys a profile keeps, whatever else is in the file)
        from .cloud import load_profile_env

        loaded += load_profile_env(beside_config)
    for path in () if profile else dict.fromkeys((beside_code, beside_config)):   # the config's wins
        loaded += load_env(path)
    if loaded:
        logging.info("Loaded %s from .env", ", ".join(dict.fromkeys(loaded)))


def cmd_tray(parser, args, prof=None) -> None:
    from . import tray

    if args.write_icon:
        tray.write_icon(args.write_icon)
        return
    if args.config != "config.yaml":
        parser.error("tray uses config.yaml in its home folder: pass --home instead of -c")
    with contextlib.ExitStack() as held:
        if prof is not None:
            prof = _paired_tray(args, prof, held)
            if prof is None:
                return
        _tray(args, prof)


def _paired_tray(args, prof, held):
    """Paired with RoundLocker Cloud, before the tray logs or starts anything: a second launch opens the
    pairing's own stats page on RoundLocker Cloud (none: nothing) and ends (None); the first takes the
    profile's lifecycle lock (held by `held`, so it isn't unpaired from under it) and returns the
    pairing as it stands once it's held (cloud.running)."""
    from . import cloud, tray

    if not tray.single_instance():
        if url := cloud.web_stats_url(prof):
            tray.webbrowser.open(url)
        return None
    try:
        return held.enter_context(cloud.running(prof, "tray"))
    except TimeoutError:
        tray.fatal("RoundLocker is already running with this PC's RoundLocker Cloud pairing.")
        return None
    except cloud.CloudError as e:   # (unpaired, paired again or damaged while it started)
        tray.fatal(str(e))
        sys.exit(str(e))


def _tray(args, prof) -> None:
    from . import cloud, tray

    if prof is not None:   # paired with RoundLocker Cloud: the profile is its home (commentator.cloud)
        cloud.startup = prof
        home, first = prof.home, False
        launch_home = Path(args.home).resolve() if args.home else tray.default_home()
    else:
        home, first = tray.prepare_home(args.home)
        launch_home = home
    os.chdir(home)
    config = home / "config.yaml"
    _setup_logging(args.verbose, "logs", name="tray")
    for note in appdir.notes:
        logging.info("%s", note)
    if prof is not None:
        from .cloud import clean_env

        clean_env()
    _load_env(str(config), profile=prof is not None)
    if not args.self_test and prof is None:   # (the installer's pick is the self-hosted home's)
        tray.apply_installer_gspro_dir(home)
    from .cloud import booth_config

    cfg = booth_config(load_config(config), prof)
    if args.self_test:
        tray.self_test(home, cfg)
        return
    if prof is None and not tray.single_instance():   # (paired: looked at already, in _paired_tray)
        logging.info("RoundLocker is already running; opening the stats page")
        tray.open_running_stats(home)
        return
    from .updater import current_version

    logging.info("RoundLocker %s starting in %s", current_version(), home)
    if prof is None:
        tray.Tray(home, cfg, first_run=first).run()
        return
    tray.Tray(home, cfg, first_run=first, paired=prof, launch_home=launch_home).run()


def _refuse(args, message: str) -> None:
    """Nothing starts: say why to whoever started it (the tray's own window; a booth the tray started
    tells the tray, which then doesn't start it again; else the console)."""
    if args.command == "tray":
        from .tray import fatal

        fatal(message)
    elif args.command == "run" and appdir.env("READY_FILE"):
        from .config import BOOTH_STOP_CODE, BOOTH_STOPPED

        _booth_says(message, BOOTH_STOPPED)
        sys.exit(BOOTH_STOP_CODE)
    sys.exit(message)


# Commands that read or write the self-hosted booth's data, its stats page or its keys and outside
# services: refused while this PC is paired with RoundLocker Cloud (main).
SELF_HOSTED = frozenset({"stats", "stats-web", "publish", "restore", "backfill-log", "snap-minimap",
                         "import-league", "squabbit", "fetch-report", "notify-test"})


def _enter_profile(parser, args, prof) -> None:
    """Run the command in the cloud profile's home: refuse the self-hosted booth's commands and
    another config, keep the files named on the command line, and move there."""
    if args.command in ("say", "banter", "check", "eval"):
        sys.exit(f"`{args.command}` uses standalone providers. Paired booth AI runs during an admitted hole.")
    if args.command == "run" and args.console:
        parser.error("--console selects a self-hosted voice provider; use --no-commentary to record quietly")
    if args.command in SELF_HOSTED:
        sys.exit(f"This PC is paired with RoundLocker Cloud: `{args.command}` is the self-hosted booth's "
                 "(its data, stats page or keys), so it doesn't run while paired.")
    if args.config != "config.yaml":
        parser.error(f"this PC is paired with RoundLocker Cloud: it uses {prof.config}, not -c")
    for name in ("replay", "image", "log"):   # (inputs; what's written goes in the profile)
        if isinstance(value := getattr(args, name, None), str):
            setattr(args, name, os.path.abspath(value))
    os.chdir(prof.home)
    args.config = str(prof.config)


def main() -> None:
    # Windows consoles default to a legacy code page; OCR'd text can hold anything.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="roundlocker")
    parser.add_argument("-c", "--config", default="config.yaml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="Start the booth")
    p.add_argument("--replay", help="Replay a JSONL shot file instead of sniffing GSPro")
    p.add_argument("--console", action="store_true", help="Print lines instead of speaking them")
    p.add_argument("--no-commentary", action="store_true",
                   help="Record shots and rounds to the database without commentary (no API keys needed)")

    p = sub.add_parser("sniff", help="Print raw GSPro Open Connect messages")
    p.add_argument("--heartbeats", action="store_true")
    p.add_argument("--port", type=int, help="Override source.port")

    p = sub.add_parser("calibrate", help="Save a screenshot with the OCR regions drawn on it")
    p.add_argument("--image", help="Use a saved screenshot instead of the live screen")
    p.add_argument("--out", help="Output name stem (e.g. 'setup' -> logs/setup.png), default 'calibrate'")
    p.add_argument("--delay", type=int, default=0, help="Countdown seconds before grabbing, to bring a screen to the front")
    p = sub.add_parser("screen-check", help="Check what the booth reads from the GSPro screen that's up, "
                                            "and move boxes that are off their panels (--fix)")
    p.add_argument("--image", help="Use a saved screenshot instead of the live screen")
    p.add_argument("--delay", type=int, default=0, help="Countdown seconds before grabbing, to bring GSPro to the front")
    p.add_argument("--fix", action="store_true", help="Write boxes that read better moved to config.yaml (screen.regions)")
    p.add_argument("--bundle", action="store_true",
                   help="Also save the boxes' crops and the report under logs/screen-check/, for a bug report")
    p = sub.add_parser("ocr-test", help="Read the HUD once and print what was parsed")
    p.add_argument("--image", help="Use a saved screenshot instead of the live screen")

    p = sub.add_parser("fixture", help="Save a regression fixture (screen and GSPro log), or check against them")
    p.add_argument("action", choices=["save", "check"])
    p.add_argument("name", nargs="?", help="Fixture name for save, e.g. 3.1.6.20-3450x2160")
    p.add_argument("--image", help="A full-resolution frame (default: every log_dir/fixture-frame[-kind].png the booth saved)")
    p.add_argument("--kind", choices=["shot", "scorecard", "setup_players", "setup_holes", "setup_match"],
                   help="Screen kind: what --image shows, or the one saved frame to use (default: all saved)")
    p.add_argument("--log", help="GSPro's output_log.txt or Player.log (default: whichever of them "
                   "beside source.gspro_log GSPro wrote last)")
    p.add_argument("--no-screen", action="store_true", help="Skip the screen")
    p.add_argument("--no-log", action="store_true", help="Skip the log")

    sub.add_parser("notify-test", help="Send a test health push to the phone (ntfy)")

    p = sub.add_parser("say", help="Speak a test line")
    p.add_argument("text")
    p.add_argument("--speaker", help="Just this commentator (pbp or color); default: each in turn")
    p.add_argument("--voice", help="Override the voice id just for this line (e.g. ash, echo, verse, onyx)")

    p = sub.add_parser("banter", help="Fetch a live golf headline and play the booth's banter about it")
    p.add_argument("--headline", type=int, help="Use the Nth fetched headline (default: random)")

    sub.add_parser("check", help="Check the league file and that the models respond")
    sub.add_parser("test-booth", help="Test the AI booth end to end: the API keys it needs, each model, "
                   "and both commentators' voices through the speakers")

    p = sub.add_parser("eval", help="Measure invented claims over repeated replays")
    p.add_argument("--replay", default="data/sample_shots.jsonl")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--model", help="Override the model for every role in this eval")
    p.add_argument("--vision", action="store_true", help="Send screenshots (model must accept images)")

    sub.add_parser("stats", help="Season leaderboard from the shot database")

    p = sub.add_parser("stats-web", help="Browse the season database in a web page (read-only)")
    p.add_argument("--db", help="Database file (default: db_path, logs/season.db)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="Don't open a browser tab")

    p = sub.add_parser("publish", help="Upload the stats page to S3 (publish: in config.yaml)")
    p.add_argument("--db", help="Database file (default: db_path, logs/season.db)")
    p.add_argument("--out", help="Where to build the site (default: logs/stats-site)")
    p.add_argument("--build-only", action="store_true", help="Build the site but don't upload it")

    p = sub.add_parser("backup", help="Back up the season database now (backup: in config.yaml)")
    p.add_argument("--force", action="store_true", help="Take a copy even if nothing changed")

    p = sub.add_parser("report", help="Zip the logs, screens and setup into a problem report (no API keys)")
    p.add_argument("--send", action="store_true", help="Also send it to report.upload_url and print its code")
    p.add_argument("--description", "-m", help="What went wrong, in your own words (optional)")

    p = sub.add_parser("fetch-report", help="Download a sent problem report by its code (report-drop stack owner)")
    p.add_argument("code", help="The code the sender was given, like ABCD-EFGH")
    p.add_argument("--out", default=".", help="Folder to save it in (default: here)")
    p.add_argument("--stack", default=REPORT_DROP_STACK, help="The report-drop stack's name")
    p.add_argument("--region", help="The stack's region (default: the AWS profile's)")
    p.add_argument("--profile", help="AWS profile to use (default: the default credentials)")

    p = sub.add_parser("restore", help="Put a backup back as the season database (stop the booth first)")
    p.add_argument("file", help="A season-*.db.gz from the backup folder")

    p = sub.add_parser("backfill-log", help="Fill older shots' ball positions, aims, scramble picks and hole layouts from saved GSPro logs")
    p.add_argument("log", nargs="+", help="GSPro output_log.txt files")
    p.add_argument("--db", help="Database file (default: db_path, logs/season.db)")
    p.add_argument("--dry-run", action="store_true", help="Count what would be filled without changing the file")
    p.add_argument("--fix-starts", action="store_true",
                   help="Also correct stored ball positions the log disagrees with (group rounds recorded "
                        "before positions followed the shooter)")
    p = sub.add_parser("snap-minimap", help="Keep GSPro's minimap as a hole's replay background, replacing the "
                                            "one kept (the booth keeps one itself off each tee)")
    p.add_argument("--course", required=True, help="Course name, as the shots have it")
    p.add_argument("--hole", type=int, required=True, help="The course's hole number")
    p.add_argument("--session", type=int, help="Session it was taken in (default: the latest)")
    p.add_argument("--image", help="Use this full-screen screenshot instead of grabbing the screen")
    p.add_argument("--db", help="Database file (default: db_path, logs/season.db)")

    p = sub.add_parser("review", help="A session's log as a timeline plus a per-shot summary")
    p.add_argument("--date", help="YYYY-MM-DD, default today")
    p.add_argument("--summary", action="store_true", help="Only the per-shot table")

    p = sub.add_parser("import-league", help="Build the league file and history from the yearly spreadsheets")
    p.add_argument("current", help="This season's .xlsx")
    p.add_argument("history", nargs="*", help="Earlier seasons' .xlsx files")
    p.add_argument("--league-out", default="data/league.json")
    p.add_argument("--history-out", default="data/history.json")

    p = sub.add_parser("cost", help="Summarize LLM usage per night")
    p.add_argument("--weeks", type=int, default=12)
    p.add_argument("--as-model", help="Price every call as this Claude model, e.g. claude-sonnet-5-5")

    p = sub.add_parser("tray", help="The Windows app: run the booth and stats page from a tray icon")
    p.add_argument("--home", help="Folder for config.yaml, .env and logs (default %%LOCALAPPDATA%%\\RoundLocker)")
    p.add_argument("--self-test", action="store_true", help="Check the app loads and serves the stats page, then exit")
    p.add_argument("--write-icon", metavar="ICO", help="Write the app's icon to this .ico file and exit")

    p = sub.add_parser("squabbit", help="Read this league's data from Squabbit (needs .env credentials)")
    p.add_argument("--invite", help="League invite code (defaults to squabbit_invite in the league file)")
    p.add_argument("--tournament", help="Also print a tournament's fields and a sample scorecard")
    p.add_argument("--full", action="store_true", help="Print full field values (no truncation)")
    p.add_argument("--out", help="Write fetched data (emails redacted) to this JSON file instead of printing")
    p.add_argument("--handicaps", action="store_true", help="Apply live handicaps to the league file and print them")
    p.add_argument("--user", help="Print a user's profile document by Squabbit id (to find the handicap field)")
    p.add_argument("--cards", action="store_true",
                   help="Save each week's course card (tee rating/slope, par, stroke index) and handicap "
                        "settings next to the league file, for the booth's net scoring")
    p.add_argument("--validate", action="store_true",
                   help="Recompute every team's net on the league's leaderboards and report how many match")

    args = parser.parse_args()
    from . import cloud

    if args.command == "tray" and args.write_icon:
        return cmd_tray(parser, args)
    if args.command == "tray" and args.home:   # (a --home naming either folder across the rename: see appdir)
        from . import tray

        if not args.self_test and Path(args.home).resolve() == (tray.home_base() / tray.APP).resolve():
            args.home = None   # (the default folder, which is the old one till it's moved: tray.default_home)
        elif (followed := appdir.follow(args.home, tray.home_base())) != Path(args.home):
            appdir.notes.append(f"{args.home} has moved: using {followed}")
            args.home = str(followed)
    if args.command == "tray" and not args.self_test:
        from . import tray

        if tray.single_instance():   # (only the one tray moves the folder from before the rename: tray.migrate)
            try:
                tray.migrate(args.home)
            except Exception as e:   # noqa: BLE001 - tried again next start; the app runs as it is meanwhile
                appdir.notes.append(f"The move from Shotcast's folders stopped: {e!r}")
    if args.command == "tray" and args.self_test:   # (the release build's check, of the self-hosted app)
        if args.home is None and cloud.enabled() and cloud.marker().exists():
            sys.exit("This PC is paired with RoundLocker Cloud: tray --self-test runs only against a disposable "
                     "folder given with --home.")
        try:   # (nor against a cloud profile's home, kept from a pairing: that's no scratch folder)
            from .tray import default_home

            cloud.check_self_hosted((Path(args.home) if args.home else default_home()) / "config.yaml")
        except cloud.CloudError as e:
            sys.exit(str(e))
        return cmd_tray(parser, args)
    # Paired with RoundLocker Cloud, everything runs in the cloud profile's own home: its config.yaml,
    # .env, data and logs, never the self-hosted ones (commentator.cloud). Checked before anything is
    # logged or captured: a pairing that can't be trusted starts nothing, nor does a booth whose tray
    # started in another pairing (or in none). A paired booth then takes its profile's lifecycle lock,
    # and runs in the pairing as it stands once that's held (so it isn't unpaired as it starts, or from
    # under it).
    with contextlib.ExitStack() as held:
        try:
            prof = cloud.locate()
            cloud.check_expected(prof)
            if prof is None:   # (self-hosted: never in a cloud profile's home, kept from an earlier pairing)
                from .tray import default_home

                cloud.check_self_hosted(Path(args.home) / "config.yaml" if args.command == "tray" and args.home
                                        else default_home() / "config.yaml" if args.command == "tray"
                                        else args.config)
            if prof is not None and args.command == "run":
                prof = held.enter_context(cloud.running(prof, "run"))
        except TimeoutError:
            _refuse(args, "A booth is already running with this PC's RoundLocker Cloud pairing.")
        except cloud.CloudError as e:
            _refuse(args, str(e))
        cloud.startup = prof
        if args.command == "tray":
            return cmd_tray(parser, args, prof)
        _main(parser, args, prof)


def _main(parser, args, prof) -> None:
    from . import cloud

    if prof is not None:
        _enter_profile(parser, args, prof)
        cloud.clean_env()
    _setup_logging(args.verbose, "logs" if args.command == "run" else None)
    _load_env(args.config, profile=prof is not None)
    cfg = load_config(args.config) if Path(args.config).exists() else Config()
    if not Path(args.config).exists():
        logging.warning("%s not found; using defaults", args.config)
    # (paired: the allow-list again, in the profile, and the website's booth settings unless replaying)
    cfg = cloud.booth_config(cfg, prof, replay=bool(getattr(args, "replay", None)))

    handlers = {
        "run": cmd_run, "sniff": cmd_sniff, "calibrate": cmd_calibrate, "ocr-test": cmd_ocr_test, "screen-check": cmd_screen_check, "fixture": cmd_fixture, "notify-test": cmd_notify_test,
        "say": cmd_say, "banter": cmd_banter, "check": cmd_check, "test-booth": cmd_test_booth, "eval": cmd_eval, "stats": cmd_stats,
        "stats-web": cmd_stats_web,
        "publish": cmd_publish, "backup": cmd_backup, "report": cmd_report, "fetch-report": cmd_fetch_report, "restore": cmd_restore, "backfill-log": cmd_backfill_log, "snap-minimap": cmd_snap_minimap,
        "review": cmd_review,
        "cost": cmd_cost, "import-league": cmd_import_league, "squabbit": cmd_squabbit,
    }
    result = handlers[args.command](cfg, args)
    if asyncio.iscoroutine(result):
        try:
            asyncio.run(result)
        except KeyboardInterrupt:
            print("\nOff air.")


if __name__ == "__main__":
    main()
