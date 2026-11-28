"""A paired booth's leagues from Shotcast Cloud: each league's setup and pack, kept in the profile
(shotcast-cloud's docs/dev/league-cloud.md, A1; the calls are in its device-api.md).

The cloud is the authority on a league, and the PC keeps no league file of its own. So a paired
booth asks `GET /api/sync` what its tenant's leagues are, and, with league play, fetches each active
league's setup when its `setup_revision` moved (`GET /api/setup/{id}`) and its pack when its
`pack_generation` moved (`GET /api/devices/leagues/{id}/pack`, sending the ETag it holds as
If-None-Match). The pack is the league's facts for the booth: each week's handicaps, stroke index and
who has played it, this bay's rounds with the server's word on each, and with the Booth the board,
closest to the pin, the longest drive and how the field scored each hole.

Kept in the profile's logs (`FOLDER`): `setups.json` (every kept league's setup, bound to the pairing,
as prior art kept them) and `<id>.pack.json` (the league's pack as the cloud sent it). Nothing reads
them yet (the booth's leagues come next: `kept` is what it will read).

**A setup and a pack are used only as a matching pair**: the pack built from that setup's revision.
A new setup is kept beside the paired one (`next`) until a pack built from its revision is here
too; then the pair is that setup and that pack, and the old setup goes (one write of setups.json).
Until then the old pair stands. A pack built from a setup newer than any kept makes the PC fetch
the setup first; a pack that matches no kept setup is dropped (its ETag isn't kept, so it's asked
for again). Each file is written whole (a temporary file, then renamed over), and the pack before
the setups that pair it, so a reader always finds a pair by the pack's revision (`kept`).

Forgotten: a league's copies on a 403, or a 404 `not_found`, for it (a 404 `no_pack`, its pack not
built yet, is a failed call); every league's when sync no longer lists it
(or it isn't active), or the account has no league play; a league whose copies haven't been known
current for AGE_DAYS (the PC offline that long, say); the whole folder when the PC is unpaired
(`forget`). A failed call (the network, a server error, an answer that isn't whole) keeps what was
there. One sync at a time across processes (the booth's, `cloud sync`'s), under a lock beside the
folder (`locks.py`).

When (the booth's `Syncs`): at start; at the setup screen, once its names stand (`DEBOUNCE_S`); after
an upload that sent rounds, and again AFTER_UPLOAD_S later (for the worker's run); on arriving at
GSPro's course list. At most once in GAP_S (one asked sooner waits for it), never on an idle timer,
off the event loop, each call given CALL_S. A pack whose generation hasn't moved is asked for once
a run, with its ETag (a 304, almost always), so an account that gained or lost the Booth gets the
pack's other shape. A 429 holds every sync for its Retry-After; offline or throttled, it's said
once. Self-hosted, replaying, or a pairing the API no longer accepts: none of this runs, no file is
made, and this module isn't imported.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

FOLDER = "leagues"                  # in the profile's logs
SETUPS = "setups.json"
FORMAT = 1                          # setups.json's own shape
SETUP_FORMAT = 1                    # GET /api/setup's `format`: another is ignored
PACK_FORMAT = 1                     # the pack's `v`: another is ignored
SYNC_PATH = "/api/sync"
AGE_DAYS = 30                       # a league's copies not known current this long are dropped
CALL_S = 10.0                       # a call's longest
GAP_S = 60.0                        # at most one sync in this long
DEBOUNCE_S = 1.0                    # the setup screen's names stand this long first
AFTER_UPLOAD_S = 30.0               # once more after an upload that sent rounds: the worker has run
LOCK_S = 30.0                       # how long a sync waits for another process's
_ID = re.compile(r"^[a-z2-7]{16}$")   # a league id (the cloud's access.LeagueId): it names a file


class Bad(ValueError):
    """An answer that isn't whole: dropped, and what was kept stays."""


class Throttled(Exception):
    def __init__(self, wait: float) -> None:
        self.wait = wait
        super().__init__(f"Shotcast Cloud: this PC's league allowance is spent; asking again in {int(wait)}s")


def folder_for(logs: str | Path) -> Path:
    return Path(logs) / FOLDER


def lock_path(folder: Path) -> Path:
    """Beside the folder, not in it: `forget` deletes the folder while holding it."""
    return folder.with_name(folder.name + ".lock")


def pack_path(folder: Path, league: str) -> Path:
    return folder / f"{league}.pack.json"


# ---- the files ---------------------------------------------------------------------------------------

def _write(path: Path, doc: Any) -> None:
    """`doc` as JSON, whole or not at all: a temporary file beside it, on the disk, then renamed over."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):   # (Windows: a reader holding the file open for a moment)
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _setups(folder: Path, bound: list | tuple | None) -> dict[str, dict[str, Any]]:
    """The kept leagues, if setups.json is whole and this pairing's (`bound`: the protected binding);
    else none."""
    got = _read(folder / SETUPS)
    if (not isinstance(got, dict) or got.get("v") != FORMAT or not isinstance(got.get("leagues"), dict)
            or (bound is not None and got.get("bound") != list(bound))):
        return {}
    return {k: v for k, v in got["leagues"].items() if _ID.match(k) and isinstance(v, dict)}


def _save(folder: Path, bound: list | tuple, leagues: dict[str, dict[str, Any]]) -> None:
    _write(folder / SETUPS, {"v": FORMAT, "bound": list(bound), "leagues": leagues})


def _pack_of(folder: Path, league: str) -> dict[str, Any] | None:
    got = _read(pack_path(folder, league))
    try:
        return check_pack(got, league)
    except Bad:
        return None


def _drop(folder: Path, leagues: dict[str, dict[str, Any]], league: str) -> None:
    """A league's copies forgotten: its pack file now, its setups at the next save."""
    leagues.pop(league, None)
    pack_path(folder, league).unlink(missing_ok=True)


def _tidy(folder: Path, leagues: dict[str, dict[str, Any]]) -> None:
    """Pack files of leagues no longer kept, and temporary files left by a crash, deleted."""
    if not folder.is_dir():
        return
    for p in folder.iterdir():
        if p.name.endswith(".tmp") or (p.name.endswith(".pack.json") and p.name[:-len(".pack.json")] not in leagues):
            p.unlink(missing_ok=True)


def _age(folder: Path, leagues: dict[str, dict[str, Any]], now: float) -> list[str]:
    """Leagues not known current in AGE_DAYS, dropped. Returns them."""
    old = [k for k, v in leagues.items() if not _number(v.get("checked")) or v["checked"] < now - AGE_DAYS * 86400]
    for k in old:
        _drop(folder, leagues, k)
    return old


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def kept(logs: str | Path, bound: list | tuple, now: float | None = None) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """The matching pairs kept for this pairing: league id -> (its setup entry {name, status, revision,
    setup}, its pack), each pack built from that setup's revision and known current within AGE_DAYS.
    A league with a setup and no pack of its revision isn't here."""
    folder = folder_for(logs)
    now = time.time() if now is None else now
    out = {}
    for league, entry in _setups(folder, bound).items():
        if not _number(entry.get("checked")) or entry["checked"] < now - AGE_DAYS * 86400:
            continue
        pack = _pack_of(folder, league)
        if pack is None:
            continue
        for setup in (entry, entry.get("next")):
            if isinstance(setup, dict) and setup.get("revision") == pack["revision"] and isinstance(setup.get("setup"), dict):
                out[league] = ({"name": entry.get("name"), "status": entry.get("status"),
                                "revision": setup["revision"], "setup": setup["setup"]}, pack)
                break
    return out


def forget(logs: str | Path, wait: float = 60.0) -> None:
    """Delete every kept league (on unpair), after any sync under way has finished."""
    from .locks import file_lock

    folder = folder_for(logs)
    if not folder.exists():
        return
    with file_lock(lock_path(folder), wait, "a league sync holds"):
        shutil.rmtree(folder, ignore_errors=True)
    lock_path(folder).unlink(missing_ok=True)


# ---- the answers ---------------------------------------------------------------------------------------

def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def check_sync(got: Any) -> tuple[bool, dict[str, dict[str, Any]]]:
    """GET /api/sync's answer: (league play, league id -> {name, status, setup_revision, pack_generation})."""
    if not isinstance(got, dict) or not isinstance(got.get("leagues"), list):
        raise Bad("not a sync answer")
    out = {}
    for lg in got["leagues"]:
        if not isinstance(lg, dict) or not isinstance(lg.get("id"), str) or not _int(lg.get("setup_revision")):
            raise Bad("a league in the sync answer isn't whole")
        if not _ID.match(lg["id"]):
            continue   # (not an id this PC can name a file by: never one of the cloud's)
        gen = lg.get("pack_generation", 0)
        out[lg["id"]] = {"name": lg.get("name") if isinstance(lg.get("name"), str) else None,
                         "status": lg.get("status"), "setup_revision": lg["setup_revision"],
                         "pack_generation": gen if _int(gen) else 0}
    return got.get("league_play") is True, out


def check_setup(got: Any) -> dict[str, Any]:
    """GET /api/setup/{id}'s answer: {revision, setup}."""
    if not isinstance(got, dict) or got.get("format", SETUP_FORMAT) != SETUP_FORMAT:
        raise Bad(f"not a setup of format {SETUP_FORMAT}")
    if not _int(got.get("revision")) or not isinstance(got.get("setup"), dict):
        raise Bad("the setup isn't whole")
    return {"revision": got["revision"], "setup": got["setup"]}


def check_pack(got: Any, league: str) -> dict[str, Any]:
    """A pack of this league in the format this PC reads: its parts the booth relies on are there."""
    if not isinstance(got, dict) or got.get("v") != PACK_FORMAT:
        raise Bad(f"not a pack of format {PACK_FORMAT}")
    if got.get("league") != league or not _int(got.get("generation")) or not _int(got.get("revision")):
        raise Bad("the pack isn't this league's, or has no generation or revision")
    for k, kind in (("teams", list), ("weeks", dict), ("handicaps", dict), ("rounds", dict)):
        if not isinstance(got.get(k), kind):
            raise Bad(f"the pack has no {k}")
    return got


def _wait(r: Any) -> float:
    try:
        wait = float(r.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        return 300.0
    return min(max(wait, 1.0), 86400.0) if wait == wait else 300.0


def _get(cl: Any, path: str, headers: dict | None = None) -> Any:
    """A device call; a 429 raises Throttled (any other answer is the caller's)."""
    r = cl.request("GET", path, headers=headers, timeout=CALL_S)
    if r.status_code == 429:
        raise Throttled(_wait(r))
    return r


def _gone(r: Any) -> bool:
    """The cloud's word that this PC may no longer keep the league: a 403 (no league play), or a 404
    `not_found` (not this tenant's league). Another 404 (`no_pack`: its pack isn't built yet; a proxy's
    page) is a failed call: what's kept stays."""
    if r.status_code == 403:
        return True
    if r.status_code != 404:
        return False
    try:
        got = r.json()
    except ValueError:
        return False
    return isinstance(got, dict) and got.get("error") == "not_found"


def _json(r: Any, what: str) -> Any:
    try:
        return r.json()
    except ValueError:
        raise Bad(f"{what} isn't JSON") from None


# ---- a sync ------------------------------------------------------------------------------------------

class Done:
    """What a sync did (for the log and `cloud sync`)."""

    def __init__(self) -> None:
        self.setups: list[str] = []      # leagues whose setup was fetched
        self.packs: list[str] = []       # leagues whose pack was fetched (a 304 isn't)
        self.dropped: list[str] = []     # leagues forgotten
        self.failed: list[str] = []      # leagues a call failed for (their copies kept)
        self.pairs = 0                   # matching pairs kept after it


def sync(cl: Any, logs: str | Path, asked: set[str] | None = None, now: Callable[[], float] = time.time) -> Done:
    """Bring the kept leagues up to date for a paired cloud.Cloud (`cl`), in the profile's `logs`.
    `asked`: the leagues whose pack this run has asked for already (a pack that hasn't moved is asked
    for once a run, with its ETag); the caller's, added to. Raises Throttled on a 429, cloud.CloudError
    for a refused sync (and cloud.Unreachable for the network): what was kept stays."""
    from .locks import file_lock

    folder = folder_for(logs)
    with file_lock(lock_path(folder), LOCK_S, "another league sync holds"):
        return _sync(cl, folder, set() if asked is None else asked, now)


def _sync(cl: Any, folder: Path, asked: set[str], now: Callable[[], float]) -> Done:
    from .cloud import CloudError, NotPaired, PairingChanged, TooOld, Unreachable, _message

    done = Done()
    bound = list(cl.bound)
    leagues = _setups(folder, bound)
    done.dropped += _age(folder, leagues, now())
    try:
        r = _get(cl, SYNC_PATH)
        if r.status_code != 200:
            raise CloudError(f"Shotcast Cloud didn't say what this PC's leagues are (HTTP {r.status_code}: "
                             f"{_message(r)})")
        play, listed = check_sync(_json(r, "the sync answer"))
        for league in list(leagues):
            lg = listed.get(league)
            if not play or lg is None or lg["status"] != "active" or lg["setup_revision"] < 1:
                _drop(folder, leagues, league)
                done.dropped.append(league)
        for league, lg in listed.items():
            if not play or lg["status"] != "active" or lg["setup_revision"] < 1:
                continue
            try:
                _league(cl, folder, bound, leagues, league, lg, asked, now, done)
            except (NotPaired, PairingChanged, TooOld, Unreachable):
                raise
            except (Bad, CloudError) as e:   # (that league's copies kept; the others go on)
                done.failed.append(league)
                log.warning("Shotcast Cloud: league %s not brought up to date (what's kept stays): %s", league, e)
    finally:
        if leagues or folder.exists():   # (no folder made for none)
            _save(folder, bound, leagues)
            _tidy(folder, leagues)
    done.pairs = len(kept(folder.parent, bound, now()))
    return done


def _newest(entry: dict[str, Any]) -> int:
    nxt = entry.get("next")
    return max(entry.get("revision") or 0, nxt.get("revision") or 0 if isinstance(nxt, dict) else 0)


def _league(cl: Any, folder: Path, bound: list, leagues: dict[str, dict[str, Any]], league: str,
            lg: dict[str, Any], asked: set[str], now: Callable[[], float], done: Done) -> None:
    """One league: its setup if it moved, then its pack if it moved (or isn't asked for yet this run)."""
    from .cloud import CloudError, _message

    entry = leagues.setdefault(league, {"revision": 0, "setup": None})
    entry["name"], entry["status"] = lg["name"], lg["status"]
    paired = _pack_of(folder, league) is not None   # (only a pack that matched a setup is ever written)

    def fetch_setup() -> bool:
        """The league's setup, kept as `next` (or as the setup, before there's a pack). False: the
        league is forgotten (_gone)."""
        r = _get(cl, f"/api/setup/{league}")
        if _gone(r):
            _drop(folder, leagues, league)
            done.dropped.append(league)
            return False
        if r.status_code != 200:
            raise CloudError(f"its setup wasn't given (HTTP {r.status_code}: {_message(r)})")
        got = check_setup(_json(r, "the setup"))
        done.setups.append(league)
        entry.setdefault("checked", now())   # (a league new here: known current now)
        if got["revision"] == entry.get("revision"):
            entry.pop("next", None)
        elif not isinstance(entry.get("setup"), dict) or not paired:
            entry.update(got)          # (nothing paired yet: this one waits for its pack)
            entry.pop("next", None)
        else:
            entry["next"] = got        # (the paired one stands till a pack of this one's here)
        # (on the disk before a pack of its revision can be: a reader finds the pair by the pack's)
        _save(folder, bound, leagues)
        return True

    if lg["setup_revision"] != _newest(entry) and not fetch_setup():
        return
    gen = lg["pack_generation"]
    if gen < 1:   # (no pack built yet: the setup waits for one, and a kept pair stands till it ages)
        return
    if gen == entry.get("generation") and league in asked and paired:
        entry["checked"] = now()
        return
    etag = entry.get("etag") if paired else None
    r = _get(cl, f"/api/devices/leagues/{league}/pack", {"If-None-Match": etag} if etag else None)
    asked.add(league)
    if _gone(r):
        _drop(folder, leagues, league)
        done.dropped.append(league)
        return
    if r.status_code == 304:
        entry["checked"] = now()
        return
    if r.status_code != 200:
        raise CloudError(f"its pack wasn't given (HTTP {r.status_code}: {_message(r)})")
    pack = check_pack(_json(r, "the pack"), league)
    done.packs.append(league)
    if pack["revision"] > _newest(entry):   # (built from a setup this PC hasn't: that first)
        if not fetch_setup():
            return
    match = [s for s in (entry, entry.get("next")) if isinstance(s, dict) and s.get("revision") == pack["revision"]
             and isinstance(s.get("setup"), dict)]
    if not match:
        log.info("Shotcast Cloud: league %s's pack (setup revision %s) matches no setup kept here; not kept",
                 league, pack["revision"])
        return
    _write(pack_path(folder, league), pack)   # (before the setups that pair it)
    if match[0] is not entry:   # (the new setup's pair: the two replace the old pair)
        entry.update(revision=match[0]["revision"], setup=match[0]["setup"])
        del entry["next"]
    entry.update(generation=pack["generation"], etag=r.headers.get("ETag"), checked=now())


# ---- the booth's syncs ---------------------------------------------------------------------------------

class Syncs:
    """The booth's syncs, on its event loop; each runs in a thread. `cloud`: the PC's pass, still the
    booth's pairing (else cloud.PairingChanged); `logs`: the profile's logs."""

    def __init__(self, logs: str | Path, cloud: Callable[[], Any]) -> None:
        self.logs, self.cloud = logs, cloud
        self.asked: set[str] = set()      # packs asked for this run
        self.last = -GAP_S                # (monotonic) when the last sync started
        self.task: asyncio.Task | None = None       # the one waiting (debounce, the gap) or under way
        self.later: asyncio.Task | None = None      # the one AFTER_UPLOAD_S after an upload
        self.hold = 0.0                   # (monotonic) a 429's wait: nothing is asked till then
        self.stopped = False              # the pairing isn't the booth's any more
        self.said: set[str] = set()       # what went wrong, said once till a sync goes through

    def want(self, why: str, debounce: float = 0.0) -> None:
        """A sync, `debounce` seconds from now (a later want starts that wait again), and never within
        GAP_S of the last: one asked sooner waits for it. One already waiting or under way stands."""
        if self.stopped:
            return
        if self.task is not None and not self.task.done():
            if not debounce or not getattr(self.task, "debounced", False) or getattr(self.task, "flying", False):
                return
            self.task.cancel()   # (the names changed again: their wait starts again)
        self.task = asyncio.get_running_loop().create_task(self._run(why, debounce), name="league-sync")
        self.task.debounced = bool(debounce)   # type: ignore[attr-defined]

    def uploaded(self) -> None:
        """Rounds went up: a sync now, and once more AFTER_UPLOAD_S later (the worker's run)."""
        self.want("rounds sent")
        if self.later is None or self.later.done():
            self.later = asyncio.get_running_loop().create_task(self._after(), name="league-sync-later")

    async def _after(self) -> None:
        await asyncio.sleep(AFTER_UPLOAD_S)
        self.want("after rounds sent")

    async def ready(self) -> None:
        """Wait, cloud_history.BOUND_S at most, for a sync under way (not one waiting its turn)."""
        from .cloud_history import BOUND_S

        task = self.task
        if task is not None and not task.done() and getattr(task, "flying", False):
            await asyncio.wait({task}, timeout=BOUND_S)

    def _say(self, key: str, text: str) -> None:
        if key not in self.said:
            self.said.add(key)
            log.warning("%s", text)

    async def _run(self, why: str, debounce: float) -> None:
        from . import cloud
        from .cloud_history import _daemon

        try:
            wait = max(debounce, self.last + GAP_S - time.monotonic(), self.hold - time.monotonic())
            if wait > 0:
                await asyncio.sleep(wait)
            if self.stopped:
                return
            self.last = time.monotonic()
            asyncio.current_task().flying = True   # type: ignore[union-attr]
            try:
                done = await asyncio.wait_for(
                    _daemon(lambda: sync(self.cloud(), self.logs, self.asked)), CALL_S * 6 + LOCK_S)
            except asyncio.TimeoutError:
                raise cloud.Unreachable("the league sync took too long") from None
            self.said.clear()
            if done.setups or done.packs or done.dropped:
                log.info("Shotcast Cloud: leagues brought up to date (%s): %d setup(s) and %d pack(s) fetched, "
                         "%d forgotten; %d league(s) ready", why, len(done.setups), len(done.packs),
                         len(done.dropped), done.pairs)
        except asyncio.CancelledError:
            raise
        except Throttled as e:
            self.hold = time.monotonic() + e.wait
            self._say("throttled", str(e))
        except (cloud.NotPaired, cloud.PairingChanged, cloud.TooOld) as e:
            self.stopped = True
            log.warning("Shotcast Cloud: leagues no longer brought up to date: %s", e)
        except cloud.Unreachable as e:
            self._say("offline", f"Shotcast Cloud: leagues not brought up to date (the booth goes on with what "
                                 f"it has): {e}")
        except Exception as e:   # noqa: BLE001 - a refusal, a busy lock, an odd answer: what's kept stays
            self._say(type(e).__name__, f"Shotcast Cloud: leagues not brought up to date (what's kept stays): {e}")


def start(cfg: Any) -> Syncs | None:
    """As a paired booth starts (cloud.startup, connected; not a replay): its syncs, the first asked
    for now. Self-hosted, replaying, or the API no longer accepting the pairing: None."""
    from . import cloud

    prof = cloud.startup
    if prof is None or cfg.source.type == "replay" or not prof.connected:
        return None
    identity, bound = cloud.identity(prof.rec), prof.bound

    def pass_() -> Any:
        cl = cloud.Cloud(cloud.store(), expect=bound)
        if cl.identity != identity:
            raise cloud.PairingChanged("this PC's Shotcast Cloud pairing changed; restart Shotcast to use it")
        return cl

    syncs = Syncs(prof.logs, pass_)
    syncs.want("start")
    return syncs
