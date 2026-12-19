"""A paired booth's settings from RoundLocker Cloud: the ones the website owns (settings_owner's "web":
commentary, the commentators and their voices, the extras), edited on the league's page and kept in
the profile (roundlocker-cloud's docs/dev/booth-settings.md; item 10 of its docs/dev/app-changes.md).

One document per tenant (a venue's every bay runs the same booth), shaped like config.yaml and holding
only what an admin set. **Revision 0 means never saved**: the profile's config.yaml stands as it is.
From revision 1 the website-owned settings are the app's defaults with the document laid over them:
a section field by field (a field's value replaced whole, maps included: `tts.openai_voices`),
`personas` whole. The PC's and the service's settings (screen, source, the models, the voice provider)
stay as the profile's config.yaml has them, whatever the document says. `league_file` is web-owned but
not a booth setting (the cloud's league setup takes its place), and in cloud mode the live stream
(`live.enabled`, `live.with_rounds`) is each bay's own: the profile's config.yaml says whether a bay
streams (the cloud's paid-bay rules still decide whether it may). A key this app doesn't know is
ignored; a document whose values this app can't take, or the booth couldn't run (no commentators, a
voice map left empty: `parse`), isn't kept.

The sync: `GET /api/sync` carries `settings_revision`, so the league sync (cloud_leagues, which reads
it at start, after uploads and on GSPro's course screens) fetches `GET /api/settings` only when the
revision moved from the one kept (`update`). The route has no ETag and no plan gate: without the
plan's `booth_settings` the website can't change the document, and the PCs keep reading the last
saved. Any other answer (a failed call, a 403 or 404 page, an answer that isn't whole, a format this
app doesn't read) keeps the last good copy, and the next sync asks again (a format this app doesn't
read, once a run for that revision). No aging: the last good
copy is the booth's settings until the cloud says otherwise, offline or not.

Kept in the profile's logs as `FILE` (bound to the pairing, as the leagues are; another pairing's
copy is never read), written whole (a temporary file, then renamed over), under the league sync's
lock; deleted on unpair with the cloud's other copies (cloud._forget_cloud_copies), under that lock too.

Applied: as the booth starts (cloud.booth_config lays the kept copy over the profile's config), and
in a running booth between rounds, never mid-round (Engine._take_up_settings, as a round is picked).
The chat is set up as the booth starts (it goes with the stream), so a change to it waits for the
next start; `publish`'s are the cloud's own site's (a paired PC publishes nothing). Self-hosted,
replaying, or a damaged pairing: none of this runs, no file is made, and this module isn't imported.
"""
from __future__ import annotations

import copy
import json
import logging
from functools import cache
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

FILE = "settings.json"             # in the profile's logs
FORMAT = 1                         # settings.json's own shape
DOC_FORMAT = 1                     # GET /api/settings's `format`: another is left (the last good stays)
PATH = "/api/settings"
# Web-owned, but not the document's here: the cloud's league setup takes the league file's place, and
# in cloud mode the live stream is each bay's own (the profile's config.yaml; the owner's default,
# 2026-11-28: the cloud's paid-bay rules still decide whether a bay may stream).
EXCLUDED = frozenset({"league_file", "live"})
# Not taken up by a running booth: the chat is set up as the booth starts, with the stream (a change
# waits for the next start), and `publish` is the cloud's own site's (a paired PC publishes nothing).
AT_START = frozenset({"chat", "publish"})
VOICE_MAPS = ("voices", "openai_voices", "google_voices", "azure_voices")   # each speaker's voice, per provider
_LEFT: set[tuple] = set()   # (pairing, revision) whose document is of a format this app doesn't read: once a run

# What booth_config laid over the config it built, for the engine to tell later documents from it:
# (revision, values) or None (none kept: config.yaml's own).
started: tuple[int, dict[str, Any]] | None = None


class Bad(ValueError):
    """A document that isn't whole, or that this app can't take: not kept (the last good copy stays)."""


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def path_for(logs: str | Path) -> Path:
    return Path(logs) / FILE


@cache
def web_fields() -> dict[str, frozenset[str] | None]:
    """Each section the website sets: its website-owned fields, or None where it's set whole
    (`personas`). As roundlocker-cloud's settingsdoc.editable works it out from the pinned contract."""
    from pydantic import BaseModel

    from .config import Config
    from .settings_owner import SECTIONS, owner

    out: dict[str, frozenset[str] | None] = {}
    for name, info in Config.model_fields.items():
        if name in EXCLUDED or name not in SECTIONS:
            continue
        default = info.get_default(call_default_factory=True)
        if isinstance(default, BaseModel):
            mine = frozenset(f for f in type(default).model_fields if owner(f"{name}.{f}") == "web")
            if mine:
                out[name] = mine
        elif owner(name) == "web":
            out[name] = None
    return out


def owned(keys: tuple[str, ...] | list[str]) -> bool:
    """A config path (("commentary", "language"), ("personas", "pbp", "name")) the document sets."""
    fields = web_fields()
    if not keys or keys[0] not in fields:
        return False
    return fields[keys[0]] is None or (len(keys) > 1 and keys[1] in fields[keys[0]])


def parse(settings: Any) -> Any:
    """The app's defaults with the document laid over them (a Config); only the website-owned
    settings of it mean anything. Unknown keys are ignored; a value this app can't take raises Bad."""
    from pydantic import ValidationError

    from .config import Config

    if not isinstance(settings, dict):
        raise Bad("the settings aren't a map")
    known: dict[str, Any] = {}
    for section, fields in web_fields().items():
        if section not in settings:
            continue
        part = settings[section]
        if fields is None:
            known[section] = part
        elif isinstance(part, dict):
            known[section] = {k: v for k, v in part.items() if k in fields}
        else:
            raise Bad(f"the settings' {section} isn't a map")
    try:
        cfg = Config.model_validate(known)
    except ValidationError as e:
        raise Bad(f"the settings don't fit this app: {e.error_count()} problem(s), first "
                  f"{'.'.join(map(str, e.errors()[0]['loc']))}: {e.errors()[0]['msg']}") from None
    # (ones the booth couldn't run: nobody to speak, or a provider with no voice for anyone)
    if not cfg.personas:
        raise Bad("the settings have no commentators (personas)")
    if empty := [m for m in VOICE_MAPS if not getattr(cfg.tts, m)]:
        raise Bad(f"the settings leave a voice map empty: tts.{', tts.'.join(empty)}")
    return cfg


def values(cfg: Any, skip: frozenset[str] = frozenset()) -> dict[str, Any]:
    """`cfg`'s website-owned settings, by dotted path ("personas", "tts.openai_voices"), less the
    sections in `skip`."""
    out: dict[str, Any] = {}
    for section, fields in web_fields().items():
        if section in skip:
            continue
        if fields is None:
            out[section] = getattr(cfg, section)
        else:
            part = getattr(cfg, section)
            out.update((f"{section}.{f}", getattr(part, f)) for f in sorted(fields))
    return out


def apply(cfg: Any, new: dict[str, Any]) -> None:
    """Set `cfg`'s settings to `new` (values'), in place: each section object stays the one every part
    of the booth holds (the voice reads cfg.tts as it speaks), with its fields set."""
    for path, value in new.items():
        section, _, name = path.partition(".")
        if name:
            setattr(getattr(cfg, section), name, copy.deepcopy(value))
        else:
            setattr(cfg, section, copy.deepcopy(value))


def kept(logs: str | Path, bound: list | tuple) -> dict[str, Any] | None:
    """The last good document kept for this pairing, {revision, settings}; None if there's none (or it
    isn't whole, or isn't this pairing's)."""
    try:
        got = json.loads(path_for(logs).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(got, dict) or got.get("v") != FORMAT or got.get("bound") != list(bound)
            or not _int(got.get("revision")) or got["revision"] < 1 or not isinstance(got.get("settings"), dict)):
        return None
    return {"revision": got["revision"], "settings": got["settings"]}


def lay(cfg: Any, prof: Any) -> dict[str, Any] | None:
    """As a paired booth's config is made (cloud.booth_config): the kept document laid over `cfg`'s
    website-owned settings, in place. Returns the document's settings, or None when there's none to
    lay (none kept, or one this app can't take: config.yaml's own stand)."""
    global started
    started = None
    doc = kept(prof.logs, prof.bound)
    if doc is None:
        return None
    try:
        web = values(parse(doc["settings"]))
    except Exception as e:   # noqa: BLE001 - (a newer app's settings, say, kept by an older one)
        log.warning("RoundLocker Cloud: the booth settings kept (revision %s) can't be used, so config.yaml's "
                    "stand: %s", doc["revision"], e)
        return None
    apply(cfg, web)
    started = (doc["revision"], web)
    return doc["settings"]


def forget(logs: str | Path, wait: float = 60.0) -> bool:
    """Delete the kept document (on unpair), after any sync under way has finished (the league sync's
    lock). True: there was one. OSError if it couldn't be, TimeoutError if a sync held it past `wait`."""
    from .cloud_leagues import folder_for, lock_path
    from .locks import file_lock

    path = path_for(logs)
    if not path.exists():
        return False
    with file_lock(lock_path(folder_for(logs)), wait, "a league sync holds"):
        path.unlink(missing_ok=True)
    return True


# ---- the sync ------------------------------------------------------------------------------------------

def check(got: Any) -> dict[str, Any]:
    """GET /api/settings's answer: {revision, settings}."""
    if not isinstance(got, dict) or not _int(got.get("revision")) or not isinstance(got.get("settings"), dict):
        raise Bad("the settings answer isn't whole")
    return {"revision": got["revision"], "settings": got["settings"]}


def update(cl: Any, logs: str | Path, revision: Any) -> int | None:
    """In a league sync (under its lock): the document fetched when the sync's `settings_revision`
    moved from the one kept, and kept if it's good. Returns the revision now kept when it changed,
    else None. A failed call raises (cloud.CloudError, Bad, cloud_leagues.Bad or Throttled): the last good
    copy stays, and the next sync asks again."""
    from .cloud import CloudError, _message
    from .cloud_leagues import _get, _json, _write

    if not _int(revision) or revision < 1:   # (never saved: config.yaml stands)
        return None
    bound = list(cl.bound)
    have = kept(logs, bound)
    if (have is not None and have["revision"] == revision) or (tuple(bound), revision) in _LEFT:
        return None
    r = _get(cl, PATH)
    if r.status_code != 200:
        raise CloudError(f"the booth settings weren't given (HTTP {r.status_code}: {_message(r)})")
    got = _json(r, "the settings answer")
    if isinstance(got, dict) and got.get("format", DOC_FORMAT) != DOC_FORMAT:
        log.info("RoundLocker Cloud: the booth settings are of format %r, which this PC doesn't read; the last "
                 "good copy stays", got.get("format"))
        _LEFT.add((tuple(bound), revision))
        return None
    doc = check(got)
    if doc["revision"] < 1 or (have is not None and doc["revision"] == have["revision"]):
        return None
    parse(doc["settings"])   # (one this app can't take isn't kept)
    _write(path_for(logs), {"v": FORMAT, "bound": bound, **doc})
    return doc["revision"]
