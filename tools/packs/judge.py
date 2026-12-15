"""Flags pack items that claim more than their scenario guarantees (a swing fault, the ball's speed, which way
or how far it missed), so they can be dropped or moved to a narrower cell before a pack ships.

A canned line is chosen from the cell alone, so anything it says beyond the cell's brief is a guess that a
real shot can contradict. The judge lists, per item, which kinds of guess it makes (CLAIMS); the results go to
WORK/judge/<cell>.json keyed by the item's lines, so a rerun only judges items it hasn't seen.

    PYTHONPATH=.:scoring/src python -m tools.packs.judge WORK/en-roast --only shot/short/poor
    PYTHONPATH=.:scoring/src python -m tools.packs.judge WORK/en-roast report

Then `severity` reads only the flagged items again and asks whether a typical fitting shot would make each
one sound wrong: drop it, keep it, or (a shot call, picked once the result is known) keep it only for a ball
that finished short of the hole or past it. `apply` writes those verdicts into WORK/text.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from copilot_llm import CopilotLLM, extract_json  # noqa: E402
from matrix import Cell, cells  # noqa: E402

CLAIMS = {
    "swing": "blames or credits a specific swing mechanic (grip, tempo, transition, head, hips, wrists, arms, "
             "rushing, decelerating, peeking, standing up); a general 'good swing' or 'bad swing' is fine",
    "contact": "names the strike (heavy, fat, chunked, thin, bladed, skulled, topped, shanked, toe, heel, flushed, "
               "pure) when the scenario doesn't",
    "short": "says it finished or is short of the target, didn't get there, came up short",
    "long": "says it finished or is past or over the target, ran through, raced by",
    "left": "says it went or finished left",
    "right": "says it went or finished right",
    "shape": "describes the ball's flight: curve, hook, slice, draw, fade, high, low, knuckling, spin",
    "speed": "the putt's or ball's pace: too hot, firm, dying, never had the legs, hit too hard or soft",
    "distance": "how far the shot went or how far is left (a long way, barely moved, miles, a tap-in left)",
    "history": "anything earlier in the round or night, or a result still to come, stated as fact",
    "people": "how the player or anyone else looks or reacts (stunned, smiling, partners enjoying it), as fact",
    "feature": "a course feature or hazard (water, trees, bunker, cart path, flag) the scenario doesn't name",
    "contradicts": "says something the scenario rules out (calls a chip a putt, says it dropped when it missed)",
}
BATCH = 80   # items per call


def key(item: list[dict]) -> str:
    return hashlib.sha256(json.dumps([[x["speaker"], x["voiced"]] for x in item]).encode()).hexdigest()[:16]


SYSTEM = (
    "You review pre-written golf commentary for a golf simulator. Each line is chosen only by its scenario and "
    "reused for any player and any shot that fits it, so it must not state a fact the scenario doesn't "
    "guarantee: the app knows nothing beyond the scenario. Opinions, jokes, needles and exaggerated reactions "
    "are fine; what matters is a stated fact about this shot or round that a real shot fitting the scenario "
    "could contradict. Judge each item against its scenario and list the kinds of unsupported fact it states:\n"
    + "\n".join(f"- {k}: {v}" for k, v in CLAIMS.items())
    + "\n\nOnly a fact the scenario doesn't already give counts: if the scenario says the putt was missed short, "
    "'short' is not a claim. Banter with no factual content, a general 'what a strike' that only praises, and "
    "hypotheticals ('if that's short...') are not claims. Be strict but literal: flag what the words assert."
)


def prompt(cell: Cell, batch: list[tuple[int, list[dict]]]) -> str:
    body = "\n".join(f"{i}. " + " / ".join(f"{'Nigel' if x['speaker'] == 'pbp' else 'Duke'}: {x['voiced']}"
                                          for x in item) for i, item in batch)
    return (f"Scenario ({cell.id}): {cell.brief}\n\nItems:\n{body}\n\n"
            "List only the items that state at least one unsupported fact, with its kinds and a few words on "
            "why; items you leave out count as clean. Set `checked` to how many items you read.")


SCHEMA = {"type": "object", "required": ["checked", "flagged"], "properties": {
    "checked": {"type": "integer"},
    "flagged": {"type": "array", "items": {"type": "object", "required": ["i", "claims", "why"], "properties": {
        "i": {"type": "integer"}, "claims": {"type": "array", "items": {"enum": sorted(CLAIMS)}},
        "why": {"type": "string"}}}}}}


VERDICTS = ("drop", "short", "past")   # an item left out of a severity reply is kept
# Cells whose call is picked once the result is known, so an item can wait for a shot that finished short
# of the hole or past it (Packs.pick's `facts`); anywhere else an item that needs one is dropped.
NEEDS_CELLS = ("shot/",)

SEVERITY = (
    "You review pre-written golf commentary for a golf simulator. Each line is chosen only by its scenario and "
    "reused for every player and every shot that fits it. A first pass flagged these items as maybe stating "
    "more than the scenario guarantees. Decide, for each, whether players watching a typical shot that fits "
    "the scenario would notice the line is wrong.\n\n"
    "Drop it only when it states as fact something specific that plenty of fitting shots clearly contradict:\n"
    "- a named swing or stroke fault the result doesn't imply (decelerated, twitchy wrists, head came up, "
    "quick from the top, squeezed the grip)\n"
    "- a specific strike the scenario doesn't imply (fat, thin, bladed, shanked on a shot the scenario "
    "doesn't call poor)\n"
    "- the ball's or putt's pace where the scenario doesn't imply it (too firm on a lip-out)\n"
    "- which side it went or finished (left, right), or a named shape (hook, slice)\n"
    "- earlier shots, holes or rounds as fact ('at last', 'again', 'all hole', 'nothing else went right')\n"
    "- a concrete visible reaction (a fist pump, a club slam) or a specific course feature or detail the "
    "scenario doesn't name (water, branches, a cart path, no view of the flag)\n"
    "- anything the scenario rules out\n\n"
    "Keep everything else, including: the scenario's own facts, said any way (a season-best drive is the "
    "longest of the season; a lip-out nearly dropped), what its words imply (rough is long grass and makes "
    "the next shot harder; trees block the way; a poor shot was badly struck; a drive that curved hard left "
    "came off a closed face or quick hands), opinions, jokes, hyperbole "
    "('not even in the same postcode'), generic praise or criticism of the swing or strike ('fantastic "
    "swing', 'tidy enough swing', 'lovely contact', 'ugly strike'), loose motion words that pin down no side "
    "or distance (dived, wandered, drifted, trundled, a bit of a wander), hedged or hypothetical talk, "
    "predictions framed as opinion, the obvious next step, and how players in a friendly league tend to "
    "feel (bragging rights, groans). When in doubt, keep.\n\n"
)
SEVERITY_NEEDS = (
    "This call is chosen after the result is known, and the app can tell whether the ball finished short of "
    "the hole or past it, but nothing else about it. If the only problem is that the line assumes one of those "
    "(it came up short of the hole, never got there, left it short; or it ran past the hole, raced by the cup), "
    "answer 'short' or 'past' instead of drop, and it will only be used for such a shot. A line that also "
    "names a strike, the edge of the green or anything else the scenario doesn't give is still a drop.\n"
)


def severity_prompt(cell: Cell, batch: list[tuple[int, list[dict], dict]]) -> str:
    body = "\n".join(f"{i}. " + " / ".join(f"{'Nigel' if x['speaker'] == 'pbp' else 'Duke'}: {x['voiced']}"
                                          for x in item) + f"   [flagged: {f['why']}]" for i, item, f in batch)
    allowed = "drop, short or past" if cell.id.startswith(NEEDS_CELLS) else "drop"
    return (f"Scenario ({cell.id}): {cell.brief}\n\nItems:\n{body}\n\n"
            f"List only the items that aren't kept, each with its verdict ({allowed}); items you leave out are "
            "kept. Set `checked` to how many items you read.")


def severity_schema(cell: Cell) -> dict:
    allowed = list(VERDICTS) if cell.id.startswith(NEEDS_CELLS) else ["drop"]
    return {"type": "object", "required": ["checked", "items"], "properties": {
        "checked": {"type": "integer"},
        "items": {"type": "array", "items": {"type": "object", "required": ["i", "verdict"], "properties": {
            "i": {"type": "integer"}, "verdict": {"enum": allowed}}}}}}


def read(path: Path, cell: Cell) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"cell": cell.id, "digest": cell.digest(), "checked": [], "flagged": {}}
    if data.get("digest") != cell.digest():   # judged against an older brief
        return {"cell": cell.id, "digest": cell.digest(), "checked": [], "flagged": {}}
    return data


def write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def numbered(got: object, asked: set[int], field: str | None = None) -> dict[int, dict]:
    """A reply's entries by item number; ValueError (the batch is retried) unless each names, once, an item
    it was asked about, by a whole number, with `field` a string when given."""
    if not isinstance(got, list) or not all(
            isinstance(x, dict) and type(x.get("i")) is int and (field is None or isinstance(x.get(field), str))
            for x in got):
        raise ValueError("malformed entries")
    out = {x["i"]: x for x in got}
    if len(out) != len(got) or not set(out) <= asked:
        raise ValueError("names items outside the batch, or one twice")
    return out


async def judge(llm, cell: Cell, items: list[list[dict]], path: Path, stats: dict) -> None:
    data = read(path, cell)
    seen = set(data["checked"])
    todo = [(i, item) for i, item in enumerate(items, 1) if key(item) not in seen]
    for start in range(0, len(todo), BATCH):
        batch = todo[start:start + BATCH]
        try:
            r = await llm.complete_json(SYSTEM, prompt(cell, batch), SCHEMA)
            stats["credits"] += r.ai_credits
            stats["premium"] += r.premium_requests
            got = json.loads(extract_json(r.text))
            flagged = numbered(got["flagged"], {i for i, _ in batch})
            if not all(isinstance(f.get("claims"), list) and f["claims"] and set(f["claims"]) <= set(CLAIMS)
                       for f in flagged.values()):
                raise ValueError("a flag without known claims")
        except Exception as e:  # noqa: BLE001 - the batch stays unjudged; a rerun picks it up
            print(f"  {cell.id}: {type(e).__name__}: {str(e)[:120]}", flush=True)
            stats["errors"] += 1
            continue
        if type(got.get("checked")) is not int or got["checked"] != len(batch):
            print(f"  {cell.id}: judge read {got.get('checked')} of {len(batch)}; batch left for a rerun", flush=True)
            stats["errors"] += 1
            continue
        for i, item in batch:
            k = key(item)
            data["checked"].append(k)
            if (f := flagged.get(i)) and (claims := [c for c in f.get("claims", []) if c in CLAIMS]):
                data["flagged"][k] = {"claims": sorted(set(claims)), "why": str(f.get("why", ""))[:200],
                                      "lines": [x["voiced"] for x in item]}
        write(path, data)
    stats["done"] += 1
    print(f"[{stats['done']}/{stats['cells']}] {cell.id}: {len(data['flagged'])}/{len(data['checked'])} flagged",
          flush=True)


def report(work: Path, only: tuple[str, ...]) -> None:
    total, flagged = 0, 0
    by_claim: Counter = Counter()
    verdicts: Counter = Counter()
    rows = []
    for c in cells():
        if only and not c.id.startswith(only):
            continue
        p = work / "judge" / f"{c.file}.json"
        if not p.is_file():
            continue
        d = read(p, c)
        n, f = len(d["checked"]), d["flagged"]
        total, flagged = total + n, flagged + len(f)
        cc = Counter(x for v in f.values() for x in v["claims"])
        by_claim.update(cc)
        vv = Counter(d.get("verdict", {}).values())
        verdicts.update(vv)
        rows.append((c.id, n, len(f), cc, vv))
    print(f"{flagged}/{total} items flagged ({100 * flagged / max(total, 1):.1f}%)")
    print("by claim:", dict(by_claim.most_common()))
    if verdicts:
        print(f"severity: {dict(verdicts)}; dropped {verdicts['drop']}/{total} "
              f"({100 * verdicts['drop'] / max(total, 1):.1f}%)")
    for cid, n, f, cc, vv in sorted(rows, key=lambda r: -(r[4]["drop"] if r[4] else r[2]) / max(r[1], 1)):
        print(f"  {cid:40} {f:4}/{n:<4} {dict(vv) if vv else dict(cc.most_common(4))}")


async def severity(llm, cell: Cell, path: Path, stats: dict) -> None:
    data = read(path, cell)
    data.setdefault("verdict", {})
    done = set(data.setdefault("severity_checked", []))
    todo = [(k, v) for k, v in data["flagged"].items() if k not in done]
    for start in range(0, len(todo), BATCH):
        batch = [(i, [{"speaker": s, "voiced": t} for s, t in zip(speakers(cell, v), v["lines"])], v)
                 for i, (k, v) in enumerate(todo[start:start + BATCH], 1)]
        keys = [k for k, _ in todo[start:start + BATCH]]
        try:
            r = await llm.complete_json(SEVERITY + (SEVERITY_NEEDS if cell.id.startswith(NEEDS_CELLS) else ""),
                                        severity_prompt(cell, batch), severity_schema(cell))
            stats["credits"] += r.ai_credits
            stats["premium"] += r.premium_requests
            got = json.loads(extract_json(r.text))
            said = {i: x["verdict"] for i, x in numbered(got["items"], set(range(1, len(batch) + 1)),
                                                         "verdict").items()}
        except Exception as e:  # noqa: BLE001 - the batch stays unjudged; a rerun picks it up
            print(f"  {cell.id}: {type(e).__name__}: {str(e)[:120]}", flush=True)
            stats["errors"] += 1
            continue
        if type(got.get("checked")) is not int or got["checked"] != len(batch):
            print(f"  {cell.id}: judge read {got.get('checked')} of {len(batch)}; batch left for a rerun", flush=True)
            stats["errors"] += 1
            continue
        if not set(said.values()) <= {*VERDICTS, "keep"}:
            print(f"  {cell.id}: judge answered {set(said.values()) - {*VERDICTS, 'keep'}}; batch left for a rerun",
                  flush=True)
            stats["errors"] += 1
            continue
        allowed = VERDICTS if cell.id.startswith(NEEDS_CELLS) else ("drop",)
        for i, k in enumerate(keys, 1):
            data["severity_checked"].append(k)
            if (v := said.get(i)) in allowed:
                data["verdict"][k] = v
            elif v in VERDICTS:   # (a needs verdict where the call can't wait for one: it goes)
                data["verdict"][k] = "drop"
        write(path, data)
    stats["done"] += 1
    print(f"[{stats['done']}/{stats['cells']}] {cell.id}: {Counter(data['verdict'].values())} of "
          f"{len(data['flagged'])} flagged", flush=True)


def speakers(cell: Cell, flagged: dict) -> tuple[str, ...]:
    return cell.speakers[:len(flagged["lines"])]


def apply(work: Path, only: tuple[str, ...]) -> None:
    """The severity verdicts into the text: drops leave, and a "short" or "past" goes on the item's first line
    as its "needs". Only items the severity pass read are touched, so a rerun is a no-op."""
    from tools.packs.write_text import save

    dropped = tagged = 0
    for c in cells():
        p, j = work / "text" / f"{c.file}.json", work / "judge" / f"{c.file}.json"
        if (only and not c.id.startswith(only)) or not p.is_file() or not j.is_file():
            continue
        text, judged = json.loads(p.read_text(encoding="utf-8")), read(j, c)
        verdict, seen = judged.get("verdict", {}), set(judged.get("severity_checked", []))
        # (a plain keep: passed the first pass unflagged, or the severity pass let it stand)
        plain = seen | (set(judged.get("checked", [])) - set(judged.get("flagged", {})))
        if text.get("digest") != c.digest() or not plain:
            continue
        items, gone = [], 0
        for item in text["items"]:
            v = verdict.get(key(item))
            if v == "drop":
                gone += 1
                continue
            if v in ("short", "past") and item[0].get("needs") != v:
                item = [{**item[0], "needs": v}, *item[1:]]
                tagged += 1
            elif v is None and key(item) in plain and "needs" in item[0]:
                item = [{k: x for k, x in item[0].items() if k != "needs"}, *item[1:]]
            items.append(item)
        dropped += gone
        if items != text["items"]:   # (a cell that lost items isn't run dry: the writer may top it up)
            save(p, c, items, 0 if gone else int(text.get("exhausted") or 0))
    print(f"{work.name}: {dropped} items dropped, {tagged} tagged short or past")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("command", nargs="?", default="judge", choices=("judge", "severity", "apply", "report"))
    ap.add_argument("--model", default="claude-opus-5.5")
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--concurrency", type=lambda v: max(1, int(v)), default=3)
    ap.add_argument("--only", default="", help="comma-separated cell id prefixes, e.g. shot,segment")
    a = ap.parse_args()
    only = tuple(x for x in a.only.split(",") if x)
    if a.command == "report":
        report(a.work, only)
        return
    if a.command == "apply":
        apply(a.work, only)
        return
    (a.work / "judge").mkdir(exist_ok=True)
    if a.command == "severity":
        llm = CopilotLLM(a.model, a.effort)
        picked = [c for c in cells() if (not only or c.id.startswith(only))
                  and (a.work / "judge" / f"{c.file}.json").is_file()]
        stats = {"credits": 0.0, "premium": 0.0, "errors": 0, "done": 0, "cells": len(picked)}
        sem = asyncio.Semaphore(a.concurrency)

        async def sev(c: Cell) -> None:
            async with sem:
                await severity(llm, c, a.work / "judge" / f"{c.file}.json", stats)

        t0 = time.time()
        await asyncio.gather(*(sev(c) for c in picked))
        print(json.dumps({"cells": len(picked), "errors": stats["errors"], "ai_credits": round(stats["credits"], 1),
                          "premium_requests": round(stats["premium"], 2),
                          "minutes": round((time.time() - t0) / 60, 1)}))
        if stats["errors"]:
            raise SystemExit(1)   # (what was judged is saved: rerun for the failed batches)
        return
    todo = []
    for c in cells():
        p = a.work / "text" / f"{c.file}.json"
        if (only and not c.id.startswith(only)) or not p.is_file():
            continue
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("digest") == c.digest():
            todo.append((c, d["items"]))
    llm = CopilotLLM(a.model, a.effort)
    stats = {"credits": 0.0, "premium": 0.0, "errors": 0, "done": 0, "cells": len(todo)}
    sem = asyncio.Semaphore(a.concurrency)

    async def one(c: Cell, items: list[list[dict]]) -> None:
        async with sem:
            await judge(llm, c, items, a.work / "judge" / f"{c.file}.json", stats)

    t0 = time.time()
    await asyncio.gather(*(one(c, items) for c, items in todo))
    print(json.dumps({"cells": len(todo), "errors": stats["errors"], "ai_credits": round(stats["credits"], 1),
                      "premium_requests": round(stats["premium"], 2), "minutes": round((time.time() - t0) / 60, 1)}))
    if stats["errors"]:
        raise SystemExit(1)   # (what was judged is saved: rerun for the failed batches)


if __name__ == "__main__":
    asyncio.run(main())
