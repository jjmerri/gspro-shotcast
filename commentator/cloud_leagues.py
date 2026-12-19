"""A paired booth's leagues from RoundLocker Cloud: each league's setup and pack, kept in the profile
(roundlocker-cloud's docs/dev/league-cloud.md, A1; the calls are in its device-api.md).

The cloud is the authority on a league, and the PC keeps no league file of its own. So a paired
booth asks `GET /api/sync` what its tenant's leagues are, and, with league play, fetches each active
league's setup when its `setup_revision` moved (`GET /api/setup/{id}`) and its pack when its
`pack_generation` moved (`GET /api/devices/leagues/{id}/pack`, sending the ETag it holds as
If-None-Match). The pack is the league's facts for the booth: each week's handicaps, stroke index and
who has played it, this bay's rounds with the server's word on each, and with the Booth the board,
closest to the pin, the longest drive and how the field scored each hole.

Kept in the profile's logs (`FOLDER`): `setups.json` (every kept league's setup, bound to the pairing,
as prior art kept them) and `<id>.pack.json` (the league's pack as the cloud sent it). The booth's
leagues read them (cloud_league.load: `kept`'s pairs, and `kept_setups` for a league with no pair).

**A setup and a pack are used only as a matching pair**: the pack built from that setup's revision.
A new setup is kept beside the paired one (`next`) until a pack built from its revision is here
too; then the pair is that setup and that pack, and the old setup goes (one write of setups.json).
Until then the old pair stands. A pack built from a setup newer than any kept makes the PC fetch
the setup first; a pack that matches no kept setup is dropped (its ETag isn't kept, so it's asked
for again). Each file is written whole (a temporary file, then renamed over), and the pack before
the setups that pair it, so a reader always finds a pair by the pack's revision (`kept`); a sync
that stopped between the two writes is put right first thing at the next (`_settle`).

**The booth settings** (the website-owned ones: cloud_settings) ride on the same sync: its
`settings_revision` moving fetches `GET /api/settings`, kept as `settings.json` beside the folder.
A failure there keeps the last good copy and doesn't stop the leagues'.

**The hint's `how`s** the server takes (the sync's `hint_hows`; one without it takes `auto` and
`asked`) are kept in setups.json too (`hint_hows`), for the uploader: it sends `unanswered` only to
a server that listed it (cloud_league.hint). A failed sync keeps the last word.

**A league's seasons part** (its earlier seasons, for the booth's league history; roundlocker-cloud's
docs/dev/league-seasons.md, A4), with league play and the Booth: fetched when the sync's
`seasons_generation` moves (`GET /api/devices/leagues/{id}/seasons`, with its ETag), kept as
`<id>.seasons.json` and noted in the league's entry (`seasons`: {generation, etag, checked}). It isn't
paired with a setup: the part read is the one held. A `seasons_generation` of 0 (none, or not both
gates) drops it, as does the route's 403 `not_in_plan` (the league's setup and pack stay); its 404
`not_found` forgets the league, as the pack route's does; its 404 `no_seasons` (none built yet) keeps
what's held. A generation that doesn't come (a failed call, a part that isn't whole) is asked for once
a run; a part of a format this PC doesn't read is left (what's held stays, no failure). It goes with
its league, and ages out on its own `checked` as a league does.

Forgotten: a league's copies on the cloud's own word, a 403 `not_in_plan` or a 404 `not_found`, for
it (a 404 `no_pack`, its pack not built yet, or a proxy's or firewall's 403 or 404 page, is a failed
call); every league's when sync no longer lists it (or it isn't active), or the account has no league
play; a league whose copies haven't been known current for AGE_DAYS (the PC offline that long, say);
the whole folder when the PC is unpaired (`forget`). A failed call (the network, a server error, an
answer that isn't whole) keeps what was there, and a setups.json that can't be read stops the sync
before it saves anything. One sync at a time across processes (the booth's, `cloud sync`'s), under a
lock beside the folder (`locks.py`).

When (the booth's `Syncs`): at start; at the setup screen, once names it hasn't asked for stand
(`DEBOUNCE_S`); after an upload that sent rounds, and again AFTER_UPLOAD_S later (for the worker's
run); on arriving at GSPro's course list. At most once in GAP_S (one asked sooner waits for it), never
on an idle timer, off the event loop, each call given CALL_S. A pack whose generation hasn't moved is
asked for once a run, with its ETag (a 304, almost always), so an account that gained or lost the
Booth gets the pack's other shape. A 429 from the pack route holds that league's pack for its
Retry-After (the limit is per device and league); one from the sync itself holds every sync.
Offline or throttled, it's said once. Self-hosted, replaying, or a pairing the API no longer
accepts: none of this runs, no file is made, and this module isn't imported.

Accepted, as it stands:
- a pairing the API no longer accepts (refused, revoked) keeps its files till it's unpaired: whether
  such a booth reads `kept` is the booth's leagues' to decide;
- a second upload within AFTER_UPLOAD_S of the first doesn't move the follow-up sync: it runs
  AFTER_UPLOAD_S after the first (and the upload's own sync has seen the second);
- CALL_S bounds each call, not a whole sync: the booth gives a sync CALL_S * 6 + LOCK_S, after which
  it goes on without it (the thread finishes, holding the lock, and the next sync waits for it).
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
SEASONS_FORMAT = 1                  # the seasons part's `v`: another is ignored
SYNC_PATH = "/api/sync"
OLD_HINT_HOWS = ("auto", "asked")   # what a server whose sync has no `hint_hows` takes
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
        super().__init__(f"RoundLocker Cloud: this PC's league allowance is spent; asking again in {int(wait)}s")


def folder_for(logs: str | Path) -> Path:
    return Path(logs) / FOLDER


def lock_path(folder: Path) -> Path:
    """Beside the folder, not in it: `forget` deletes the folder while holding it."""
    return folder.with_name(folder.name + ".lock")


def pack_path(folder: Path, league: str) -> Path:
    return folder / f"{league}.pack.json"


def seasons_path(folder: Path, league: str) -> Path:
    return folder / f"{league}.seasons.json"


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


def _setups(folder: Path, bound: list | tuple | None, strict: bool = False) -> dict[str, dict[str, Any]]:
    """The kept leagues, if setups.json is whole and this pairing's (`bound`: the protected binding);
    else none. `strict` (a sync): a file that's there but can't be read (held open, a disk error)
    raises OSError, so the sync stops before it saves or tidies anything over it."""
    path = folder / SETUPS
    if strict:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        try:
            got = json.loads(text)
        except ValueError:   # (torn by hand, say: made again from the cloud)
            got = None
    else:
        got = _read(path)
    if (not isinstance(got, dict) or got.get("v") != FORMAT or not isinstance(got.get("leagues"), dict)
            or (bound is not None and got.get("bound") != list(bound))):
        return {}
    return {k: v for k, v in got["leagues"].items() if _ID.match(k) and isinstance(v, dict)}


def _save(folder: Path, bound: list | tuple, leagues: dict[str, dict[str, Any]],
          hint_hows: list[str] | None = None) -> None:
    """setups.json written whole. `hint_hows` None: the ones the file has stay."""
    if hint_hows is None:
        hint_hows = _hint_hows(folder, bound)
    _write(folder / SETUPS, {"v": FORMAT, "bound": list(bound), "leagues": leagues}
           | ({"hint_hows": hint_hows} if hint_hows is not None else {}))


def _hint_hows(folder: Path, bound: list | tuple) -> list[str] | None:
    """The hint `how`s kept for this pairing (none kept: None)."""
    got = _read(folder / SETUPS)
    if not isinstance(got, dict) or got.get("v") != FORMAT or got.get("bound") != list(bound):
        return None
    hows = got.get("hint_hows")
    return [h for h in hows if isinstance(h, str)] if isinstance(hows, list) else None


def hint_hows(logs: str | Path, bound: list | tuple) -> set[str] | None:
    """The upload hint's `how`s the server said it takes at the last sync that went through (none
    kept: what every server takes). None: setups.json is there but can't be read just now (held
    open as it's replaced, say), so it's not known."""
    path = folder_for(logs) / SETUPS
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set(OLD_HINT_HOWS)
    except (OSError, ValueError):
        return None
    got = _hint_hows(folder_for(logs), bound)
    return set(OLD_HINT_HOWS if got is None else got)


def check_hint_hows(answer: dict[str, Any]) -> list[str]:
    """The sync answer's `hint_hows`: what an older server takes when it doesn't list them."""
    got = answer.get("hint_hows")
    if not isinstance(got, list):
        return list(OLD_HINT_HOWS)
    return sorted({h for h in got if isinstance(h, str)})


def _pack_of(folder: Path, league: str) -> dict[str, Any] | None:
    got = _read(pack_path(folder, league))
    try:
        return check_pack(got, league)
    except Bad:
        return None


def _seasons_of(folder: Path, league: str) -> dict[str, Any] | None:
    got = _read(seasons_path(folder, league))
    try:
        return check_seasons(got, league)
    except Bad:
        return None


def _drop(folder: Path, leagues: dict[str, dict[str, Any]], league: str) -> None:
    """A league's copies forgotten: its pack and seasons files now, its setups at the next save."""
    leagues.pop(league, None)
    pack_path(folder, league).unlink(missing_ok=True)
    seasons_path(folder, league).unlink(missing_ok=True)


def _drop_seasons(folder: Path, entry: dict[str, Any], league: str) -> bool:
    """A league's seasons part forgotten (its setup and pack stay). True: there was one."""
    had = entry.pop("seasons", None) is not None or seasons_path(folder, league).exists()
    seasons_path(folder, league).unlink(missing_ok=True)
    return had


def _tidy(folder: Path, leagues: dict[str, dict[str, Any]]) -> None:
    """Pack files of leagues no longer kept, seasons files of leagues holding none, and temporary
    files left by a crash, deleted."""
    if not folder.is_dir():
        return
    for p in folder.iterdir():
        if (p.name.endswith(".tmp") or (p.name.endswith(".pack.json") and p.name[:-len(".pack.json")] not in leagues)
                or (p.name.endswith(".seasons.json")
                    and not isinstance(leagues.get(p.name[:-len(".seasons.json")], {}).get("seasons"), dict))):
            p.unlink(missing_ok=True)


def _fresh(v: Any, now: float) -> bool:
    """Known current within AGE_DAYS (`v`: an entry with `checked`)."""
    return isinstance(v, dict) and _number(v.get("checked")) and v["checked"] >= now - AGE_DAYS * 86400


def _age(folder: Path, leagues: dict[str, dict[str, Any]], now: float) -> list[str]:
    """Leagues not known current in AGE_DAYS, dropped (and a seasons part not known current, alone).
    Returns the leagues."""
    old = [k for k, v in leagues.items() if not _fresh(v, now)]
    for k in old:
        _drop(folder, leagues, k)
    for k, v in leagues.items():
        if "seasons" in v and not _fresh(v["seasons"], now):
            _drop_seasons(folder, v, k)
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


def kept_seasons(logs: str | Path, bound: list | tuple, now: float | None = None) -> dict[str, dict[str, Any]]:
    """The seasons parts kept for this pairing: league id -> its part (check_seasons'), each known
    current within AGE_DAYS (its league's too). Not paired with a setup: the one held is read."""
    folder = folder_for(logs)
    now = time.time() if now is None else now
    out = {}
    for league, entry in _setups(folder, bound).items():
        if _fresh(entry, now) and _fresh(entry.get("seasons"), now) and (part := _seasons_of(folder, league)):
            out[league] = part
    return out


def kept_setups(logs: str | Path, bound: list | tuple) -> dict[str, dict[str, Any]]:
    """Every active league with a setup kept for this pairing (revision 1 on), paired or not: league
    id -> {name, revision, setup, next}. The setup is the paired one where there's a pair (`kept`);
    `next`: a newer setup is kept beside it, waiting for its pack."""
    out = {}
    for league, entry in _setups(folder_for(logs), bound).items():
        if entry.get("status") not in (None, "active") or not isinstance(entry.get("setup"), dict):
            continue
        if _int(entry.get("revision")) and entry["revision"] >= 1:
            out[league] = {"name": entry.get("name"), "revision": entry["revision"], "setup": entry["setup"],
                           "next": isinstance(entry.get("next"), dict)}
    return out


def forget(logs: str | Path, wait: float = 60.0) -> None:
    """Delete every kept league (on unpair), after any sync under way has finished. The lock file
    beside the folder stays (another process may be waiting on it). OSError if the folder couldn't
    all be deleted, TimeoutError if a sync held it past `wait`."""
    from .locks import file_lock

    folder = folder_for(logs)
    if not folder.exists():
        return
    with file_lock(lock_path(folder), wait, "a league sync holds"):
        shutil.rmtree(folder, ignore_errors=True)
        if folder.exists():
            raise OSError(f"{folder} is still there (a file in it held open?)")


# ---- the answers ---------------------------------------------------------------------------------------

def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def check_sync(got: Any) -> tuple[bool, dict[str, dict[str, Any]]]:
    """GET /api/sync's answer: (league play, league id -> {name, status, setup_revision, pack_generation,
    seasons_generation})."""
    if not isinstance(got, dict) or not isinstance(got.get("leagues"), list):
        raise Bad("not a sync answer")
    out = {}
    for lg in got["leagues"]:
        if not isinstance(lg, dict) or not isinstance(lg.get("id"), str) or not _int(lg.get("setup_revision")):
            raise Bad("a league in the sync answer isn't whole")
        if not _ID.match(lg["id"]):
            continue   # (not an id this PC can name a file by: never one of the cloud's)
        gen, seasons = lg.get("pack_generation", 0), lg.get("seasons_generation", 0)
        out[lg["id"]] = {"name": lg.get("name") if isinstance(lg.get("name"), str) else None,
                         "status": lg.get("status"), "setup_revision": lg["setup_revision"],
                         "pack_generation": gen if _int(gen) else 0,
                         "seasons_generation": seasons if _int(seasons) else 0}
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


def check_seasons(got: Any, league: str) -> dict[str, Any]:
    """A seasons part of this league in the format this PC reads, every field History reads there and
    of its type (a part that isn't is dropped whole: what's kept stays)."""
    if not isinstance(got, dict) or got.get("v") != SEASONS_FORMAT:
        raise Bad(f"not a seasons part of format {SEASONS_FORMAT}")
    if got.get("league") != league or not _int(got.get("generation")) or not isinstance(got.get("seasons"), list):
        raise Bad("the seasons part isn't this league's, or has no generation or seasons")

    def text(v: Any, null: bool = False) -> bool:
        return isinstance(v, str) or (null and v is None)

    def whole(v: Any, null: bool = True) -> bool:
        return _int(v) or (null and v is None)

    def number(v: Any) -> bool:
        return _number(v) or v is None

    for s in got["seasons"]:
        flights = s.get("flights") if isinstance(s, dict) else None
        if (not isinstance(s, dict) or not _int(s.get("seq")) or not text(s.get("year"), True)
                or not whole(s.get("team_count")) or not isinstance(s.get("teams"), list)
                or not isinstance(s.get("awards", []), list) or not isinstance(s.get("payouts", []), list)
                or not all(text(x) for x in s.get("payouts", []))
                or not (flights is None or (isinstance(flights, dict) and all(text(v) for v in flights.values())))
                or not ("unmatched" not in s or (_int(s["unmatched"]) and s["unmatched"] >= 0))):
            raise Bad("a season in the seasons part isn't whole")
        for t in s["teams"]:
            if (not isinstance(t, dict) or not text(t.get("label")) or not isinstance(t.get("players"), list)
                    or not all(text(p) for p in t["players"]) or not isinstance(t.get("weeks"), list)
                    or not whole(t.get("rank")) or not text(t.get("flight"), True)):
                raise Bad("a team in the seasons part isn't whole")
            for w in t["weeks"]:
                if (not isinstance(w, dict) or any(k not in w for k in ("week", "place", "tied", "course", "format"))
                        or not whole(w["week"]) or not whole(w["place"]) or not isinstance(w["tied"], bool)
                        or not text(w["course"], True) or not text(w["format"], True)):
                    raise Bad("a week in the seasons part isn't whole")
        for a in s.get("awards", []):
            if not isinstance(a, dict) or not text(a.get("kind")) or not text(a.get("player")) or not number(a.get("amount")):
                raise Bad("an award in the seasons part isn't whole")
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


def _error(r: Any) -> str | None:
    """A 403's or 404's error code, when the answer is the cloud's own (JSON with `error`)."""
    if r.status_code not in (403, 404):
        return None
    try:
        got = r.json()
    except ValueError:
        return None
    return got.get("error") if isinstance(got, dict) and isinstance(got.get("error"), str) else None


def _gone(r: Any) -> bool:
    """The cloud's own word that this PC may no longer keep the league: a 403 `not_in_plan` (no league
    play), or a 404 `not_found` (not this tenant's league). Anything else (a 404 `no_pack`: its pack
    isn't built yet; a proxy's or firewall's 403 or 404 page) is a failed call: what's kept stays."""
    if r.status_code not in (403, 404):
        return False
    try:
        got = r.json()
    except ValueError:
        return False
    return isinstance(got, dict) and got.get("error") == ("not_in_plan" if r.status_code == 403 else "not_found")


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
        self.seasons: list[str] = []     # leagues whose seasons part was fetched (a 304 isn't)
        self.dropped: list[str] = []     # leagues forgotten
        self.failed: list[str] = []      # leagues a call failed for (their copies kept)
        self.held: dict[str, float] = {} # leagues whose pack route said 429: its wait (their copies kept)
        self.pairs = 0                   # matching pairs kept after it
        self.settings: int | None = None # the booth settings' revision, when a new one was kept (cloud_settings)
        self.settings_failed: str | None = None   # why the booth settings weren't (the last good copy stays)


def sync(cl: Any, logs: str | Path, asked: set[str] | None = None, now: Callable[[], float] = time.time,
         holds: dict[str, float] | None = None) -> Done:
    """Bring the kept leagues up to date for a paired cloud.Cloud (`cl`), in the profile's `logs`.
    `asked`: the leagues whose pack this run has asked for already (a pack that hasn't moved is asked
    for once a run, with its ETag); the caller's, added to. `holds`: league -> (monotonic) till when its
    pack isn't asked for (the pack route's 429 is per device and league); the caller's, added to.
    Raises Throttled on a 429 from the sync itself, cloud.CloudError for a refused sync (and
    cloud.Unreachable for the network), OSError for kept files that can't be read: what was kept stays."""
    from .locks import file_lock

    folder = folder_for(logs)
    with file_lock(lock_path(folder), LOCK_S, "another league sync holds"):
        return _sync(cl, folder, set() if asked is None else asked, now, {} if holds is None else holds)


def _sync(cl: Any, folder: Path, asked: set[str], now: Callable[[], float], holds: dict[str, float]) -> Done:
    from .cloud import CloudError, NotPaired, PairingChanged, TooOld, Unreachable, _message

    done = Done()
    bound = list(cl.bound)
    try:
        leagues = _setups(folder, bound, strict=True)   # (unreadable: nothing below runs, nothing is saved)
    except OSError:
        _settings_alone(cl, folder.parent, done)   # (the booth settings aren't the leagues' file's)
        raise
    done.dropped += _age(folder, leagues, now())
    hows = _hint_hows(folder, bound)   # (kept as it was unless this sync's answer comes)
    try:
        r = _get(cl, SYNC_PATH)
        if r.status_code != 200:
            raise CloudError(f"RoundLocker Cloud didn't say what this PC's leagues are (HTTP {r.status_code}: "
                             f"{_message(r)})")
        answer = _json(r, "the sync answer")
        play, listed = check_sync(answer)
        hows = check_hint_hows(answer)
        for league in list(leagues):
            lg = listed.get(league)
            if not play or lg is None or lg["status"] != "active" or lg["setup_revision"] < 1:
                _drop(folder, leagues, league)
                done.dropped.append(league)
        for league, lg in listed.items():
            if not play or lg["status"] != "active" or lg["setup_revision"] < 1:
                continue
            try:
                _league(cl, folder, bound, leagues, league, lg, asked, now, done, holds)
            except (NotPaired, PairingChanged, TooOld, Unreachable):
                raise
            except (Bad, CloudError, Throttled) as e:   # (that league's copies kept; the others go on)
                done.failed.append(league)
                log.warning("RoundLocker Cloud: league %s not brought up to date (what's kept stays): %s", league, e)
        _settings(cl, folder.parent, answer.get("settings_revision"), done)
    finally:
        if leagues or folder.exists():   # (no folder made for none)
            _save(folder, bound, leagues, hows)
            _tidy(folder, leagues)
    done.pairs = len(kept(folder.parent, bound, now()))
    return done


def _settings(cl: Any, logs: Path, revision: Any, done: Done) -> None:
    """The booth settings, when the sync's `settings_revision` moved (cloud_settings.update). A failure
    keeps the last good copy, and the leagues' sync stands."""
    from . import cloud_settings
    from .cloud import CloudError, NotPaired, PairingChanged, TooOld, Unreachable

    try:
        done.settings = cloud_settings.update(cl, logs, revision)
    except (NotPaired, PairingChanged, TooOld, Unreachable):
        raise
    except Throttled as e:   # (the settings route's own 429: not the leagues')
        done.settings_failed = f"RoundLocker Cloud: this PC's settings allowance is spent; asking again in {int(e.wait)}s"
        log.warning("%s", done.settings_failed)
    except (Bad, cloud_settings.Bad, CloudError, OSError) as e:
        done.settings_failed = str(e)
        log.warning("RoundLocker Cloud: the booth settings not brought up to date (the last good copy stays): %s", e)


def _settings_alone(cl: Any, logs: Path, done: Done) -> None:
    """The kept leagues can't be read: the sync asked all the same, for the booth settings only."""
    from .cloud import CloudError

    try:
        r = _get(cl, SYNC_PATH)
        if r.status_code == 200 and isinstance(got := _json(r, "the sync answer"), dict):
            _settings(cl, logs, got.get("settings_revision"), done)
    except (Bad, CloudError, Throttled) as e:   # (the leagues' own failure is the one raised)
        log.warning("RoundLocker Cloud: the booth settings not brought up to date: %s", e)


def _newest(entry: dict[str, Any]) -> int:
    nxt = entry.get("next")
    return max(entry.get("revision") or 0, nxt.get("revision") or 0 if isinstance(nxt, dict) else 0)


def _settle(entry: dict[str, Any], pack: dict[str, Any] | None) -> bool:
    """The pair the pack on the disk makes, as setups.json should say it: when it's `next`'s (a sync
    that stopped between writing the pack and the setups that pair it), `next` takes the setup's
    place, with the pack's generation (and no ETag: the next call asks without one). True: it's a pair."""
    if pack is None:
        return False
    if entry.get("revision") == pack["revision"] and isinstance(entry.get("setup"), dict):
        return True
    nxt = entry.get("next")
    if isinstance(nxt, dict) and nxt.get("revision") == pack["revision"] and isinstance(nxt.get("setup"), dict):
        entry.update(revision=nxt["revision"], setup=nxt["setup"], generation=pack["generation"])
        entry.pop("etag", None)
        del entry["next"]
        return True
    return False


def _league(cl: Any, folder: Path, bound: list, leagues: dict[str, dict[str, Any]], league: str,
            lg: dict[str, Any], asked: set[str], now: Callable[[], float], done: Done,
            holds: dict[str, float]) -> None:
    """One league: its setup if it moved, then its pack if it moved (or isn't asked for yet this run)."""
    new = league not in leagues
    entry = leagues.setdefault(league, {"revision": 0, "setup": None})
    entry["name"], entry["status"] = lg["name"], lg["status"]
    try:
        _league_calls(cl, folder, bound, leagues, league, lg, entry, asked, now, done, holds)
    except BaseException:
        if new and not isinstance(entry.get("setup"), dict):   # (its first setup never came: nothing kept)
            leagues.pop(league, None)
        raise
    if leagues.get(league) is entry and isinstance(entry.get("setup"), dict):   # (not forgotten meanwhile)
        _seasons_call(cl, folder, bound, leagues, league, lg, entry, asked, now, done, holds)


def _league_calls(cl: Any, folder: Path, bound: list, leagues: dict[str, dict[str, Any]], league: str,
                  lg: dict[str, Any], entry: dict[str, Any], asked: set[str], now: Callable[[], float],
                  done: Done, holds: dict[str, float]) -> None:
    from .cloud import CloudError, _message

    before = dict(entry)
    paired = _settle(entry, _pack_of(folder, league))
    if entry != before:
        _save(folder, bound, leagues)

    def fetch_setup() -> bool:
        """The league's setup, kept as `next` (or as the setup, before there's a pair). False: the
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
        elif not paired:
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
    if holds.get(league, 0.0) > time.monotonic():   # (its 429's wait: what's kept stands meanwhile)
        return
    etag = entry.get("etag") if paired else None
    try:
        r = _get(cl, f"/api/devices/leagues/{league}/pack", {"If-None-Match": etag} if etag else None)
    except Throttled as e:
        holds[league] = time.monotonic() + e.wait
        done.held[league] = e.wait
        return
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
        log.info("RoundLocker Cloud: league %s's pack (setup revision %s) matches no setup kept here; not kept",
                 league, pack["revision"])
        return
    _write(pack_path(folder, league), pack)   # (before the setups that pair it)
    if match[0] is not entry:   # (the new setup's pair: the two replace the old pair)
        entry.update(revision=match[0]["revision"], setup=match[0]["setup"])
        del entry["next"]
    entry.update(generation=pack["generation"], etag=r.headers.get("ETag"), checked=now())
    _save(folder, bound, leagues)   # (the pair on the disk as soon as it's whole)


def _seasons_call(cl: Any, folder: Path, bound: list, leagues: dict[str, dict[str, Any]], league: str,
                  lg: dict[str, Any], entry: dict[str, Any], asked: set[str], now: Callable[[], float],
                  done: Done, holds: dict[str, float]) -> None:
    """A league's seasons part, when its generation moved (or isn't held), asked for once a run for a
    generation; dropped at a generation of 0."""
    from .cloud import CloudError, _message

    gen, held = lg["seasons_generation"], entry.get("seasons")
    if gen < 1:   # (none, or not both league play and the Booth)
        if _drop_seasons(folder, entry, league):
            _save(folder, bound, leagues)
        return
    have = isinstance(held, dict) and _seasons_of(folder, league) is not None
    if have and held.get("generation") == gen:
        held["checked"] = now()
        return
    hold, once = f"{league}/seasons", f"{league}/seasons@{gen}"
    if holds.get(hold, 0.0) > time.monotonic():   # (its 429's wait: what's held stands meanwhile)
        return
    if once in asked:   # (asked for this run already and it didn't come: the next run asks again)
        return
    etag = held.get("etag") if have else None
    try:
        r = _get(cl, f"/api/devices/leagues/{league}/seasons", {"If-None-Match": etag} if etag else None)
    except Throttled as e:
        holds[hold] = time.monotonic() + e.wait
        done.held[hold] = e.wait
        return
    asked.add(once)
    error = _error(r)
    if error == "not_found" and r.status_code == 404:   # (not this tenant's league: forgotten, as the pack's)
        _drop(folder, leagues, league)
        done.dropped.append(league)
        return
    if error == "not_in_plan" and r.status_code == 403:   # (not both gates: the part goes, the league stays)
        if _drop_seasons(folder, entry, league):
            _save(folder, bound, leagues)
        return
    if error == "no_seasons" and r.status_code == 404:   # (none built yet: what's held stays)
        return
    if r.status_code == 304 and have:
        held["checked"] = now()
        return
    if r.status_code != 200:
        raise CloudError(f"its seasons part wasn't given (HTTP {r.status_code}: {_message(r)})")
    got = _json(r, "the seasons part")
    if isinstance(got, dict) and got.get("v") != SEASONS_FORMAT:   # (a newer format: what's held stays)
        log.info("RoundLocker Cloud: league %s's seasons part is of format %r, which this PC doesn't read; left",
                 league, got.get("v"))
        return
    part = check_seasons(got, league)
    done.seasons.append(league)
    _write(seasons_path(folder, league), part)   # (before the entry that names it)
    entry["seasons"] = {"generation": part["generation"], "etag": r.headers.get("ETag"), "checked": now()}
    _save(folder, bound, leagues)


def held_text(held: dict[str, float]) -> str:
    """Done.held said: "pack allowance for X", "seasons allowance for Y" (a part's key: "<id>/seasons")."""
    packs = [k for k in held if not k.endswith("/seasons")]
    seasons = [k[:-len("/seasons")] for k in held if k.endswith("/seasons")]
    return " and ".join(([f"pack allowance for {', '.join(packs)}"] if packs else [])
                        + ([f"seasons allowance for {', '.join(seasons)}"] if seasons else []))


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
        self.hold = 0.0                   # (monotonic) the sync's own 429: nothing is asked till then
        self.holds: dict[str, float] = {} # league -> (monotonic) its pack route's 429: its pack waits
        self.key: Any = None              # what the last debounced want was for (the setup's names)
        self.stopped = False              # the pairing isn't the booth's any more
        self.said: set[str] = set()       # what went wrong, said once till a sync goes through

    def want(self, why: str, debounce: float = 0.0, key: Any = None) -> None:
        """A sync, and never within GAP_S of the last: one asked sooner waits for it. With `debounce`
        (the setup screen), `debounce` seconds from now and only for a `key` (its names) not asked for
        already: the same names read again change nothing, and other names start the wait again. A
        want without one takes the place of a debounced one still waiting. One under way, or a plain
        one waiting, stands."""
        if self.stopped:
            return
        if debounce:
            if key is not None and key == self.key:
                return
            self.key = key
        task = self.task
        if task is not None and not task.done():
            if getattr(task, "flying", False) or not getattr(task, "debounced", False):
                return
            task.cancel()   # (other names, or a sync wanted now: the wait goes)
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
                    _daemon(lambda: sync(self.cloud(), self.logs, self.asked, holds=self.holds)), CALL_S * 6 + LOCK_S)
            except asyncio.TimeoutError:
                raise cloud.Unreachable("the league sync took too long") from None
            self.said.clear()
            if done.held:
                self._say("held", f"RoundLocker Cloud: this PC's league {held_text(done.held)} is spent; asking "
                                  f"again in {int(max(done.held.values()))}s")
            if done.settings is not None:
                log.info("RoundLocker Cloud: booth settings revision %d kept (%s); the booth takes them up between "
                         "rounds", done.settings, why)
            if done.setups or done.packs or done.seasons or done.dropped:
                log.info("RoundLocker Cloud: leagues brought up to date (%s): %d setup(s), %d pack(s) and %d seasons "
                         "part(s) fetched, %d forgotten; %d league(s) ready", why, len(done.setups), len(done.packs),
                         len(done.seasons), len(done.dropped), done.pairs)
        except asyncio.CancelledError:
            raise
        except Throttled as e:
            self.hold = time.monotonic() + e.wait
            self._say("throttled", str(e))
        except (cloud.NotPaired, cloud.PairingChanged, cloud.TooOld) as e:
            self.stopped = True
            log.warning("RoundLocker Cloud: leagues no longer brought up to date: %s", e)
        except cloud.Unreachable as e:
            self._say("offline", f"RoundLocker Cloud: leagues not brought up to date (the booth goes on with what "
                                 f"it has): {e}")
        except Exception as e:   # noqa: BLE001 - a refusal, a busy lock, an odd answer: what's kept stays
            self._say(type(e).__name__, f"RoundLocker Cloud: leagues not brought up to date (what's kept stays): {e}")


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
            raise cloud.PairingChanged("this PC's RoundLocker Cloud pairing changed; restart RoundLocker to use it")
        return cl

    syncs = Syncs(prof.logs, pass_)
    syncs.want("start")
    return syncs
