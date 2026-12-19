"""Canned lines: pre-written, pre-voiced commentary from a downloaded pack, in place of the model (and the voice).

A pack is one zip per personality, `packs/en-<persona>.zip` in the home folder (canned.dir), which the
tray downloads (commentator/pack_download.py; tools/packs/build.py makes them). It holds manifest.json and
audio/*.ogg; the manifest has the pack's name and version and, per line type, its cells, one per scenario
(`shot/tee/fairway`, `putt/short/par/holed`), each a list of items; an item is one line, or a short exchange, each line with its
speaker, the text shown (which may hold `{name}`, `{feet}` or `{course}`), the words voiced (never those) and
its clip. The booth names the cell for the moment; this picks an item it hasn't aired lately. The booth plays
the clips (canned.voice "pack") or voices the filled-in words itself ("live").
"""
from __future__ import annotations

import io
import json
import logging
import random
import re
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from .config import CannedConfig
from .models import Line
from .tts.base import Audio

log = logging.getLogger(__name__)

# The pack line types behind each kind a user turns canned (config.CANNED_KINDS).
PACK_TYPES = {"flight": ("flight",), "reactions": ("lie", "putt", "holed_reply"), "preshot": ("preshot",),
              "shot": ("shot",), "segment": ("segment",), "opener": ("opener", "first_tee"), "closer": ("closer",),
              "banter": ("banter",)}
_SLOT = re.compile(r"\{(\w+)\}")
# An item isn't picked again until this share of its cell has aired since (all but one, in a small cell).
REST = 0.75
# A pick not yet aired (a setup's branch, its stroke to come) is held this long: another setup meanwhile
# picks a different item if it can, so two players' plans don't both have the same call ready.
HOLD_SECONDS = 180.0


class Packs:
    """The installed packs, read as they're needed; a pack added or replaced while the booth runs is picked up."""

    def __init__(self, cfg: CannedConfig, language: str = "en", rng: random.Random | None = None,
                 remember: bool = True):
        self.dir = Path(cfg.dir)
        self.cfg = cfg
        self.language = language
        self.rng = rng or random.Random()
        self._manifests: dict[str, tuple[float, dict | None]] = {}
        self._lock = threading.Lock()
        self._played_path = self.dir / "played.json"
        self._played: dict[str, list[int]] | None = None
        self._remember = remember   # a replay picks the same way but leaves the booth's history alone
        self.speakers: list[str] = ["pbp", "color"]   # the booth's persona keys for the pack's two roles
        # With a speech queue that reports what aired (Engine wires aired()), a pick goes into the history
        # only once heard: most picks are a setup's branches for finishes that never happen.
        self.deferred = False
        # First line's text -> the picks opening with it, (key, item, cell size): all go in once it airs.
        self._pending: dict[str, tuple[str, int, int]] = {}
        self._held: dict[tuple[str, int], float] = {}   # (key, item) -> when picked, until it airs
        self._open = threading.local()   # batch(): this thread's open packs

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Picks inside share one open pack (a setup's two dozen branches), closed after."""
        if getattr(self._open, "zips", None) is not None:
            yield
            return
        self._open.zips = {}
        try:
            yield
        finally:
            zips, self._open.zips = self._open.zips, None
            for z in zips.values():
                z.close()

    @contextmanager
    def _archive(self) -> Iterator[zipfile.ZipFile]:
        zips = getattr(self._open, "zips", None)
        if zips is None:
            with zipfile.ZipFile(self.zip) as z:
                yield z
            return
        if "pack" not in zips:
            zips["pack"] = zipfile.ZipFile(self.zip)
        yield zips["pack"]

    def on(self, kind: str) -> bool:
        """This kind comes from the pack: the user has it canned and its pack is installed (with every line
        type behind the kind). Packs are English only, so another language stays live, as does a kind
        whose pack isn't in yet. A canned kind never calls the model; a moment its pack has no line for
        goes quiet."""
        return (self.language == "en" and kind in self.cfg.kinds()
                and all(self._manifest(t) is not None for t in PACK_TYPES[kind]))

    @property
    def zip(self) -> Path:
        return self.dir / pack_file(self.cfg.pack)

    def _manifest(self, ptype: str) -> dict | None:
        """The pack's cells of line type `ptype` (with the pack's name and version), None if it hasn't any."""
        path = self.zip
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        got = self._manifests.get(path.name)
        if not (got and got[0] == mtime):
            got = (mtime, read_manifest(path))
            self._manifests[path.name] = got
        man = got[1]
        if man is None or ptype not in man["types"]:
            return None
        return {"pack": man.get("pack"), "version": man.get("version"), "cells": man["types"][ptype]["cells"]}

    def has(self, cell: str) -> bool:
        """The pack has an item for `cell` that plays whatever the shot's finish (no "needs")."""
        man = self._manifest(cell.split("/")[0])
        return bool(man and any(needs(x) is None for x in man["cells"].get(cell, {}).get("items") or []))

    def _history(self) -> dict[str, list[int]]:
        if self._played is None and not self._remember:
            self._played = {}
        if self._played is None:
            try:
                self._played = json.loads(self._played_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._played = {}
        return self._played

    def _choose(self, key: str, count: int, pool: list[int] | None = None) -> int:
        """An index of the cell's `count` items, out of `pool` (those that fit the shot; all by default),
        avoiding the pool's recently played ones as the whole cell's are."""
        with self._lock:
            pool = list(range(count)) if pool is None else pool
            ok = set(pool)
            mine = [i for i in self._history().get(key, []) if i in ok]
            rest = min(len(pool) - 1, int(len(pool) * REST))
            recent = set(mine[-rest:]) if rest else set()
            fresh = [i for i in pool if i not in recent]
            now = time.monotonic()
            self._held = {k: t for k, t in self._held.items() if now - t < HOLD_SECONDS}
            free = [i for i in fresh if (key, i) not in self._held]
            i = self.rng.choice(free or fresh)
            if self.deferred:
                self._held[(key, i)] = now
            return i

    def _commit(self, key: str, i: int, count: int) -> None:
        with self._lock:
            self._held.pop((key, i), None)
            played = self._history()
            # (every item's last play, oldest first: a pool's rest is drawn from it, whichever others aired since)
            played[key] = [x for x in played.get(key, []) if x < count and x != i] + [i]
            if not self._remember:
                return
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                tmp = self._played_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(played), encoding="utf-8")
                tmp.replace(self._played_path)
            except OSError as e:
                log.warning("canned history not saved: %s", e)

    def aired(self, line: Line) -> None:
        """A line went out: if it opens a pick, that item is now played. The pick's own line carries its
        token; a line rebuilt from a canned plan's words (`_from_plan`) credits the newest pick that opened
        with them. Any other line (the booth's own words) credits none."""
        with self._lock:
            token = getattr(line, "_pack_pick", None)
            if token is None:
                if not getattr(line, "_from_plan", False):
                    return
                token = self._pending.pop(line.text, None)
            elif self._pending.get(line.text) == token:
                del self._pending[line.text]
        if token is not None:
            self._commit(*token)

    def pick(self, kind: str, cells: str | list[str], fill: dict[str, object] | None = None,
             spoken: Callable[[str], str] | None = None,
             reach: str | None = None) -> list[tuple[Line, Audio | None]] | None:
        """An item for the first of `cells` the pack has, as (line, clip) pairs; None when it has none.
        With the pack's voice, each line is its recorded words and carries its clip (also as `line._clip`,
        for Engine._air_lines); with the booth's (canned.voice "live"), it's the words with the
        placeholders filled (then put through `spoken`, the booth's on-air names) and no clip, for the
        booth to voice. An item that says the ball finished short of the hole, or past it, names that as
        its first line's "needs", and is only picked when `reach` (finish_reach) is the same."""
        if not self.on(kind):
            return None
        for cell in [cells] if isinstance(cells, str) else cells:
            ptype = cell.split("/")[0]
            if ptype not in PACK_TYPES[kind]:
                raise ValueError(f"{cell} isn't a {kind} cell")
            man = self._manifest(ptype)
            items = (man or {"cells": {}})["cells"].get(cell, {}).get("items") or []
            pool = [i for i, item in enumerate(items) if _whole(item) and needs(item) in (None, reach)]
            if not pool:
                continue
            key = f"{man.get('pack')}/{man.get('version')}/{cell}"
            i = self._choose(key, len(items), pool)
            try:
                got = self._load(ptype, items[i], fill or {}, spoken)
            except (OSError, KeyError, ValueError, TypeError, AttributeError, RuntimeError, zipfile.BadZipFile) as e:
                log.warning("canned clip for %s unreadable: %s", cell, e)
                return None
            if not self.deferred:
                self._commit(key, i, len(items))
            elif got:
                token = (key, i, len(items))
                got[0][0]._pack_pick = token
                with self._lock:
                    self._pending.pop(got[0][0].text, None)   # (re-inserted: the newest last)
                    self._pending[got[0][0].text] = token
                    while len(self._pending) > 1000:
                        self._pending.pop(next(iter(self._pending)))
            return got
        return None

    def _speaker(self, role: str) -> str:
        return self.speakers[0] if role == "pbp" or len(self.speakers) < 2 else self.speakers[1]

    def _load(self, ptype: str, item: list[dict], fill: dict[str, object],
              spoken: Callable[[str], str] | None = None) -> list[tuple[Line, Audio | None]]:
        if self.cfg.voice == "live":
            say = spoken or (lambda text: text)
            out = [(Line(self._speaker(x["speaker"]), say(show(x["text"], x["voiced"], fill))), None) for x in item]
            for line, _ in out:
                line._canned = True
            return out
        import soundfile as sf

        out = []
        with self._archive() as z:
            for x in item:
                samples, rate = sf.read(io.BytesIO(z.read(x["audio"])), dtype="float32")
                if samples.ndim > 1:
                    samples = samples.mean(axis=1)
                # The words shown are the words heard: the clip never says a name or a distance.
                line = Line(self._speaker(x["speaker"]), x["voiced"])
                line._canned = True
                line._clip = Audio(np.ascontiguousarray(samples, dtype=np.float32), int(rate))
                line._clip._pack = True   # (free to air: not the voice's, in the audio tally)
                out.append((line, line._clip))
        return out


def pack_file(persona: str) -> str:
    return f"en-{persona}.zip"


def read_manifest(path: Path) -> dict | None:
    """A pack zip's manifest, checked to have line types of cells of items; None (logged) if it can't be read."""
    try:
        with zipfile.ZipFile(path) as z:
            man = json.loads(z.read("manifest.json"))
        types = man.get("types") if isinstance(man, dict) else None
        if not isinstance(types, dict) or not all(
                isinstance(t, dict) and isinstance(t.get("cells"), dict)
                and all(isinstance(v, dict) and isinstance(v.get("items", []), list) for v in t["cells"].values())
                for t in types.values()):
            raise ValueError("not a pack manifest (no line types of cells of items)")
        return man
    except (OSError, ValueError, KeyError, RuntimeError, EOFError, zipfile.BadZipFile) as e:
        log.warning("canned pack %s unreadable: %s", Path(path).name, e)
        return None


def _whole(item) -> bool:
    """An item the booth can air: one or more lines, each with its speaker, words and clip."""
    return isinstance(item, list) and bool(item) and all(
        isinstance(x, dict) and all(isinstance(x.get(k), str) for k in ("speaker", "text", "voiced", "audio"))
        for x in item)


def show(text: str, voiced: str, fill: dict[str, object]) -> str:
    """The line as shown, its placeholders filled; the voiced words when one has no value to fill it."""
    if any(fill.get(k) in (None, "") for k in _SLOT.findall(text)):
        return voiced
    return _SLOT.sub(lambda m: str(fill[m.group(1)]), text)


# --- the booth's moment, as a pack cell ---

def shot_type(stroke: int | None, par: int | None, yards: float | None, lie_name: str | None = None) -> str | None:
    """A full shot's kind in the pack: a par-four or five drive (a re-tee's too), an approach (a par
    three's tee shot too), or a chip or pitch from inside fifty yards. None when there's no telling:
    a tee shot on a hole of unread par, another shot from an unread distance, or one of unread stroke and
    lie on a hole a drive could be."""
    if stroke == 1 or lie(lie_name) == "tee":
        if par is None:
            return None
        if par >= 4:
            return "tee"
    elif stroke is None and not lie(lie_name) and (par is None or par >= 4) and (yards is None or yards > 50):
        return None   # (a drive or a second shot, there's no telling)
    if yards is None:   # (a chip or a full shot, there's no telling)
        return None
    return "short" if yards <= 50 else "approach"


def putt_band(feet: float | None) -> str | None:
    if not feet:
        return None
    return "tap" if feet < 4 else "short" if feet < 10 else "mid" if feet <= 25 else "long"


def putt_for(to_par: int | None) -> str | None:
    """What holing the putt makes, as the pack names it: "blowup" for a triple bogey or worse (lines that
    never name the score); None for an albatross, or unknown."""
    if to_par is None or to_par < -2:
        return None
    if to_par > 2:
        return "blowup"
    return ("eagle", "birdie", "par", "bogey", "double_bogey")[to_par + 2]


PENALTY_TAGS = frozenset({"in_water", "out_of_bounds", "in_out_of_bounds", "in_hazard"})

REACHES = ("short", "past")


def needs(item: list[dict]) -> str | None:
    """Where an item says the ball finished, short of the hole or past it (its first line's "needs"); None
    for one that fits either. One that names anything else fits no shot."""
    if not isinstance(item, list) or not item or not isinstance(item[0], dict):
        return "?"   # (not an item of lines: never picked)
    got = item[0].get("needs")
    return got if got is None or got in REACHES else "?"


def finish_reach(start_yards: float | None, total_yards: float | None, finish_yards: float | None) -> str | None:
    """Whether a shot finished short of the hole or past it, from how far it started and finished from the
    hole and how far it went: its progress toward the hole is (S² + T² - F²) / 2S. None when a distance
    is unread, the three can't be one shot's (readings from different moments), or it finished level with
    the hole or by it (within a few percent of the start, a foot at least)."""
    if not start_yards or start_yards <= 0 or total_yards is None or finish_yards is None:
        return None
    # (plus what the file's distances, to a tenth of a yard, can move it: much, for a ball well wide of a near hole)
    margin = max(1 / 3, 0.03 * start_yards) + 0.05 * (total_yards + finish_yards) / start_yards
    slack = 0.5 + 0.02 * max(start_yards, total_yards)   # (the setup's distance is read to the yard, or foot)
    if finish_yards <= margin or abs(start_yards - total_yards) > finish_yards + slack \
            or finish_yards > start_yards + total_yards + slack:
        return None
    along = (start_yards ** 2 + total_yards ** 2 - finish_yards ** 2) / (2 * start_yards)
    return "past" if along > start_yards + margin else "short" if along < start_yards - margin else None

_PUTTABLE = ("green", "fringe")   # (a tap-in's: not a ball in a bunker or the rough by the cup)

# Lies as lie() names them.
TROUBLE = ("deep rough", "pine straw", "leaves", "bare ground", "rocks", "cart path", "structure")
_TREES = ("pine straw", "leaves")
PLAYABLE = ("fairway", "semi rough", "rough", "fringe", "green")


def lie(name: str | None) -> str:
    """A lie as the HUD, log or round file names it, in the reactions' words (trees and pine straw are
    one; stone is rocks, dirt bare ground); one they don't map (a tee, fringe) as is; "" for none. A
    waste area or desert is "waste", not the reactions' sand: the pack's bunker calls say bunker."""
    from .flight_pick import _LIE_REACTION

    x = (name or "").lower().strip()
    return "waste" if x in ("waste", "waste area", "desert") else _LIE_REACTION.get(x, x)


def shot_cells(*, putt: bool, stroke: int | None, par: int | None, start_yards: float | None, before_lie: str | None,
               after_lie: str | None, tags: list[str], result: str | None, close_feet: float | None = None,
               roll_yards: float | None = None, cup: str | None = None, finish_yards: float | None = None,
               putt_number: int | None = None) -> list[str]:
    """The pack's shot calls that fit a notable shot, most particular first (the first the pack has wins).
    `result`: a putt's "holed", "missed" or "conceded"; a full shot's "holed", "conceded" or "picked_up",
    else None. `putt_number`: which putt on the hole a putt is, when every stroke before it is known."""
    if putt:
        feet = (start_yards or 0) * 3
        if result == "holed":   # (the pack's makes are long or short: a mid-length one, or unread, has none)
            band = putt_band(feet)
            return ["shot/putt/holed_long"] if band == "long" else ["shot/putt/holed_short"] \
                if band in ("tap", "short") else []
        if result == "conceded":
            if putt_number == 2:
                return ["shot/putt/three_putt"]   # (the second missed, its tap-in given: three putts)
            # (the hole's over: lag_close's "easy one left" is a stroke more, so its own calls, by length)
            band = putt_band(feet)
            return ["shot/putt/given_short"] if band in ("tap", "short") \
                else ["shot/putt/given_lag"] if band in ("mid", "long") else []
        if result != "missed":
            return []
        out = ["shot/putt/lip_out"] if cup == "lip_out" else []
        if feet > 25 and finish_yards is not None and finish_yards * 3 <= 4 and lie(after_lie) in _PUTTABLE + ("",):
            out.append("shot/putt/lag_close")   # (GSPro's finish: a tap-in left)
        if roll_yards is not None and start_yards:
            if roll_yards < start_yards * 0.7:
                out.append("shot/putt/left_short")
            elif roll_yards > start_yards * 1.5 and roll_yards - start_yards > 2:
                out.append("shot/putt/charged_past")
        if feet and feet < 10:
            out.append("shot/putt/missed_short")
        elif feet and feet <= 25:
            out.append("shot/putt/missed_mid")
        return out
    st = shot_type(stroke, par, start_yards, before_lie)
    if st is None:   # (only a hole-in-one is the same call whatever the shot was)
        return ["shot/big/ace"] if result == "holed" and stroke == 1 else []
    before, after = lie(before_lie), lie(after_lie)
    # (GSPro's lie says it, with no tag: water, not a penalty area the reactions' word folds into it)
    t = set(tags) | ({"in_water"} if (after_lie or "").lower().strip() == "water" else set())
    if result == "conceded" and "wrong_green" not in t and st != "tee":
        # (inside the gimme circle, the hole's over: a chip's only from off the green, or unread, maybe on it)
        return ["shot/approach/given"] if st == "approach" \
            else [] if before in ("green", "") else ["shot/short/given"]
    if result in ("conceded", "picked_up") or "wrong_green" in t:
        # (a drive given, picked up, or it's on another hole's green: the shot cells all leave another
        # stroke to play here)
        return []
    if result == "holed":
        if stroke == 1:
            return ["shot/big/ace"]
        if st == "short":   # (a chip-in from off the green: one off the putting surface isn't)
            return [] if lie(before_lie) in ("green", "") else ["shot/short/holed"]   # (or one unread)
        # (the pack's hole-out is an eagle from the fairway; any other, its score unnamed)
        return ["shot/big/holeout"] if stroke and par and stroke == par - 2 and before == "fairway" \
            else ["shot/approach/holed"]
    if t & PENALTY_TAGS:   # (in_*: the HUD's lie)
        return ["shot/tee/penalty"] if st == "tee" \
            else ["shot/approach/water"] if "in_water" in t and st == "approach" else []   # (not a chip's)
    out: list[str] = []
    if before in TROUBLE and st != "tee":   # (only a lie read says how it went)
        out.append("shot/recovery/failed" if after in TROUBLE
                   else "shot/recovery/escape" if after in PLAYABLE else "")
    if st == "tee":
        fairway = after == "fairway"
        out += (["shot/tee/season_best"] if "season_best_drive" in t else []) \
            + (["shot/tee/longest_tonight"] if any(x.startswith("longest_") and x.endswith("_tonight") for x in t) else []) \
            + (["shot/tee/bomb"] if fairway and ("monster_carry" in t or "big_carry" in t) else []) \
            + (["shot/tee/mishit"] if "mishit" in t else []) \
            + (["shot/tee/curve_left"] if "big_hook_or_draw" in t else []) \
            + (["shot/tee/curve_right"] if "big_slice_or_fade" in t else [])
        out.append("shot/tee/fairway" if fairway
                   else "shot/tee/bunker" if after == "sand" and finish_yards is not None and finish_yards > 30
                   else "" if after == "sand"   # (the pack's is a fairway bunker: not one by the green)
                   else "shot/tee/trees" if after in _TREES
                   else "shot/tee/rough" if "rough" in after else "")
        out += (["shot/tee/pure"] if "pure_strike" in t else []) \
            + (["shot/tee/first_of_night"] if "first_shot_of_night" in t else [])
    elif st == "short":
        if before == "sand":
            out.append("shot/short/sand_out" if after == "green" else "shot/short/sand_stuck" if after == "sand" else "")
        out.append("shot/short/stiff" if close_feet is not None and close_feet <= 4 and after in _PUTTABLE
                   else "shot/short/green" if after == "green" else "shot/short/poor" if after else "")
    else:
        out += (["shot/approach/stiff"] if close_feet is not None and close_feet <= 6 and after in _PUTTABLE
                else []) \
            + (["shot/approach/mishit"] if "mishit" in t else []) \
            + (["shot/approach/layup"] if start_yards and start_yards > 260 and after in ("fairway", "semi rough")
               and finish_yards is not None and 40 <= finish_yards <= start_yards - 100 else []) \
            + (["shot/approach/big_miss_left"] if "big_miss_left" in t else []) \
            + (["shot/approach/big_miss_right"] if "big_miss_right" in t else [])
        out.append("shot/approach/green" if after == "green"
                   else "shot/approach/bunker" if after == "sand" and finish_yards is not None and finish_yards <= 30
                   else "" if after == "sand"   # (a fairway bunker: the pack's is greenside)
                   else "shot/approach/trouble" if after in TROUBLE
                   else "shot/approach/just_off" if after == "fringe" or (
                       after in ("semi rough", "rough") and finish_yards is not None and finish_yards <= 20)
                   else "")
        out += ["shot/approach/pure"] if "pure_strike" in t else []
    return [c for c in out if c]


def hole_result(to_par: int) -> str:
    return "eagle" if to_par <= -2 else "birdie" if to_par == -1 else "par" if to_par == 0 \
        else "bogey" if to_par == 1 else "double"


def segment_cells(to_par: int, next_par: int | None, next_seq: int, holes: int) -> list[str]:
    """The between-holes wrap for a hole finished `to_par`, leading into hole `next_seq` of `holes`:
    the turn and the last hole first, then the next hole's par."""
    res = hole_result(to_par)
    out = []
    if next_seq == holes and holes > 1:
        out.append(f"segment/{res}/final")
    elif next_seq == 10 and holes == 18:
        out.append(f"segment/{res}/turn")
    if next_par in (3, 4, 5):
        out.append(f"segment/{res}/par{next_par}")
    return out


def round_grade(to_par: float, holes: int, net: bool) -> str:
    """How a round went, for the closer: net of the handicap when there is one (or against what a
    practice player's index predicts), else gross to par (on looser bands), scaled from eighteen holes
    to the holes played."""
    bands = (-4, -1, 3, 9) if net else (-2, 2, 12, 22)
    scale = max(holes, 1) / 18
    for grade, top in zip(("great", "good", "middling", "rough"), bands):
        if to_par <= round(top * scale):
            return grade
    return "disaster"


def opener_cells(league: bool, sides: int, hour: int) -> str:
    fmt = "league" if league else "practice" if sides <= 1 else "casual"
    return f"opener/{fmt}/{'morning' if hour < 12 else 'afternoon' if hour < 17 else 'evening'}"


def names(labels: list[str]) -> str | None:
    labels = [x for x in labels if x]
    if not labels or len(labels) > 3:
        return None   # (four or more read as a list: the line's own words instead)
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


# The pack's filler talk, aired in the booth's aside slots (in place of news and trivia).
BANTER = ("waiting", "simulator", "golf_life", "ribbing", "weather")
