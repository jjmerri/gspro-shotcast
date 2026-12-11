"""Reads the booth's own .env file into this process's environment only.

Keeps the API key scoped to the booth instead of a user-wide environment variable every
program on the machine can see. Values here override anything set system-wide.
"""

import os
from pathlib import Path

# The .env beside the code (a checkout's or a ZIP's own): one of the two the booth loads, the other
# being the one beside config.yaml. Only the tests move it (tests.cloud_isolation), so none reads
# this machine's keys.
CODE_ENV = Path(__file__).resolve().parents[1] / ".env"


# The environment as the system set it, before any .env (this is imported just before the first load),
# and every name a .env has set since: what reload_env puts back when a key leaves the file.
_SYSTEM = dict(os.environ)
_from_files: set[str] = set()


def beside_config(config) -> Path:
    """The .env a booth with this config.yaml loads (after the code's): the one beside the file it
    points at, if it's a link."""
    return Path(config).resolve().parent / ".env"


def read_env(path: Path) -> list[tuple[str, str]]:
    """The KEY=value pairs load_env would set, in order. # comments and blank lines are skipped."""
    if not path.is_file():
        return []
    pairs = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if os.name == "nt":   # (Windows' environment names aren't case-sensitive: as it'd hand them back)
            key = key.upper()
        if key and value:
            pairs.append((key, value))
    return pairs


def load_env(path: Path) -> list[str]:
    """Returns the names it set. Lines are KEY=value; # comments and blank lines are skipped."""
    names = []
    for key, value in read_env(path):
        os.environ[key] = value
        _from_files.add(key)
        names.append(key)
    return names


def set_from_file(key: str, value: str) -> None:
    """A value just saved to a .env, set here as loading it would (and taken back out with it later)."""
    if value:
        os.environ[key] = value
    else:
        os.environ.pop(key, None)
    _from_files.add(key)


def without_files(env: dict[str, str]) -> dict[str, str]:
    """`env` with what the .env files set taken back out (each name to the system's value, or away),
    for a child process that loads them itself and so must not inherit a key since taken out of them."""
    env = dict(env)
    for key in _from_files:
        if key in _SYSTEM:
            env[key] = _SYSTEM[key]
        else:
            env.pop(key, None)
    return env


def reload_env(paths, also=()) -> None:
    """The environment as loading `paths` (later wins) into a fresh process would leave it, for a long-
    running one (the tray) after the files changed: a key gone from them goes back to the system's value,
    or away. `also`: names set here some other way (a Settings save) that the files now decide too."""
    values: dict[str, str] = {}
    for path in paths:
        values.update(read_env(Path(path)))
    for key in (_from_files | set(also)) - values.keys():
        if key in _SYSTEM:
            os.environ[key] = _SYSTEM[key]
        else:
            os.environ.pop(key, None)
    for key, value in values.items():
        os.environ[key] = value
        _from_files.add(key)
