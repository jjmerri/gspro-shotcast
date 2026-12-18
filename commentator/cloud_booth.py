"""The booth's side of cloud mode (roundlocker-cloud's docs/dev/thin-pc.md): in a cloud profile
(cloud.startup, as cloud.locate found it), the running booth sends its settled rounds up
(cloud_rounds). Read once, as the booth starts: self-hosted, nothing runs here. A pairing made or changed while it runs takes effect at the
next start; meanwhile the loop stops for good once the stored pairing isn't the one the booth started
with, and nothing else about the booth changes.

How uploads stand goes to logs/cloud-health.json (`HEALTH`) for the tray: a pairing the API no longer
accepts, uploads stopped, the API needing a newer RoundLocker (426), and, the one rule for everything
else (a round the API refuses too), finished rounds that haven't all been on RoundLocker Cloud for
BEHIND_S (`Uploads._behind`: by its outcome, whatever the cause). Each turns the
tray red. It's rewritten after every try, so it clears once that's resolved.

Every wait here is counted in elapsed seconds while the booth runs (cloud_rounds.Pace), never by the
time of day: a booth that starts counts afresh.

And as a paired booth starts (`tidy`), the profile's logs older than LOG_DAYS go (names, lines and
histories as told: the cloud has the rounds): the day files (booth-, tray- and transcript-DATE), the
rows of the files that are appended to (closer-prompts, usage, health-history). (The tray's crash
file, booth-errors.log, is the tray's to clear: tray.stale_errors, before it opens it for a booth.) The prompt and perf logs go after a week on
their own (prompt_log, perf_log). Self-hosted, or replaying, nothing is deleted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import cloud

log = logging.getLogger(__name__)

DRAIN_S = 15.0         # how often the upload loop looks for done rounds to send (a look at the season file:
                       # the API is only called when one is ready). A round goes up to this long after it's done.
BLOCKED_S = 900.0      # how long it waits when the cloud refuses every upload from this PC
BEHIND_S = 900.0       # finished rounds not all on RoundLocker Cloud for this long: the tray goes red, whatever the cause
HEALTH = "cloud-health.json"
LOG_DAYS = 30          # paired: how long the profile's logs are kept (tidy)
DAY_FILES = re.compile(r"(?:booth|tray|transcript)-(\d{4}-\d{2}-\d{2})\.(?:log|txt)")

# The live stream's word for the tray (cloud_stream.CloudStream: the month's streaming used up), shown
# with how uploads stand each time they're written. Set from the stream's thread; read here.
stream_issues: list[tuple[str, str]] = []
ai_issues: list[tuple[str, str]] = []


def set_ai_issue(reason: str | None) -> None:
    global ai_issues
    ai_issues = [("warn", reason)] if reason else []


def set_stream_issues(issues: list[tuple[str, str]]) -> None:
    global stream_issues
    stream_issues = list(issues)


def set_health(log_dir: str | Path, issues: list[tuple[str, str]]) -> None:
    """The tray's view of uploads: (level, message) pairs, level 'fail' or 'warn'; [] clears it."""
    path = Path(log_dir) / HEALTH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"issues": [{"level": lvl, "message": msg} for lvl, msg in issues]}),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.debug("Couldn't write %s", path, exc_info=True)


def tidy(cfg: Any, now: float | None = None) -> None:
    """As a paired booth starts (not a replay): the profile's logs older than LOG_DAYS deleted (above).
    Self-hosted, nothing. Never raises: what can't be deleted now is tried at the next start."""
    if cloud.startup is None or cfg.source.type == "replay":
        return
    try:
        age_logs(Path(cfg.log_dir), time.time() if now is None else now)
    except Exception:   # noqa: BLE001 - a log is never worth a booth that doesn't start
        log.warning("RoundLocker Cloud: old logs not tidied", exc_info=True)


def _row_time(row: dict) -> float | None:
    """When an appended row was written: usage's `ts` (seconds), the closer's `ts` and health's `ended`
    (local time, as text). None when it can't be told (the row is kept)."""
    for key in ("ts", "ended"):
        v = row.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str):
            try:
                return datetime.fromisoformat(v.replace(" ", "T")).timestamp()
            except ValueError:
                continue
    return None


def _trim(path: Path, cutoff: float) -> int:
    """Rewrite an appended JSON-lines file without its rows from before `cutoff`; rows that can't be
    read are kept. Returns how many went."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except FileNotFoundError:
        return 0
    kept = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        when = _row_time(row) if isinstance(row, dict) else None
        if when is None or when >= cutoff or not line.endswith("\n"):   # (an unfinished last row: kept)
            kept.append(line)
    if len(kept) == len(lines):
        return 0
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text("".join(kept), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return len(lines) - len(kept)


def age_logs(logs: Path, now: float) -> None:
    """The profile's logs from before LOG_DAYS ago deleted: the day files by the day in their name (never
    today's, nor the newest tray log: a tray running for weeks still writes the one it started), the
    appended files' rows by when each was written. The usage log's rows of the voice's billing months
    stay however old (tts.tiered.VoiceBudget counts this month's characters from them: a month can be
    longer than LOG_DAYS, and Google's runs from 7 or 8 am UTC on the 1st, so on the 1st before then
    it's still the month before)."""
    from .engine.common import CLOSER_PROMPTS

    cutoff = now - LOG_DAYS * 86400
    oldest = (date.fromtimestamp(now) - timedelta(days=LOG_DAYS)).isoformat()
    # The earliest month any provider is still in (Google's is UTC less 8 hours at most), from its first
    # day at midnight UTC, and 8 hours more to spare.
    month = (datetime.fromtimestamp(now, timezone.utc) - timedelta(hours=8)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=8)
    days = [(p, m) for p in logs.glob("*-*") if (m := DAY_FILES.fullmatch(p.name))]
    trays = sorted(m.group(1) for p, m in days if p.name.startswith("tray-"))
    files = 0
    for p, m in days:
        if m.group(1) >= oldest or p.name.startswith("tray-") and m.group(1) == trays[-1]:
            continue
        try:
            p.unlink()
            files += 1
        except OSError as e:   # (one held open: tried at the next start)
            log.debug("Couldn't delete %s: %s", p.name, e)
    rows = 0
    for name, before in ((CLOSER_PROMPTS, cutoff), ("health-history.jsonl", cutoff),
                         ("usage.jsonl", min(cutoff, month.timestamp()))):
        try:
            rows += _trim(logs / name, before)
        except OSError as e:
            log.debug("Couldn't trim %s: %s", name, e)
    if files or rows:
        log.info("RoundLocker Cloud: %d log file(s) and %d logged row(s) over %d days old deleted", files, rows,
                 LOG_DAYS)


def start(cfg: Any, prof: cloud.Profile | None = None,
          where: Callable[[], tuple[int, int, int, int]] | None = None,
          on_sent: Callable[[], None] | None = None) -> asyncio.Task | None:
    """As the booth runs (not a replay), in the cloud profile it started in (`prof`, else
    cloud.startup): the upload loop, and beside it a venue bay's claim cards (cloud_cards; `where`
    gives GSPro's monitor, for where they're drawn). `on_sent`: called (on the loop) after a try that
    sent rounds. None otherwise, and when the API no longer accepts the pairing (the tray is told why:
    rounds are kept in the profile)."""
    prof = prof or cloud.startup
    if prof is None or cfg.source.type == "replay":
        return None
    if prof.problem:
        log.warning("RoundLocker Cloud: rounds are kept in %s and not sent: %s", cfg.log_dir, prof.problem)
        set_health(cfg.log_dir, [("fail", f"RoundLocker Cloud: nothing is sent: {prof.problem}")])
        return None
    set_health(cfg.log_dir, ai_issues)
    log.info("RoundLocker Cloud: paired as sim %r; rounds are kept in %s and sent up", prof.rec.get("sim_name"),
             cfg.log_dir)
    return asyncio.create_task(_run(Uploads(cfg, prof, on_sent), prof, where), name="cloud-upload")


async def _run(uploads: "Uploads", prof: cloud.Profile, where: Callable[[], tuple[int, int, int, int]] | None) -> None:
    """The upload loop, with the claim cards' loop for as long as it runs."""
    from . import cloud_cards

    cards = asyncio.create_task(
        cloud_cards.Cards(uploads.cfg.db_path, cloud.moved(prof.rec["api"]), uploads._cloud, tuple(uploads.identity[:3]),
                          where).run(), name="cloud-cards")
    try:
        await uploads.run()
    finally:
        cards.cancel()
        await asyncio.gather(cards, return_exceptions=True)


class Uploads:
    def __init__(self, cfg: Any, prof: cloud.Profile, on_sent: Callable[[], None] | None = None) -> None:
        self.cfg, self.bound, self.identity = cfg, prof.bound, cloud.identity(prof.rec)
        self.on_sent = on_sent   # (the booth's leagues brought up to date: cloud_leagues)
        self.stopped = False   # the stored pairing isn't the booth's any more: nothing more goes out
        from . import cloud_rounds

        self.pace = cloud_rounds.Pace()   # what this run remembers between drains, and its clock
        # When every finished round was last on RoundLocker Cloud, on that clock: counted from the
        # booth's start (a queue that was stuck before a restart shows again BEHIND_S after it).
        self.clear_at = self.pace.clock()

    def _cloud(self) -> cloud.Cloud:
        """This PC's pairing, if it's still the one the booth started with (else PairingChanged)."""
        cl = cloud.Cloud(cloud.store(), expect=self.bound)
        if cl.identity != self.identity:
            raise cloud.PairingChanged("this PC's RoundLocker Cloud pairing changed; restart RoundLocker to use it")
        return cl

    def _behind(self) -> list[tuple[str, str]]:
        """The one rule of upload health, by its outcome and whatever the cause (the network, a busy
        or failing lock or season file, an answer this PC doesn't understand, a round the API
        refuses): a failure once finished rounds have gone BEHIND_S without all being on RoundLocker
        Cloud. A season file that can't even be read counts as behind."""
        from . import cloud_rounds

        now = self.pace.clock()
        try:
            n: int | None = cloud_rounds.behind(self.cfg.db_path)
        except Exception:   # noqa: BLE001 - not known to be clear
            log.debug("Couldn't read how uploads stand from %s", self.cfg.db_path, exc_info=True)
            n = None
        if n == 0:
            self.clear_at = now
            return []
        if now - self.clear_at <= BEHIND_S:
            return []
        return [("fail", f"RoundLocker Cloud: {n if n else 'some'} round(s) haven't gone up for "
                         f"{int((now - self.clear_at) // 60)} minutes (see cloud status)")]

    def _health(self, *issues: tuple[str, str]) -> None:
        """The tray's view, rewritten after every try: `issues` from this try, and whether uploads
        are behind."""
        set_health(self.cfg.log_dir, list(issues) + self._behind() + stream_issues + ai_issues)

    async def run(self) -> None:
        from . import cloud_rounds

        while True:
            wait = DRAIN_S
            try:
                out = await asyncio.to_thread(cloud_rounds.drain, self._cloud(), self.cfg.db_path, self.pace,
                                              cloud_rounds.CEILING_S, 0)
                if out.sent:
                    log.info("RoundLocker Cloud: %s round(s) sent", len(out.sent))
                    if self.on_sent is not None:
                        try:
                            self.on_sent()
                        except Exception:   # noqa: BLE001 - never stops the uploads
                            log.exception("RoundLocker Cloud: after sending rounds")
                self._health()
            except (cloud.NotPaired, cloud.PairingChanged, cloud_rounds.NotThisPairing) as e:
                # Not paired, paired elsewhere, a pairing file that can't be trusted, a season file
                # that isn't this pairing's: nothing more till RoundLocker restarts.
                log.warning("RoundLocker Cloud: nothing more sent till RoundLocker restarts: %s", e)
                self._health(("fail", f"RoundLocker Cloud: uploads stopped: {e}"))
                self.stopped = True
                return
            except cloud.TooOld as e:
                log.warning("RoundLocker Cloud: %s", e)
                self._health(("fail", f"RoundLocker Cloud needs RoundLocker {e.minimum} or later: update RoundLocker"))
                wait = BLOCKED_S
            except cloud_rounds.Blocked as e:
                log.warning("RoundLocker Cloud: %s", e)
                self._health(("fail", f"RoundLocker Cloud: {e}"))
                wait = BLOCKED_S
            except TimeoutError:
                self._health()   # (the command line is uploading; if it lasts, `_behind` shows it)
            except asyncio.CancelledError:
                raise
            except Exception as e:   # noqa: BLE001 - the network, a refresh refused, a busy file: tried again
                log.warning("RoundLocker Cloud: rounds not sent: %s", e)
                self._health()
            await asyncio.sleep(wait)
