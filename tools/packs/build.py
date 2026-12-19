"""Package a rendered pack for download: one zip per personality, holding every line type.

    python build.py WORK OUT --pack en-roast --version 2

Takes every item whose lines all rendered ok (render.py markers, current text and voice settings), evens out
loudness, encodes Opus in Ogg, and writes OUT/<pack>.zip holding manifest.json and audio/. Give each build
you publish a higher --version than the last (publish.py checks): the app downloads a pack again when the
published version is newer than the one it has. An item
with any failed or missing line is left out whole; the summary lists cells that ended up thin, and cells of a
shipped line type that have no text at all.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import zipfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from matrix import cells  # noqa: E402
from render import ENGINE, current, jobs, settings, stale as stale_cells, texts as read_texts  # noqa: E402

TARGET_DB, PEAK = -20.0, 10 ** (-1.0 / 20)


def level(audio: np.ndarray) -> np.ndarray:
    """Speech at TARGET_DB RMS (measured over its louder half, so pauses don't count), peaks under -1 dBFS."""
    frames = audio[: len(audio) // 240 * 240].reshape(-1, 240) if len(audio) >= 240 else audio.reshape(1, -1)
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    loud = rms[rms >= np.median(rms)]
    now = float(np.sqrt(np.mean(loud ** 2))) if loud.size else 0.0
    if now <= 1e-6:
        return audio
    out = audio * (10 ** (TARGET_DB / 20) / now)
    peak = float(np.max(np.abs(out)))
    return out * (PEAK / peak) if peak > PEAK else out


def build(work: Path, out: Path, pack: str, version: int, thin: int = 30) -> dict:
    import soundfile as sf

    meta = {c.file: c for c in cells()}
    sets = settings(work)
    texts = read_texts(work)  # one read of each file, for its jobs, its digest check and its manifest lines
    by_item: dict[tuple[str, int], list] = {}
    for j in jobs(work, texts):
        by_item.setdefault((j.key.split("/")[0], j.item), []).append(j)
    if not texts:
        raise SystemExit(f"no text in {work / 'text'}; nothing built and no existing zip touched")
    # Text written for an older version of its scenario (brief or placeholders since changed) is left out.
    stale = stale_cells(texts)
    z: zipfile.ZipFile | None = None
    tmp = out / f"{pack}.zip.tmp"
    manifest = {"pack": pack, "version": version, "engine": ENGINE, "types": {}}
    kept: dict[str, int] = {}
    written: set[str] = set()
    out.mkdir(parents=True, exist_ok=True)
    try:
        for (cell, i), lines in sorted(by_item.items()):
            marks = [current(work, j, sets) for j in lines]
            if not all(m and m.get("status") == "ok" for m in marks):
                continue
            c = meta.get(cell)
            if c is None or cell in stale:
                continue
            if z is None:
                z = zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED)
            cells_of = manifest["types"].setdefault(c.kind, {"cells": {}})["cells"]
            entry = cells_of.setdefault(c.id, {"slots": list(c.slots), "items": []})
            item = []
            for j, m, src in zip(lines, marks, texts[cell]["items"][i]):
                name = f"audio/{j.key}.ogg"
                if name not in written:  # the same line in two items is one clip
                    audio, sr = sf.read(work / "audio" / f"{j.key}.wav", dtype="float32")
                    buf = io.BytesIO()
                    sf.write(buf, level(audio), sr, format="OGG", subtype="OPUS")
                    z.writestr(name, buf.getvalue())
                    written.add(name)
                item.append({"speaker": j.speaker, "text": src["text"], "voiced": src["voiced"], "audio": name,
                             "seconds": m["seconds"]})
                if src.get("needs"):   # (Packs.pick's reach: only for a shot that finished there)
                    item[-1]["needs"] = src["needs"]
            entry["items"].append(item)
            kept[c.id] = kept.get(c.id, 0) + 1
        if z is None:
            raise SystemExit("no item has every line rendered ok; nothing built and no existing zip touched"
                             + (f"; stale text, rewrite first: {', '.join(stale)}" if stale else ""))
        z.writestr("manifest.json", json.dumps(manifest, indent=1))
        z.close()
        tmp.replace(out / f"{pack}.zip")
    finally:
        if z is not None and z.fp is not None:   # (stopped part way: no half-written zip left behind)
            z.close()
            tmp.unlink(missing_ok=True)
    types = manifest["types"]
    return {"zip": f"{pack}.zip", "version": version, "types": sorted(types), "items": sum(kept.values()),
            "stale": stale,
            "thin": {c.id: kept.get(c.id, 0) for c in cells() if c.file in texts and kept.get(c.id, 0) < thin},
            # a cell the writer never saved (interrupted, or no reply parsed), in a line type this pack ships
            "missing": sorted(c.id for c in cells() if c.kind in types and c.file not in texts)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--pack", required=True, help="e.g. en-roast")
    ap.add_argument("--version", type=int, required=True, help="higher than the last one published")
    a = ap.parse_args()
    print(json.dumps(build(a.work, a.out, a.pack, a.version), indent=1))


if __name__ == "__main__":
    main()
