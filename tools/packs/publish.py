"""Publish built packs (build.py) for the app to download: the `packs` release of the app's repository.

    python publish.py OUT/en-broadcast.zip OUT/en-roast.zip OUT/en-adult.zip            # what it would do
    python publish.py OUT/en-broadcast.zip OUT/en-roast.zip OUT/en-adult.zip --upload   # do it (gh, logged in)

Each pack goes up as <pack>-v<version>.zip, then packs.json (commentator/pack_download.py reads it) is
replaced to point at it, and only then is the pack's older file deleted, so an app reading the index never
finds its file gone mid-publish (one already downloading the old file starts over on the new). The index
it replaces is kept beside the first zip as packs.previous.json. Run one publish at a time. A pack must
have a higher version than the one published. The release is made if it isn't there, never as the latest
(the app's updater reads the latest release for its installer).
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from commentator.canned import read_manifest  # noqa: E402
from commentator.pack_download import FORMAT, TAG, dumps, index_entry  # noqa: E402
from commentator.updater import REPO  # noqa: E402


def _gh(*args: str, run=subprocess.run, check: bool = True) -> subprocess.CompletedProcess:
    return run(["gh", *args, "--repo", REPO], capture_output=True, text=True, check=check)


def published(run=subprocess.run) -> tuple[bool, dict, list[str]]:
    """(whether the release exists, its packs.json's packs, its asset names)."""
    view = _gh("release", "view", TAG, "--json", "assets", run=run, check=False)
    if view.returncode != 0:
        return False, {}, []
    assets = [a["name"] for a in json.loads(view.stdout)["assets"]]
    if "packs.json" not in assets:
        if any(a.endswith(".zip") for a in assets):
            raise SystemExit("the packs release has pack files but no packs.json: put back the last index "
                             "(packs.previous.json from the last publish) before publishing")
        return True, {}, assets
    got = _gh("release", "download", TAG, "--pattern", "packs.json", "--output", "-", run=run)
    data = json.loads(got.stdout)
    if data.get("format") != FORMAT:
        raise SystemExit(f"the published packs.json is format {data.get('format')}, this tool writes {FORMAT}")
    return True, data["packs"], assets


def plan(zips: list[Path], packs: dict) -> dict[str, dict]:
    """The new index entries by pack name, refusing a pack no newer than the one published."""
    out = {}
    for path in zips:
        man = read_manifest(path)
        if man is None or not isinstance(man.get("pack"), str) or not isinstance(man.get("version"), int):
            raise SystemExit(f"{path} isn't a pack built by build.py")
        name, version = man["pack"], man["version"]
        if path.name != f"{name}.zip":
            raise SystemExit(f"{path} holds the {name} pack: name it {name}.zip")
        if name in out:
            raise SystemExit(f"{name} is given twice")
        if name in packs and version <= int(packs[name]["version"]):
            raise SystemExit(f"{name} is version {version}; version {packs[name]['version']} is published: "
                             "build it with a higher --version")
        out[name] = index_entry(path, f"{name}-v{version}.zip")
    return out


def publish(zips: list[Path], upload: bool, run=subprocess.run) -> dict:
    exists, packs, assets = published(run)
    new = plan(zips, packs)
    index = {**packs, **new}
    old = sorted({packs[n]["file"] for n in new if n in packs} - {e["file"] for e in new.values()})
    steps = {"create release": not exists, "upload": [e["file"] for e in new.values()],
             "index": json.loads(dumps(index)), "delete": old}
    if not upload:
        return steps
    (zips[0].parent / "packs.previous.json").write_text(dumps(packs), encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        if not exists:
            _gh("release", "create", TAG, "--title", "Canned-line packs", "--latest=false", "--notes",
                "The canned-line packs RoundLocker downloads (Settings > Canned lines). Not an app release.", run=run)
        if "packs.json" not in assets:   # an empty index first: a publish stopped before its own leaves one
            (Path(tmp) / "packs.json").write_text(dumps({}), encoding="utf-8")
            _gh("release", "upload", TAG, str(Path(tmp) / "packs.json"), "--clobber", run=run)
        for path in zips:
            entry = new[read_manifest(path)["pack"]]
            staged = Path(tmp) / entry["file"]
            shutil.copyfile(path, staged)
            _gh("release", "upload", TAG, str(staged), "--clobber", run=run)
            staged.unlink()
        (Path(tmp) / "packs.json").write_text(dumps(index), encoding="utf-8")
        _gh("release", "upload", TAG, str(Path(tmp) / "packs.json"), "--clobber", run=run)
    for name in old:
        if name in assets:
            _gh("release", "delete-asset", TAG, name, "--yes", run=run)
    return steps


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("zips", type=Path, nargs="+")
    ap.add_argument("--upload", action="store_true", help="publish (without it, only shows what it would do)")
    a = ap.parse_args()
    print(json.dumps(publish(a.zips, a.upload), indent=1))


if __name__ == "__main__":
    main()
