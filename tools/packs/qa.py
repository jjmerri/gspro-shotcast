"""Checks shared by the pack's text and audio steps: is a written line usable, and does a rendered clip say it.

Pure Python + numpy, so the render step on the voice PC and the tests both use it as is.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

import numpy as np

SLOT = re.compile(r"\{(\w+)\}")
# Canned lines can't know a player's pronouns, so they never use one (they/them is fine).
PRONOUN = re.compile(r"\b(he|she|him|his|her|hers|himself|herself)\b", re.I)
# Nor the club, or a number the booth would have to know.
CLUB = re.compile(r"\b(drivers?|irons?|\w+-irons?|wedges?|hybrids?|\w+-woods?|yards?|"
                  r"(one|two|three|four|five|seven|nine|ten|fairway) woods?)\b", re.I)
# A distance said aloud, e.g. "forty feet": no line can name one, since its clip plays for every length.
SAID_FEET = re.compile(r"\b(an?|half|hundred|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen|\w+ty)"
                       r"([- ]\w+)?[- ](foot|feet|footer)\b", re.I)
_BAD_CHARS = re.compile(r"[*#_<>\[\]{}@/\\|~^`]")
_SMART = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2014": ", ",
                        "\u2013": "-", "\u2026": "..."})


def tidy(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(_SMART)).strip()


def words(text: str) -> int:
    return len(text.split())


_BUNKER = re.compile(r"\b(bunkers?|traps?|rakes?|raked|raking)\b", re.I)


def cell_problem(cell_id: str, text: str, voiced: str) -> str | None:
    """A fact the line can't know in this scenario: a sand lie may be a waste area, not a bunker."""
    sand = cell_id.endswith("/sand") or cell_id.startswith("shot/short/sand_")
    if sand and (_BUNKER.search(text) or _BUNKER.search(voiced)):
        return "calls the sand a bunker"
    return None


def line_problem(text: str, voiced: str, slots: tuple[str, ...], max_words: int) -> str | None:
    """Why a written line can't go in the pack, or None. `voiced` is the placeholder-free form the voice says."""
    used = SLOT.findall(text)
    if bad := [s for s in used if s not in slots]:
        return f"placeholder {bad[0]} not allowed"
    if len(used) != len(set(used)):
        return "a placeholder twice"
    if not voiced or _BAD_CHARS.search(voiced) or "{" in voiced:
        return "voiced form has placeholders or symbols"
    if _BAD_CHARS.search(SLOT.sub("", text)):
        return "symbols"
    for t in (text, voiced):
        if re.search(r"\d", t):
            return "digits"
        if PRONOUN.search(t):
            return "a gendered pronoun"
        if CLUB.search(t):
            return "a club or yardage"
        if words(t) > max_words:
            return "too long"
    # A clip plays for every putt its cell covers, and only {feet} knows the length, so neither form may name one.
    if SAID_FEET.search(voiced) or SAID_FEET.search(SLOT.sub("", text)):
        return "names a distance"
    if not used and voiced != text:
        return "voiced differs with no placeholder"
    return None


def _norm_item(lines: list[dict]) -> str:
    return re.sub(r"[^a-z ]", "", " ".join(x["voiced"] for x in lines).lower())


def is_repeat(lines: list[dict], kept: list[list[dict]], ratio: float = 0.8, same_start: int = 2) -> bool:
    """Too close to an item already kept: near the same wording, or one more with the same opening words."""
    new = _norm_item(lines)
    start = " ".join(new.split()[:3])
    starts = 0
    for other in kept:
        old = _norm_item(other)
        if SequenceMatcher(None, new, old).ratio() >= ratio:
            return True
        starts += " ".join(old.split()[:3]) == start
    return starts >= same_start


# --- audio ---

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
         "sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
_ORD = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth", "nine": "ninth",
        "twelve": "twelfth"}


def number_words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    if n < 1000:
        return _ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + number_words(n % 100))
    if n < 10000:
        return number_words(n // 1000) + " thousand" + ("" if n % 1000 == 0 else " " + number_words(n % 1000))
    return str(n)


def ordinal_words(n: int) -> str:
    *head, last = number_words(n).split()
    if last in _ORD:
        last = _ORD[last]
    elif last.endswith("y"):
        last = last[:-1] + "ieth"
    else:
        last += "th"
    return " ".join([*head, last])


# "isnt" etc. once the apostrophe is gone, and the word before the "not" when spelt out.
_CONTRACTED = {w: w for w in ("is", "was", "do", "does", "did", "are", "were", "could", "would", "should", "has",
                              "have", "had", "must", "need")} | {"wo": "will", "ca": "can"}
# How the recogniser writes a golf call word it heard correctly (checked by ear: George's "Par is the result"
# comes back "Power", "Holed from a long way out" as "Hold"). Only a transcript word that aligns with the
# script's call word is respelt, so "Pure power" heard as "Pure par" is still wrong, and a stray "power"
# can't stand in for a dropped "par".
_SOUNDALIKE = {"parr": "par", "pah": "par", "power": "par", "hold": "holed", "birdy": "birdie", "bogie": "bogey",
               "bogy": "bogey"}


def normalize(text: str, expand: bool = True) -> list[str]:
    """Words to compare a transcript against its script: case, punctuation, apostrophes, hyphens and digits
    (the recogniser writes "12 feet" for "twelve feet", "18th" for "eighteenth") don't count."""
    t = tidy(text).lower().replace("'", "").replace("-", " ")
    t = re.sub(r"(\d+)(st|nd|rd|th)\b", lambda m: " " + ordinal_words(int(m.group(1))) + " ", t)
    t = re.sub(r"\d+", lambda m: " " + number_words(int(m.group(0))) + " ", t)
    t = t.replace("okay", "ok")
    out = []
    for w in re.sub(r"[^a-z ]", " ", t).split():
        # one spelling of a negation, however the recogniser writes it: "didnt" and "cannot" as "did not", "can not"
        if not expand:
            out.append(w)
        elif w == "cannot":
            out += ["can", "not"]
        elif w.endswith("nt") and w[:-2] in _CONTRACTED:
            out += [_CONTRACTED[w[:-2]], "not"]
        else:
            out.append(w)
    return out


def _respell(script: list[str], heard: list[str]) -> list[str]:
    """The transcript with a lookalike respelt where it stands in for the script's call word, word for word."""
    if len(script) == len(heard) and all(h == w or _SOUNDALIKE.get(h) == w for w, h in zip(script, heard)):
        return list(script)   # word for word already ("Birdie! Birdie!" heard "Birdy! Birdie!")
    out = list(heard)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, script, heard, autojunk=False).get_opcodes():
        if tag == "replace" and i2 - i1 == j2 - j1:   # word for word; a span that grew or shrank can't be paired
            for i, j in zip(range(i1, i2), range(j1, j2)):
                if _SOUNDALIKE.get(heard[j]) == script[i]:
                    out[j] = script[i]
    return out


def word_errors(script: str, heard: str) -> int:
    """Word edit distance: substituted, dropped and added words (a babbled tail counts)."""
    a = normalize(script)
    b = _respell(a, normalize(heard))
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return row[-1]


# Words that make the call: one heard wrong ("breaks right" for "breaks left", a dropped "not") reverses it,
# however close the rest is. A negation counts the same spelt out or contracted ("isn't", "is not").
_NEGATIONS = {"not", "no", "never", "nothing", "aint"}
_CALL_WORDS = {"left", "right", "short", "long", "in", "out", "over", "under", "make", "makes", "made", "miss",
               "misses", "missed", "holed", "birdie", "bogey", "par", "eagle", "albatross", "double", "triple",
               "playable", "unplayable"}




def _call(words: list[str]) -> list[str]:
    """The call's words in order: "started left, came back right" and its mirror differ."""
    return [w for w in words if w in _CALL_WORDS or w in _NEGATIONS]


def says(script: str, heard: str) -> tuple[bool, int, float]:
    """(close enough, word errors, letter similarity). A slip or two passes; so does a respelt word the
    recogniser splits ("gimme" as "give me"), which the letter similarity forgives."""
    errs = word_errors(script, heard)
    n = len(normalize(script, expand=False))   # "It didn't drop" is a three-word call however it's spelt
    # A short call has no room for a wrong word: "For birdie" heard as "For bogey" is a different call.
    allowed = 0 if n <= 3 else max(1, int(0.15 * n + 0.5))
    said = normalize(script)
    got = _respell(said, normalize(heard))
    a, b = "".join(said), "".join(got)
    if not b:
        return False, errs, 0.0
    sim = SequenceMatcher(None, a, b).ratio() if a and b else 0.0
    if n <= 3:  # too short to forgive a lookalike: "playable" heard as "unplayable" scores 0.94
        return errs == 0, errs, round(sim, 3)
    if _call(said) != _call(got):
        return False, errs, round(sim, 3)
    return errs <= allowed or sim >= 0.93, errs, round(sim, 3)


def _frames_db(audio: np.ndarray, sr: int, ms: int = 10) -> np.ndarray:
    n = max(1, sr * ms // 1000)
    usable = len(audio) // n * n
    if not usable:
        return np.array([-120.0])
    rms = np.sqrt(np.mean(audio[:usable].reshape(-1, n) ** 2, axis=1))
    return 20 * np.log10(np.maximum(rms, 1e-6))


def trim(audio: np.ndarray, sr: int, floor_db: float = -45.0, lead: float = 0.05, tail: float = 0.15) -> np.ndarray:
    """Cut the silence before and after the speech, keeping a short breath either side."""
    db = _frames_db(audio, sr)
    loud = np.nonzero(db > max(floor_db, db.max() - 40))[0]
    if not len(loud):
        return audio[:0]
    n = sr // 100
    start = max(0, loud[0] * n - int(lead * sr))
    end = min(len(audio), (loud[-1] + 1) * n + int(tail * sr))
    return audio[start:end]


def longest_gap(audio: np.ndarray, sr: int, floor_db: float = -45.0) -> float:
    """The longest stretch of silence inside the clip, in seconds."""
    db = _frames_db(audio, sr)
    quiet = db <= max(floor_db, db.max() - 40)
    best = run = 0
    for q in quiet:
        run = run + 1 if q else 0
        best = max(best, run)
    return best / 100


AUDIO_QA = 1   # bump when audio_problem() tightens: saved takes are re-checked against it on resume


def audio_problem(audio: np.ndarray, sr: int, script: str) -> str | None:
    """Why a (trimmed) clip is unusable regardless of what it says, or None: empty, clipped, a long dead
    pause mid-line, or far too slow or fast for its words (a mumbled tail, or words skipped)."""
    seconds = len(audio) / sr
    if seconds < 0.3:
        return "empty"
    if np.mean(np.abs(audio) >= 0.99) > 0.002:
        return "clipped"
    if (gap := longest_gap(audio, sr)) > 0.9:
        return f"a {gap:.1f}s pause"
    rate = len(tidy(script)) / seconds
    if rate < 9:
        return f"too slow ({rate:.0f} chars/s)"
    if rate > 30:
        return f"too fast ({rate:.0f} chars/s)"
    return None
