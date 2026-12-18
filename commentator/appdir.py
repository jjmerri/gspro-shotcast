"""The app's own folder under a base (%LOCALAPPDATA%, ~/Library/Application Support...) and its
environment variables, across the rename from Shotcast to RoundLocker.

The folder was <base>/Shotcast; it's <base>/RoundLocker now. `folder` only says which one to use (the
new one once it's there, else the old one while it's still there, else the new one), so nothing that
merely reads moves anything. `migrate` is the one move, done by the tray as it starts, once it's sure
it's the only one running: a rename of the whole folder in one step, never a copy. If the rename
can't happen (a file in it still open, on Windows), the old folder keeps being used and the move is
tried again at the next start, so nothing is ever split between the two or lost.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

log = logging.getLogger(__name__)

NAME = "RoundLocker"
OLD_NAME = "Shotcast"
ENV_PREFIX, OLD_ENV_PREFIX = "ROUNDLOCKER_", "SHOTCAST_"
MOVED_MARK = ".moved-from-shotcast"   # in the new folder from the move till the paths into the old one are all fixed
notes: list[str] = []   # what `migrate` did, for the tray's log once it has one


def _used(folder: Path) -> tuple[bool, bool, bool]:
    """What a folder has in it of the app's: its cloud pairing, its season, its settings (not just a
    stray file)."""
    return ((folder / "cloud" / "device.json").exists(), (folder / "logs" / "season.db").exists(),
            (folder / "config.yaml").exists())


def folder(base: str | Path) -> Path:
    base = Path(base)
    new, old = base / NAME, base / OLD_NAME
    if old.is_dir() and (not new.exists() or _used(old) > _used(new)):
        return old   # (with both there, a pairing first, then a season, then settings: see migrate)
    return new


def migrate(base: str | Path) -> tuple[Path, Path] | None:
    """Move <base>/Shotcast to <base>/RoundLocker (an empty RoundLocker folder is taken as not there).
    Returns (old, new) when it moved; None when there was nothing to move or it couldn't be moved."""
    base = Path(base)
    new, old = base / NAME, base / OLD_NAME
    if not old.is_dir() or old.is_symlink():
        return None
    if new.exists():
        try:
            new.rmdir()   # (only an empty one)
        except OSError:
            used = folder(base)
            notes.append(f"Both {old} and {new} have files in them: using {used}, and leaving both as they are")
            return None
    try:   # (marked before it moves, so it moves marked: tray.migrate repoints paths into it till done)
        (old / MOVED_MARK).write_text(str(old), encoding="utf-8")
        os.rename(old, new)
    except OSError as e:
        notes.append(f"Couldn't move {old} to {new} ({e}); still using {old}, and trying again next start")
        try:
            (old / MOVED_MARK).unlink(missing_ok=True)
        except OSError:
            pass
        return None
    notes.append(f"Moved {old} to {new}")
    return old, new


def follow(path: str | Path, base: str | Path) -> Path:
    """`path` (a --home), or where it's gone if it was inside <base>/Shotcast and that's been moved:
    so a shortcut or script still giving the old place opens the moved folder, not a new empty one."""
    path, base = Path(path), Path(base)
    old, new = base / OLD_NAME, base / NAME
    try:
        rest = path.resolve().relative_to(old.resolve())
    except ValueError:
        return path
    if not (new / rest).exists():
        return path
    if path.exists() and ((path / "config.yaml").exists() or not (new / rest / "config.yaml").exists()):
        return path   # (one made again since, by a path still into it, has no config.yaml: that's followed)
    return new / rest


def unmoved(text: str, config: Path) -> str:
    """A config file's `text` with paths into a moved folder whose own paths aren't all repointed yet
    (MOVED_MARK in it: config.yaml couldn't be saved, say) pointed at the new one as it's read, so
    nothing writes into the old place meanwhile (a season database begun afresh there, say)."""
    config = Path(config).resolve()
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    for new in dict.fromkeys([*config.parents, local / NAME]):
        if new.name == NAME and (new / MOVED_MARK).exists():
            text = repoint(text, new.parent / OLD_NAME, new)
    return text


def env(name: str, default: str | None = None) -> str | None:
    """ROUNDLOCKER_<name>, else the old SHOTCAST_<name>, else `default`."""
    for prefix in (ENV_PREFIX, OLD_ENV_PREFIX):
        if (value := os.environ.get(prefix + name)) is not None:
            return value
    return default


def repoint(text: str, old: Path, new: Path) -> str:
    """`text` (a config file, a command line) with paths into the old folder pointed at the new one:
    written with backslashes, doubled backslashes (a quoted YAML string), forward slashes or a mix of
    them, each written as the new one with the separator in front of the folder's name. The folder's
    name must end there: at a separator, a quote, or the line's end or comment (not a space, which a
    sibling folder's name can go on with: "Shotcast Archive")."""
    parts = str(old).replace("\\", "/").split("/")
    sep = r"(?:\\\\|\\|/)"
    # (an apostrophe may be doubled: a YAML single-quoted string's, O''Brien)
    pattern = sep.join(re.escape(p).replace("'", "''?") for p in parts) + r"(?=[\\/'\"]|[ \t]*(?:#|$))"

    def moved(m: re.Match) -> str:
        before = m.group(0)[:-len(parts[-1])]   # (the last part is the folder's own name: no apostrophe)
        spelt = next(s for s in ("\\\\", "\\", "/") if before.endswith(s))
        out = str(new).replace("\\", "/").replace("/", spelt)
        return out.replace("'", "''") if "''" in m.group(0) else out

    return re.sub(pattern, moved, text, flags=re.IGNORECASE | re.MULTILINE)
