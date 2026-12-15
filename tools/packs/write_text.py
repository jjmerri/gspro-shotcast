"""Write a pack's lines: every cell of the matrix, PER_CELL items each, checked and topped up until full.

    PYTHONPATH=.:scoring/src python -m tools.packs.write_text WORK_DIR [--per-cell N] [--model claude-opus-5.5]

Each cell is saved to WORK_DIR/text/<cell>.json as soon as a batch is checked, so a stopped run picks up
where it left off; a cell that's already full is skipped. By default requests go through the Copilot CLI
(`copilot -p`) and bill the Copilot plan; --provider claude-code uses Claude Code's claude.ai login, and
openai/anthropic use API keys from the environment or --env.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

from commentator.config import LLMConfig
from commentator.dotenv import load_env
from commentator.llm import build_llm
from commentator.prompts import BOOTH_TONES, TONE_EXAMPLES, TONE_REMINDER

from .copilot_llm import ClaudeCodeLLM, CopilotLLM, extract_json
from .matrix import COLOR, PBP, Cell, cells, target
from .qa import SLOT, cell_problem, is_repeat, line_problem, tidy

PRICES = {"gpt-6.2-sol": (2.0, 10.0), "gpt-6-luna": (0.10, 0.50), "claude-opus-5-5": (4.0, 20.0),
          "claude-fable-5-2": (8.0, 40.0), "gpt-6.3-astra": (8.0, 40.0)}
# A persona is the booth's tone sentence and its register examples (the model copies the examples far more
# than it follows the sentence). Broadcast and roast are the app's own tones; adult is pack-only for now.
PERSONAS = {
    **{t: (BOOTH_TONES[t], TONE_EXAMPLES[t]) for t in BOOTH_TONES},
    "adult": ("The players are friends and this is the late-night, adults-only booth: swearing is welcome when "
              "it lands (for punch, not in every line), with crude bar-room humour and no filter on how bad a "
              "shot was. Keep it about the golf: never a slur, never a person's body, looks, family, sexuality "
              "or identity, and nothing sexual.",
              ("Alex absolutely leathers that one. Two hundred and seventy-one in the air, hell of a swing.",
               "Three weeks of bragging at the range, and damn it, Alex finally earned it.",
               "Oh, for fuck's sake. That's hooked from the second it left the face, and it's wet.",
               "Ninety-six yards, straight in the drink. Somebody get Alex an actual drink.")),
}
# Said last, where the model weighs it most; without it the restraint rules win and the booth goes polite.
REMINDERS = {**TONE_REMINDER, "adult": "\n\nAbove all, this is the adults-only booth: both commentators talk "
             "like mates at the bar after a few, and a tame line is a wasted line."}
SLOT_NOTES = {
    "name": "{name} (the player's first name; the voiced form says it without the name)",
    "feet": "{feet} (the putt's length in words, e.g. 'twelve feet'; the voiced form leaves the length out)",
    "course": "{course} (the course's name; the voiced form says 'this course' or leaves it out)",
}


def system_prompt(persona: str) -> str:
    tone, examples = PERSONAS[persona]
    return (
        "You write lines for a TV-style golf broadcast booth that calls an indoor simulator golf league on GSPro. "
        + tone + "\n\nThe commentators:\n"
        f'- "{PBP}" is Nigel: calm, polished British play-by-play.\n'
        f'- "{COLOR}" is Duke: opinionated American colour analyst; warm, quick wit and real enthusiasm, '
        "playful with the needle, clearly having fun.\n\n"
        "Register to match (never copy the wording):\n" + "\n".join(f"- {x}" for x in examples)
        + "\n\nThese lines are pre-written and reused across many rounds for any player, so:\n"
        "- Every item in a list must be clearly different from the others: its angle, its wording, its opening "
        "words and its sentence shape. No formula, no stock phrase used twice. Vary the energy too, from dry "
        "understatement to real excitement, as the moment allows.\n"
        "- Sound like real TV golf commentators: plain, concrete golf talk. The humour comes from the golf (the "
        "miss, the lie, the card, the nerves, the bragging rights), never from clever abstractions, extended "
        "metaphors, or jokes about the booth, the walls or the screen. Short and natural beats clever.\n"
        "- Never invent a fact: no number of yards or strokes, no club, no course or hole name, no real pro, no "
        "hazard you aren't told about, no score total, nothing that happened earlier in the round.\n"
        "- Every line must hold for every shot that fits the scenario, so say only what it tells you. Unless it "
        "says so: no swing or stroke fault (no wrists, head, grip, tempo, deceleration, 'pulled it'), no strike "
        "(fat, thin, bladed), no pace (too firm, died), no side (left, right), no short or long, no curve or "
        "flight, no reactions you can't see, and nothing about before ('again', 'at last', 'this time'). Judge "
        "the result instead: opinion, a joke, the card, what's next.\n"
        "- Never use he, she, him, his or her: you don't know the player's pronouns. Say the name (where a "
        "placeholder is allowed), 'they', or phrase it around the player.\n"
        "- Spoken English: no digits (write numbers as words), no emojis, symbols, stage directions or quotes.\n"
        "- Nigel and Duke may use each other's names in at most one item in five, never at the start of a line.\n"
        "- In an exchange, each line answers the one before it; the two voices react to each other.\n"
        "- Each line has two forms. \"text\" may use the placeholders the request allows, in about a third of "
        "items and at most once each per line. \"voiced\" is the same line said with no placeholder at all, "
        "rephrased naturally (never 'the player'), since it is recorded once and played for everyone; where "
        "\"text\" has no placeholder, \"voiced\" is identical to it." + REMINDERS.get(persona, "")
    )


def schema(speakers: tuple[str, ...]) -> dict:
    line = {"type": "object", "properties": {"speaker": {"type": "string", "enum": sorted(set(speakers))},
                                             "text": {"type": "string"}, "voiced": {"type": "string"}},
            "required": ["speaker", "text", "voiced"], "additionalProperties": False}
    item = {"type": "object", "properties": {"lines": {"type": "array", "items": line}},
            "required": ["lines"], "additionalProperties": False}
    return {"type": "object", "properties": {"items": {"type": "array", "items": item}}, "required": ["items"],
            "additionalProperties": False}


def prompt(cell: Cell, n: int, kept: list[list[dict]]) -> str:
    who = {PBP: "Nigel", COLOR: "Duke"}
    if len(cell.speakers) == 1:
        shape = f'One line from "{cell.speakers[0]}" ({who[cell.speakers[0]]}).'
    else:
        order = ", ".join(f'"{s}"' for s in cell.speakers)
        shape = (f"An exchange of {cell.min_lines} to {len(cell.speakers)} lines, speakers in this order: {order} "
                 "(stop early when it's said). Vary the length across items.")
    slots = ("Placeholders allowed in \"text\": " + "; ".join(SLOT_NOTES[s] for s in cell.slots) + "."
             if cell.slots else "No placeholders: \"text\" and \"voiced\" are the same.")
    have = ""
    if kept:
        have = ("\n\nAlready written for this scenario (write different ones, in wording and in angle):\n"
                + "\n".join("- " + " / ".join(x["voiced"] for x in item) for item in kept))
    return (f"SCENARIO: {cell.brief}\n\nEach item: {shape} At most {cell.max_words} words per line.\n{slots}\n\n"
            f"Write {n} items.{have}")


def load(path: Path, cell: Cell) -> list[list[dict]]:
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("digest") != cell.digest():
        print(f"  {cell.id}: the scenario changed since it was written; rewriting")
        return []
    # Re-check under today's rules, so a tightened check drops what it now rejects and the run tops up.
    # Keep each item as clean() leaves it, so render sees the same lines this run counts.
    items = [x for x in (clean(cell, {"lines": x}) for x in data["items"]) if not isinstance(x, str)]
    if dropped := len(data["items"]) - len(items):
        print(f"  {cell.id}: {dropped} items fail the current checks; replacing them")
    if items != data["items"]:
        save(path, cell, items)  # on disk now, so render never voices them even if no replacement comes
    return items


def exhausted(path: Path, cell: Cell) -> int:
    """The target at which the model last ran out of new lines for this scenario (0 if it never has)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return int(data.get("exhausted") or 0) if data.get("digest") == cell.digest() else 0


def save(path: Path, cell: Cell, items: list[list[dict]], exhausted_at: int = 0) -> None:
    tmp = path.with_suffix(".tmp")
    data = {"cell": cell.id, "kind": cell.kind, "digest": cell.digest(), "items": items}
    if exhausted_at:
        data["exhausted"] = exhausted_at
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def clean(cell: Cell, raw: dict) -> list[dict] | str:
    """The item's lines, or why it's rejected."""
    lines = raw.get("lines") if isinstance(raw, dict) else None
    if not isinstance(lines, list) or not all(isinstance(x, dict) and isinstance(x.get("text"), str)
                                              and isinstance(x.get("voiced", ""), str) for x in lines):
        return "malformed"
    if not cell.min_lines <= len(lines) <= len(cell.speakers):
        return "wrong number of lines"
    out = []
    for want, line in zip(cell.speakers, lines):
        if line.get("speaker") != want:
            return "speakers out of order"
        text, voiced = tidy(line.get("text", "")).strip('"'), tidy(line.get("voiced", "")).strip('"')
        if not SLOT.search(text):
            voiced = text
        if problem := line_problem(text, voiced, cell.slots, cell.max_words) or cell_problem(cell.id, text, voiced):
            return problem
        out.append({"speaker": want, "text": text, "voiced": voiced})
    if (reach := lines[0].get("needs")) is not None:   # (judge.py apply: where the ball must have finished)
        if reach not in ("short", "past") or not cell.id.startswith("shot/"):
            return "needs a finish the app can't check here"
        out[0]["needs"] = reach
    return out


BATCH = 60   # items asked for per call: a deep cell fills over many calls, each shown what's already kept


async def fill(llm, system: str, cell: Cell, path: Path, per_cell: int, stats: dict, rounds: int | None = None,
               retry: bool = False) -> None:
    items = load(path, cell)
    rounds = 8 + 2 * -(-per_cell // BATCH) if rounds is None else rounds
    mark = exhausted(path, cell)   # kept until a call adds lines, so a fruitless retry doesn't undo it
    if not retry and len(items) < per_cell <= mark:
        rounds = 0   # ran dry at this target before; resuming would pay to hear the same lines again
    dry = 0     # calls in a row that added almost nothing (failures included), so the run stops paying
    stale = 0   # of those, calls whose lines were all judged and found old: the scenario has run out
    for _ in range(rounds):
        need = per_cell - len(items)
        if need <= 0 or dry >= 2:
            break
        ask = min(BATCH, need + max(2, need // 5))
        before = len(items)
        try:
            r = await llm.complete_json(system, prompt(cell, ask, items), schema(cell.speakers), cache=False)
        except Exception as e:  # noqa: BLE001 - a failed call is retried next round
            print(f"  {cell.id}: {type(e).__name__}: {str(e)[:120]}")
            dry, stale = dry + 1, 0   # a provider that keeps failing must not burn the whole round budget
            continue
        stats["in"] += r.input_tokens or 0   # a reply that fails to parse was still paid for
        stats["out"] += r.output_tokens or 0
        stats["premium"] += getattr(r, "premium_requests", 0.0)
        stats["credits"] += getattr(r, "ai_credits", 0.0)
        stats["list_usd"] += getattr(r, "list_usd", 0.0)
        try:
            raw = json.loads(extract_json(r.text))["items"]
            if not isinstance(raw, list):
                raise ValueError("items is not a list")
        except Exception as e:  # noqa: BLE001 - a bad reply is retried next round
            print(f"  {cell.id}: {type(e).__name__}: {str(e)[:120]}")
            dry, stale = dry + 1, 0
            continue
        why: dict[str, int] = {}
        old = 0
        for x in raw:
            got = clean(cell, x)
            if isinstance(got, str):
                why[got] = why.get(got, 0) + 1
            elif is_repeat(got, items):
                why["repeat"] = why.get("repeat", 0) + 1
                old += is_repeat(got, items[:before])   # echoes an earlier call, not just itself
            elif len(items) < per_cell:
                items.append(got)
        added = len(items) - before
        if added < max(2, ask // 10):
            # Only a batch that was largely old news says the scenario is spent; unusable lines say nothing.
            dry, stale = dry + 1, stale + 1 if old >= max(1, added, ask // 4) else 0
        else:
            dry, stale = 0, 0
        if added:
            mark = 0
        if stale >= 2 and len(items) < per_cell:
            mark = max(mark, per_cell)
        save(path, cell, items, mark)
        if why:
            stats["rejected"] += sum(why.values())
            print(f"  {cell.id}: kept {len(items)}/{per_cell}, rejected {why}")
    stats["done"] += 1
    if len(items) < per_cell:
        stats["short"].append(cell.id)
    print(f"[{stats['done']}/{stats['cells']}] {cell.id}: {len(items)}", flush=True)


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("--per-cell", type=int, default=None, help="items per cell (default: matrix.target, 50 or more)")
    ap.add_argument("--provider", default="copilot",
                    help="copilot bills the Copilot plan, claude-code its claude.ai login; openai/anthropic bill the API keys in --env")
    ap.add_argument("--model", default="claude-opus-5.5")
    ap.add_argument("--effort", default="high")
    ap.add_argument("--persona", default="broadcast", choices=sorted(PERSONAS))
    ap.add_argument("--max-tokens", type=int, default=32000)
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--retry-exhausted", action="store_true",
                    help="ask again in cells that ran out of new lines at this target before")
    ap.add_argument("--only", default="", help="comma-separated cell id prefixes, e.g. flight,putt/long")
    ap.add_argument("--env", type=Path, default=Path(".env"))
    a = ap.parse_args()

    if a.provider == "copilot":
        llm = CopilotLLM(a.model, a.effort)
    elif a.provider == "claude-code":
        llm = ClaudeCodeLLM(a.model, a.effort)
    else:
        load_env(a.env)
        llm = build_llm(LLMConfig(provider=a.provider, model=a.model, effort=a.effort, max_tokens=a.max_tokens,
                                  timeout_seconds=900, service_tier="default"))  # api_usd prices the base tier
    (a.work / "text").mkdir(parents=True, exist_ok=True)
    # One persona per work folder: resuming with another would mix two personas' lines in one pack.
    lock = a.work / "persona.txt"
    if lock.exists() and lock.read_text().strip() != a.persona:
        raise SystemExit(f"{a.work} holds {lock.read_text().strip()} lines; use another folder for {a.persona}")
    if not lock.exists() and any((a.work / "text").glob("*.json")):
        raise SystemExit(f"{a.work} has text but no persona.txt; write the persona it was made with there first")
    lock.write_text(a.persona)
    todo = [c for c in cells() if not a.only or c.id.startswith(tuple(a.only.split(",")))]
    stats = {"in": 0, "out": 0, "premium": 0.0, "credits": 0.0, "list_usd": 0.0, "rejected": 0, "done": 0, "cells": len(todo), "short": []}
    system = system_prompt(a.persona)
    sem = asyncio.Semaphore(a.concurrency)

    async def one(cell: Cell) -> None:
        async with sem:
            want = target(cell.id) if a.per_cell is None else a.per_cell
            await fill(llm, system, cell, a.work / "text" / f"{cell.file}.json", want, stats, retry=a.retry_exhausted)

    t0 = time.time()
    await asyncio.gather(*(one(c) for c in todo))
    pin, pout = PRICES.get(a.model, (0.0, 0.0))
    print(json.dumps({"cells": len(todo), "short": stats["short"], "rejected": stats["rejected"],
                      "in_tokens": stats["in"], "out_tokens": stats["out"],
                      "premium_requests": round(stats["premium"], 2), "ai_credits": round(stats["credits"], 1),
                      "claude_code_list_usd": round(stats["list_usd"], 2),
                      "api_usd": round(stats["in"] * pin / 1e6 + stats["out"] * pout / 1e6, 2),
                      "minutes": round((time.time() - t0) / 60, 1)}))


if __name__ == "__main__":
    asyncio.run(main())
