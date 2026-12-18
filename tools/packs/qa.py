"""Checks shared by the pack's text and audio steps: is a written line usable, and does a rendered clip say it.

Pure Python + numpy, so the render step on the voice PC and the tests both use it as is.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from itertools import product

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


# Cells whose score the line can't know (a blow-up's could be anything from a triple, a re-tee's or a
# gimme's or a holed approach's is whatever the hole has been).
_UNSCORED = re.compile(r"(^|/)blowup(/|$)|^preshot/tee/retee$|^shot/(short|approach)/given$|^shot/approach/holed$")
_SCORE = re.compile(r"\b(albatross|eagles?|birdies?|pars?|bogeys?|double|triple|quadruple|quad|snowman)\b", re.I)


def cell_problem(cell_id: str, text: str, voiced: str) -> str | None:
    """A fact the line can't know in this scenario: a sand lie may be a waste area, not a bunker."""
    sand = cell_id.endswith("/sand") or cell_id.startswith("shot/short/sand_")
    if sand and (_BUNKER.search(text) or _BUNKER.search(voiced)):
        return "calls the sand a bunker"
    if _UNSCORED.search(cell_id) and (_SCORE.search(text) or _SCORE.search(voiced)):
        return "names a score"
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
_SOUNDALIKE: dict[str, set[str]] = {
    "parr": {"par"}, "pah": {"par"}, "power": {"par"}, "hold": {"holed"}, "birdy": {"birdie"}, "bogie": {"bogey"},
    "bogy": {"bogey"},
    # The British voices drop the r: "par" comes back "part", "pa", "paw", "path" or "pair", and "missed" as "mist".
    "part": {"par"}, "pa": {"par"}, "paw": {"par"}, "path": {"par"}, "pair": {"par"}, "pass": {"par"},
    "past": {"passed"}, "passed": {"past"}, "palm": {"par"}, "pas": {"pars"},
    "mist": {"missed", "miss"}, "miss": {"missed", "mis"}, "missed": {"miss"}, "mrs": {"misses"}, "ms": {"miss"},
    "bertie": {"birdie"}, "bernie": {"birdie"}, "bogi": {"bogey"}, "boogie": {"bogey"}, "write": {"right"},
    "rite": {"right"}, "make": {"makes"}, "makes": {"make"}, "pure": {"pured"},
    "whole": {"hole"}, "tea": {"tee"}, "t": {"tee"},
    "to": {"too", "two"}, "too": {"to", "two"}, "two": {"to", "too"}, "for": {"four"}, "four": {"for"},
}
# One spelling for words the recogniser writes its own way: "gonna" as "going to", "hmm" as "mmm".
_SAME = {"gonna": ["going", "to"], "gotta": ["got", "to"], "wanna": ["want", "to"], "lotta": ["lot", "of"],
         "outta": ["out", "of"], "kinda": ["kind", "of"], "alright": ["all", "right"], "em": ["them"],
         "mm": ["hmm"], "mmm": ["hmm"], "hm": ["hmm"], "hmmm": ["hmm"], "mhm": ["hmm"]}


def normalize(text: str, expand: bool = True, unpack: bool = True) -> list[str]:
    """Words to compare a transcript against its script: case, punctuation, apostrophes, hyphens and digits
    (the recogniser writes "12 feet" for "twelve feet", "18th" for "eighteenth") don't count. `unpack` spells
    out a contraction or slang ("that's", "gonna") as its words, and one spelling of a word the recogniser
    writes several ways ("10%", "per cent"; "mis-hit"; "colour")."""
    t = tidy(text).lower()
    if expand and unpack:
        t = _CONTRACTION.sub(_expand, t)
    if unpack:
        t = t.replace("%", " percent ")
    t = t.replace("'", "").replace("-", " ")
    if unpack:
        t = re.sub(r"\bmis+ ?hit", "mishit", re.sub(r"\bper cent\b", "percent", t))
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
        elif unpack and w in _SAME:
            out += _SAME[w]
        else:
            out.append(_us(w) if unpack else w)
    return out


# A contraction written with its apostrophe is its two words, so the script's "that's" and the recogniser's
# "that is" line up word for word, and so do the words around them. Only the unambiguous ones: "it's" may be a
# misheard "its", and a bare "well" or "were" is a word of its own.
_CONTRACTION = re.compile(r"\b(?:(that|there|here|what|who|where|he|she|how|when)'s|(you|we|they|who|what)'re|"
                          r"(i|you|we|they|he|she|that|there)'ll|(i|you|we|they|should|would|could|might|must)'ve|"
                          r"(i|you|we|they|he|she)'d|(i)'m|(let)'s)\b")
_EXPANDED = ("is", "are", "will", "have", "would", "am", "us")


def _expand(m: re.Match) -> str:
    i = next(i for i, g in enumerate(m.groups()) if g)
    return f"{m.group(i + 1)} {_EXPANDED[i]}"


def _us(w: str) -> str:
    """One spelling where British and American differ, since the recogniser writes American: "lacklustre" and
    "lackluster", "valour", "agonising", "travelling", "pretence". Short words are left alone ("four", "hour")."""
    if len(w) < 6:
        return w
    w = re.sub(r"our$", "or", w)
    w = re.sub(r"tre$", "ter", w)
    w = re.sub(r"ence$", "ense", w)
    w = re.sub(r"(?<=[aeiou])ll(ing|ed|er|est|ous)$", r"l\1", w)
    return re.sub(r"(?<=\w{3})is(e|ed|es|ing|ingly|ation|ations)$", r"iz\1", w)


# How the recogniser writes a call word it ran into its neighbour: "a par" as "apa", "tap in" as "tapping".
_JOINED = {"par": {"pa", "pah", "parr", "part"}, "holed": {"hold"}, "birdie": {"birdy"}, "bogey": {"bogie", "bogy"},
           "missed": {"mist", "miss", "mis"}, "miss": {"mis"}, "in": {"ing"}}


def _joined_alike(said: list[str], got: list[str], fuzzy: bool = True) -> bool:
    """The same words with the gaps in other places: "underhit" heard "under hit", "a par" heard "apart", "tap in"
    heard "tapping"; "we will" heard "well" is the voice saying "we'll", spelt without its apostrophe. Strict
    about the call, since the span is taken as the script's whole once it passes: "In. Incredible!" heard
    "Incredibly!", "short" heard "a shot", "Unplayable" heard "Play able", "No, it is in" heard "Now it's in" and
    "Unbelievable!" heard "Unbelievably bad!" all fail."""
    a, b = "".join(said), "".join(got)
    if len(said) > 4 or len(got) > 4 or not a or not b:
        return False
    # The heard span adds no call word or lie, unless it's only a gap moved inside a script word ("underhit"
    # heard "under hit"); and no longer call word hides in the heard letters ("unplayable" in "un play able").
    added = {w for w in got if _call([w]) or _lie(w)} - set(said)
    if added and (a != b or any(w in s and w != s for w in added for s in said if _call([s]))):
        return False
    # "In" runs into the stroke before it ("tap in" heard "tapping"), not into any word ("go in" heard "going").
    if any(w == "in" and "in" not in got and (i == 0 or said[i - 1] not in _INTO) for i, w in enumerate(said)):
        return False
    if any(len(w) > 4 and w in b and w not in a for w in _CALL_WORDS):
        return False
    if [w for w in _call(said) if w in _NEGATIONS] != [w for w in _call(got) if w in _NEGATIONS]:
        return False
    if any(x == "un" + y or y == "un" + x for x in said for y in got):
        return False
    # Every heard word is at least half the script's letters (no word added), and every script word mostly heard
    # (none dropped: "good looking putt" heard "goodlooking")...
    blocks = SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
    for words, side, enough in ((got, 1, lambda hit, n: 2 * hit >= n), (said, 0, lambda hit, n: 2 * hit > n)):
        hit = {i for m in blocks for i in range(m[side], m[side] + m.size)}
        at = 0
        for w in words:
            if not enough(sum(i in hit for i in range(at, at + len(w))), len(w)):
                return False
            at += len(w)
    # ...and a span with a call word, count or lie in it is the script's letters but for a letter or so, each such
    # word heard whole as itself or a join spelling ("a par" heard "apa", "tap in" heard "tapping"); else "under
    # par" heard "underpaid" passes. A span without one may be looser ("workmanlike" heard "wurtman like").
    keys = [i for i, w in enumerate(said) if _call([w]) or _lie(w)]
    if not keys:
        return a == b or fuzzy and SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.8
    for forms in product(*({said[i]} | _JOINED.get(_call([said[i]])[0] if _call([said[i]]) else "", set())
                           for i in keys)):
        words = list(said)
        for i, f in zip(keys, forms):
            words[i] = f
        v = "".join(words)
        if v == b:
            return True
        if not fuzzy:
            continue
        blocks = SequenceMatcher(None, v, b, autojunk=False).get_matching_blocks()
        same = sum(m.size for m in blocks)
        starts = [len("".join(words[:i])) for i in keys]
        whole = all(any(m.a <= at and at + len(f) <= m.a + m.size for m in blocks) for at, f in zip(starts, forms))
        if whole and len(v) - same <= 1 and len(b) - same <= 1:
            return True
    return False


def _respell(script: list[str], heard: list[str], fuzzy: bool = True) -> list[str]:
    """The transcript with a lookalike respelt where it stands in for the script's word: word for word through
    _SOUNDALIKE, or a span whose words the recogniser split or joined differently (only exactly, not `fuzzy`,
    for a short call: "Fairway!" heard "Far away!" is wrong)."""
    if len(script) == len(heard) and all(h == w or w in _SOUNDALIKE.get(h, ()) for w, h in zip(script, heard)):
        return list(script)   # word for word already ("Birdie! Birdie!" heard "Birdy! Birdie!")
    out: list[str] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, script, heard, autojunk=False).get_opcodes():
        said, got = script[i1:i2], heard[j1:j2]
        if tag == "replace" and len(said) == len(got):   # word for word
            out += [w if w in _SOUNDALIKE.get(h, ()) else h for w, h in zip(said, got)]
        elif tag == "replace" and _joined_alike(said, got, fuzzy):
            out += said
        else:
            out += got
    return out


def word_errors(script: str, heard: str) -> int:
    """Word edit distance: substituted, dropped and added words (a babbled tail counts)."""
    a = normalize(script)
    return _distance(a, _respell(a, normalize(heard), not _short(script)))


def _distance(a: list[str], b: list[str]) -> int:
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return row[-1]


# Words that make the call: one heard wrong ("breaks right" for "breaks left", a dropped "not") reverses it,
# however close the rest is. A negation counts the same spelt out or contracted ("isn't", "is not").
_NEGATIONS_BEFORE = {"not", "no", "never", "nothing", "aint"}
_CALL_WORDS_BEFORE = {"left", "right", "short", "long", "in", "out", "over", "under", "make", "makes", "made", "miss",
                      "misses", "missed", "holed", "birdie", "bogey", "par", "eagle", "albatross", "double", "triple",
                      "playable", "unplayable"}
# Forgiving the recogniser more (below) frees a wrong word room in the allowance, so a forgiven take keeps more
# of the call: "almost a birdie" isn't one, and "on" isn't "off".
_NEGATIONS = _NEGATIONS_BEFORE | {"almost", "nearly", "hardly", "barely", "nowhere", "nobody", "none"}
_CALL_WORDS = _CALL_WORDS_BEFORE | {"on", "off", "high", "low", "uphill", "downhill", "putt"}
# The few lookalikes a take was first judged with, word for word.
_SOUNDALIKE_BEFORE = {"parr": "par", "pah": "par", "power": "par", "hold": "holed", "birdy": "birdie",
                      "bogie": "bogey", "bogy": "bogey"}


# Where the ball is, kept whole through a join: "Fairway" heard "Far away" is somewhere else.
_LIES = {"fairway", "green", "fringe", "rough", "bunker", "sand", "trap", "water", "drink", "hazard", "trees", "tree",
         "woods", "lake", "pond", "creek", "cart", "path", "pin", "flag", "flagstick", "cup", "lip", "edge", "apron",
         "collar", "tee", "rock", "stone", "leaf", "leaves", "dirt", "ground", "straw", "pine", "desert", "waste",
         "steps", "railing", "bridge"}


def _lies(words: list[str]) -> list[str]:
    """Where the line puts the ball, in order: "missed the green" heard "missed the fairway" is another call."""
    return [lie for w in words if (lie := _lie(w))]


def _lie(word: str) -> str | None:
    """The lie a word names, singular ("bunkers" is "bunker", "woods" is "woods"), or None."""
    return word if word in _LIES else word[:-1] if word.endswith("s") and word[:-1] in _LIES else None


# A count is part of the call: "two putts" heard "three putts", "two under" heard "three under", "the first"
# heard "the third". Not a lone "one", which is as often "that one" as a number (_ONE_COUNTS says when it is).
_COUNTS = (set(_ONES) | set(_TENS[2:]) | {"hundred"} | {ordinal_words(n) for n in range(1, 100)}) - {"one"}
_ONE_COUNTS = {"under", "over", "up", "down", "back", "putt", "putts", "shot", "shots", "stroke", "strokes", "foot",
               "feet", "yard", "yards", "inch", "inches", "hundred"}


# Strokes an "in" runs into when heard, the compounds "tap-in", "chip-in", "knock-in": "tap in" as "tapping".
# Not a motion: "roll in" heard "rolling" is still on its way.
_INTO = {"tap", "chip", "putt", "hit", "knock"}


# A hole's par is part of the call: "par five" heard "part four" is a different hole.
_PAR_OF = {"three": "3", "four": "4", "five": "5", "3": "3", "4": "4", "5": "5", "threes": "3", "fours": "4",
           "fives": "5"}


def _call(words: list[str]) -> list[str]:
    """The call's words in order: "started left, came back right" and its mirror differ. A plural or "'s" is the
    same call ("pars" and "par", "nothing's" and "nothing")."""
    out = []
    for i, w in enumerate(words):
        if w == "par" and i + 1 < len(words) and words[i + 1] in _PAR_OF:
            out.append(f"par {_PAR_OF[words[i + 1]]}")
            continue
        if w in _COUNTS or w == "one" and (i and words[i - 1] in (*_TENS[2:], "in")
                                           or i + 1 < len(words) and words[i + 1] in _ONE_COUNTS):
            out.append(w)
            continue
        if w.endswith("s") and w not in _CALL_WORDS and (w[:-1] in _CALL_WORDS or w[:-1] in _NEGATIONS):
            w = w[:-1]
        if w in _CALL_WORDS or w in _NEGATIONS:
            out.append(w)
        # "unlucky" heard "lucky" is the reverse; "underhit", "until" and "unique" carry no "not"
        elif w == "un" or len(w) > 4 and w.startswith("un") and not w.startswith(_NOT_UN):
            out.append("un")
    return out


_NOT_UN = ("under", "until", "unless", "uni", "unanim")


def _short(script: str) -> bool:
    """A call of three words or fewer ("It didn't drop" however it's spelt), heard exactly or not at all."""
    return len(normalize(script, expand=False, unpack=False)) <= 3


def says(script: str, heard: str) -> tuple[bool, int, float]:
    """(close enough, word errors, letter similarity). A slip or two passes; so does a respelt word the
    recogniser splits ("gimme" as "give me"), which the letter similarity forgives. A take passes as it was first
    judged (a few lookalikes, word for word), or with the recogniser's accent and gaps forgiven (_respell), which
    holds more of the call to account: forgiving more never fails a take that passed."""
    said, got = normalize(script, unpack=False), normalize(heard, unpack=False)
    before = _verdict(script, said, _respell_before(said, got),
                      lambda w: [x for x in w if x in _CALL_WORDS_BEFORE or x in _NEGATIONS_BEFORE])
    if before[0]:
        return before
    said, got = normalize(script), normalize(heard)
    return _verdict(script, said, _respell(said, got, not _short(script)), lambda w: _call(w) + _lies(w))


def _verdict(script: str, said: list[str], got: list[str], call) -> tuple[bool, int, float]:
    errs = _distance(said, got)
    # A short call has no room for a wrong word: "For birdie" heard as "For bogey" is a different call.
    allowed = 0 if _short(script) else max(1, int(0.15 * len(normalize(script, expand=False, unpack=False)) + 0.5))
    a, b = "".join(said), "".join(got)
    if not b:
        return False, errs, 0.0
    sim = SequenceMatcher(None, a, b).ratio() if a and b else 0.0
    if _short(script):  # too short to forgive a lookalike: "playable" heard as "unplayable" scores 0.94
        return errs == 0, errs, round(sim, 3)
    if call(said) != call(got):
        return False, errs, round(sim, 3)
    return errs <= allowed or sim >= 0.93, errs, round(sim, 3)


def _respell_before(script: list[str], heard: list[str]) -> list[str]:
    """The transcript with one of the first few lookalikes respelt where it stands in for the script's word."""
    if len(script) == len(heard) and all(h == w or _SOUNDALIKE_BEFORE.get(h) == w for w, h in zip(script, heard)):
        return list(script)
    out = list(heard)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, script, heard, autojunk=False).get_opcodes():
        if tag == "replace" and i2 - i1 == j2 - j1:
            for i, j in zip(range(i1, i2), range(j1, j2)):
                if _SOUNDALIKE_BEFORE.get(heard[j]) == script[i]:
                    out[j] = script[i]
    return out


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
    t = tidy(script)
    if (rate := len(t) / seconds) > 30:
        return f"too fast ({rate:.0f} chars/s)"
    # Too slow is for a line long enough to have a pace: "Ouch." or "Bravo. Bravo." is meant to be drawn out,
    # and the recogniser must hear a line that short exactly anyway. The trim's breath either side, and a beat
    # at each full stop or comma, isn't speaking time.
    if (words := len(normalize(script, expand=False))) <= 3:
        return "too slow (drawn out)" if seconds > 1.5 + words else None
    breaks = len(re.findall(r"[.!?]+(?=\s*\S)", t))
    commas = len(re.findall(r"[,;:]", t))
    if (rate := len(t) / max(0.1, seconds - 0.2 - 0.35 * breaks - 0.15 * commas)) < 9:
        return f"too slow ({rate:.0f} chars/s)"
    return None
