"""Downloading the canned-line packs (commentator/canned.py): one zip per personality, from GitHub.

The packs live on their own release of the app's repository, tagged `packs` (never the latest release, so
the app's updater never sees it; tools/packs/publish.py uploads them). Its `packs.json` lists each pack's
file, version, size and SHA-256. A pack is fetched when canned lines are on and it isn't installed, or the
one published is a newer version than the one installed; the download resumes where a stopped one left
off, is checked against its hash and only then replaces the installed zip, which the booth picks up as
it stands (no restart).
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .canned import pack_file, read_manifest
from .updater import REPO

log = logging.getLogger(__name__)

TAG = "packs"
BASE = f"https://github.com/{REPO}/releases/download/{TAG}/"
INDEX = BASE + "packs.json"
FORMAT = 1   # the packs.json (and pack zip) layout this app reads
HEADERS = {"User-Agent": "roundlocker-packs"}


@dataclass
class Remote:
    name: str      # en-roast
    file: str      # the release asset (en-roast-v2.zip)
    version: int
    size: int
    sha256: str

    @property
    def url(self) -> str:
        return BASE + self.file


def index(client=None) -> dict[str, Remote]:
    """The published packs by name. Raises on a network error or an index this app can't read."""
    import httpx

    r = (client or httpx).get(INDEX, headers=HEADERS, timeout=20, follow_redirects=True)
    r.raise_for_status()
    data = r.json()
    if data.get("format") != FORMAT:
        raise ValueError(f"the packs index is format {data.get('format')}; this version of RoundLocker reads "
                         f"{FORMAT} (an update brings the new packs)")
    return {name: Remote(name=name, file=p["file"], version=int(p["version"]), size=int(p["size"]),
                         sha256=str(p["sha256"]).lower())
            for name, p in data["packs"].items()}


def installed_version(folder: Path, persona: str) -> int | None:
    """The version of the pack installed in `folder`, None when there's none (or it can't be read)."""
    path = Path(folder) / pack_file(persona)
    if not path.is_file():
        return None
    man = read_manifest(path)
    try:
        return int(man["version"]) if man else None
    except (KeyError, TypeError, ValueError):
        return None


def wanted(folder: Path, persona: str, client=None) -> Remote | None:
    """The published pack for `persona` if it isn't installed or is newer than the one that is; else None."""
    remote = index(client).get(f"en-{persona}")
    if remote is None:
        raise ValueError(f"no {persona} pack is published")
    have = installed_version(folder, persona)
    return remote if have is None or remote.version > have else None


def fetch(remote: Remote, folder: Path, persona: str, progress: Callable[[int, int], None] | None = None,
          client=None, sleep=time.sleep) -> Path:
    """Download `remote` into `folder` as the persona's pack (resuming a stopped download), check its hash
    and put it in place. `progress(done, total)` is called as bytes arrive (raising stops the download,
    which resumes next time). Returns the installed zip."""
    import httpx

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    part = folder / f"{remote.file}.part"
    for stale in folder.glob(f"en-{persona}-v*.zip.part"):   # (an older version of this pack's)
        if stale != part:
            stale.unlink(missing_ok=True)
    have = part.stat().st_size if part.exists() else 0
    if have > remote.size:
        part.unlink()
        have = 0
    http = client or httpx
    if have < remote.size:
        headers = dict(HEADERS, **({"Range": f"bytes={have}-"} if have else {}))
        with http.stream("GET", remote.url, headers=headers, timeout=60, follow_redirects=True) as r:
            r.raise_for_status()
            if have and r.status_code != 206:   # (the server sent it all again: start over)
                have = 0
            with open(part, "ab" if have else "wb") as fh:
                for chunk in r.iter_bytes(1 << 20):
                    fh.write(chunk)
                    have += len(chunk)
                    if progress:
                        progress(have, remote.size)
    if progress:   # (its last word before the install: one already whole never got a call)
        progress(have, remote.size)
    if _sha256(part) != remote.sha256:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"the downloaded {remote.name} pack doesn't match its published hash; "
                           "it downloads again next time")
    out = folder / pack_file(persona)
    # The booth may have the old zip open for a moment (Windows won't replace an open file): try a while.
    for attempt in range(60):
        try:
            part.replace(out)
            break
        except PermissionError:
            if attempt == 59:
                raise
            sleep(1)
    log.info("Installed the %s pack, version %d", remote.name, remote.version)
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def index_entry(path: Path, file: str | None = None) -> dict:
    """packs.json's entry for a built pack zip (tools/packs/publish.py)."""
    man = read_manifest(path)
    if man is None:
        raise ValueError(f"{path} isn't a pack")
    return {"file": file or path.name, "version": int(man["version"]), "size": path.stat().st_size,
            "sha256": _sha256(path)}


def dumps(entries: dict[str, dict]) -> str:
    return json.dumps({"format": FORMAT, "packs": entries}, indent=1, sort_keys=True)
