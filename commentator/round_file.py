"""GSPro's own record of each stroke of the round in play (currentRound.dat, GSPro 3.59+), as tracks.

GSPro writes the file beside its log once the ball comes to rest (see sources/gspro_files.py for the
entries). Each stroke's entry has, in the course's world metres (as shots.start_*: y is height):

- StartingPOS and EndingPOS: where it was played from and where it stopped (a drop, a sim drop off a
  cart path, is the next stroke's StartingPOS). StartingSurface / EndingSurface: the lie (SURFACES).
- activeShot.sd.pos: the flight, from the strike to the touchdown (sd.tdpoint); empty for most putts.
  activeShot.sd.path: the roll from the touchdown (a putt's whole run), each point with its time.
- DistanceToPin: metres from the hole where it stopped. Hole is 0-based; HoleShot is the stroke number.

It's GSPro's physics, so it's taken over what the booth reads off the screen and the log: the carry
(horizontal touchdown distance, as GSPro's CARRY tile), the total (horizontal start to stop), the lies
and the finish. The file starts over each round, so only the round in play can be read.

GSPro writes it in the frame it has the ball at rest, before the shooter's score line in its log, so
it's used live too: after the swing the engine waits for a new stroke with the shot's ball speed
(Engine._wait_for_file) and takes it as the ball at rest: its lie, carry, total, distance to the pin,
penalty and drop (holed, or inside the gimme circle) for the reaction. The screen isn't followed. Its
Hole and HoleShot are GSPro's own count, so a stroke the booth filed under another hole or stroke
number is moved (Engine._refile_from_round_file). The store applies it to the recorded shots
(Store.apply_round_file) as soon as the shot is recorded, and again as it changes.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .sources.gspro_files import HOLED_COPY, holed_copies, launch_of, swings
from .sources.gspro_log import M_TO_YD

log = logging.getLogger(__name__)

# StartingSurface / EndingSurface: an index into GSPro's Trajectory.PhyMatList, its TVG<name> physics
# materials (from the game code): 0 ball, 1 rough, 2 fairway, 3 deeprough, 4 concrete, 5 green, 6 earth,
# 7 dropzone, 8 holecup, 9 holelip, 10 pin, 11 sand, 12 semirough, 13 stone, 14 wood, 15 water,
# 16 pinestraw, 17 leaves, 18 tee, 19 none (no surface found under the ball), 20 teemarker, 21 Tree,
# 22 timber. As the booth's lies (hud.LIES, gspro_log.MATERIAL_TO_LIE: concrete is a cart path, wood and
# timber a structure) or a plain word where it has none. 0 and 19 (and any code past these) name no
# lie: the screen's read stands.
SURFACES = {0: None, 1: "rough", 2: "fairway", 3: "deep rough", 4: "cart path", 5: "green", 6: "dirt",
            7: "drop zone", 8: "green", 9: "green", 10: "green", 11: "sand", 12: "semi rough", 13: "stone",
            14: "structure", 15: "water", 16: "pine straw", 17: "leaves", 18: "tee", 19: None, 20: "tee",
            21: "trees", 22: "structure"}
# ClubIndex: GSPro's club, in its bag's order (ClubSelect in the 4.x game code): driver, 2-7 woods, 2-7
# hybrids, 1-9 irons, then pitching, gap, sand and lob wedges and the putter; 27 is none. As the booth's
# codes (hud.CLUB_WORDS).
CLUBS = {0: "DR", **{i: f"{i + 1}W" for i in range(1, 7)}, **{i: f"{i - 5}H" for i in range(7, 13)},
         **{i: f"{i - 12}I" for i in range(13, 22)}, 22: "PW", 23: "GW", 24: "SW", 25: "LW", 26: "PT"}
PENALTY_RESULTS = (2, 3)   # ShotResult of a penalty's own entry: water, out of bounds
PENALTY_KINDS = {2: "water", 3: "out of bounds"}
HOLED = 7                  # HoleResult once the ball is in (or conceded)
# How far a holed stroke's start-to-finish may be from its DistanceToPin (metres) with the ball still
# taken as in the cup. GSPro keeps a holed stroke's DistanceToPin from where it was struck and its
# EndingPOS at the cup, so the two agree within a few centimetres; a hole auto-conceded at the maximum
# score marks the last stroke holed where the ball lay (0.6 m to 44 m off, Dinosaur Mountain 11-19).
AT_CUP_M = 0.15
GIMME_MAX_M = 3.0   # wider than any gimme circle: a ball dropped inside one was never this far out
PATH_STEP_M = 0.5          # points closer than this to the last one kept are dropped
# activeShot.sd.TDmaterial: the surface of the first touchdown, as SURFACES' codes. GSPro gives rocks
# the same concrete material as its cart paths, so the bounce itself tells them apart (rock_kick).
CONCRETE = 4
# The first bounce's push on the ball, off straight back along its line: on turf (~170 landings, Tot
# Hill Farm 2026-11-28) it stayed within 14 degrees and on the cart path 0; rocks pushed it 21 to 53
# (or sent it back, or were met climbing: rock_kick), every one of 9 checked against the video.
ROCK_SIDEWAYS_DEG = 17.0
ROCK_MIN_SPEED = 1.0       # m/s across the ground coming in, below which the ball's line can't be read
ROCK_MIN_PUSH = 0.5        # m/s of push across the ground, below which its direction can't be read
ARCHIVE_DIR = "round-files"   # under log_dir: a copy of the file from each round's end (see archive)
KEEP_ARCHIVES = 200
# A file last written this long before the round started is an earlier round's, left over (the round
# ended before any stroke was written); a little slack for the strokes adopted from before the start.
ARCHIVE_STALE_S = 600.0
ARCHIVE_READ_TRIES = 3     # reads of a file GSPro may be mid-way through rewriting
ARCHIVE_READ_WAIT_S = 0.5
_archiving = threading.Lock()   # two round ends at once mustn't pick the same name


Point = tuple[float, float, float]


@dataclass
class Track:
    shot_id: str                 # GSPro's ShotID
    round_id: int | None
    course_key: str | None       # e.g. "riviera_gsp"
    player: str                  # GSPro's short name ("Josh")
    hole: int                    # 1-based
    shot_number: int
    ball_speed: float
    putt: bool | None            # GSPro's putt or not at impact (None: the file doesn't say)
    start: Point
    end: Point | None            # None when a penalty followed (where it stopped isn't where play went on)
    land: Point | None           # the touchdown, for a shot that flew
    flight: list[tuple[float, ...]] = field(default_factory=list)   # (x, y, z, seconds), or (x, y, z) untimed
    flight_s: float | None = None
    roll: list[tuple[float, float, float, float]] = field(default_factory=list)   # (x, y, z, seconds)
    lie_before: str | None = None
    lie_after: str | None = None
    to_pin_m: float | None = None
    holed: bool = False
    penalty: bool = False
    par: int | None = None
    penalty_kind: str | None = None   # PENALTY_KINDS: what its penalty's entry was for
    in_cup: bool = False         # GSPro has the ball in the hole (activeShot.sd.isHoled)
    dropped: bool = False        # the hole ended on it: in the cup, or inside the gimme circle (HoleResult 7)
    picked_up: bool = False      # the hole ended on it short of the cup: GSPro auto-conceded it at the
                                 # maximum score (written as dropped, isHoled and the putter all the same,
                                 # or followed by a copy left where the ball lay: a gimme's is in the cup)
    ending_code: int | None = None   # EndingSurface as GSPro wrote it (SURFACES names it)
    club: str | None = None      # ClubIndex as the booth's code (CLUBS)
    landed_code: int | None = None   # TDmaterial: the first touchdown's surface (SURFACES' codes)
    rock_kick: bool | None = None    # a concrete landing's bounce was off rocks, not a cart path (rock_kick)

    @property
    def carry_yards(self) -> float | None:
        if self.putt or self.land is None or not self.flight:
            return None
        return round(_flat(self.start, self.land) * M_TO_YD, 1)

    @property
    def total_yards(self) -> float | None:
        return None if self.end is None else round(_flat(self.start, self.end) * M_TO_YD, 1)

    @property
    def straight_yards(self) -> float | None:
        """Start to finish in a straight line, height and all, as GSPro's DistanceToPin is measured (on the
        season's holed strokes it matched the 3D distance from the last stroke's finish, not the flat one)."""
        return None if self.end is None else round(math.dist(self.start, self.end) * M_TO_YD, 1)

    @property
    def finish_yards(self) -> float | None:
        if self.end is None or self.picked_up:   # (a pick-up's DistanceToPin is from where it was struck)
            return None
        if self.in_cup or (self.holed and not self.to_pin_m):   # (a gimme's drop keeps how far it was left)
            return 0.0
        return None if self.to_pin_m is None else round(self.to_pin_m * M_TO_YD, 1)


def _flat(a: Point, b: Point) -> float:
    return math.hypot(b[0] - a[0], b[2] - a[2])


def _xyz(p) -> Point | None:
    if isinstance(p, dict) and all(isinstance(p.get(k), (int, float)) for k in "xyz"):
        return (float(p["x"]), float(p["y"]), float(p["z"]))
    return None


def _thin(points: list) -> list:
    """Points at least PATH_STEP_M apart, with the first and last kept."""
    if len(points) <= 2:
        return points
    out = [points[0]]
    for p in points[1:-1]:
        if math.dist(p[:3], out[-1][:3]) >= PATH_STEP_M:
            out.append(p)
    out.append(points[-1])
    return out


def rock_kick(flight: list[tuple[float, ...]], land: Point | None,
              roll: list[tuple[float, float, float, float]]) -> bool | None:
    """For a ball that first came down on concrete (GSPro's material for both its cart paths and its
    rocks): whether that bounce was off a rock, from the ball's velocity either side of it, the timed
    flight's (unthinned) last step and the roll's first. A flat path only ever pushes the ball back
    along its line; a rock pushes it sideways (ROCK_SIDEWAYS_DEG), sends it back the way it came, or is
    met while the ball is still climbing (a flat path can't be, short of one climbing faster than the
    ball; on turf an upslope can, so this is for concrete alone). None where it can't say (no flight or
    roll, or too little speed across the ground to have a line)."""
    if land is None or len(flight) < 2 or len(roll) < 2:
        return None
    # (the last full step: the touchdown is usually part of the way into the one after it)
    a, b = flight[-2], flight[-1]
    if len(a) < 4 or len(b) < 4 or (dt_in := b[3] - a[3]) <= 0 or (dt_out := roll[1][3] - roll[0][3]) <= 0:
        return None
    vin = [(b[i] - a[i]) / dt_in for i in range(3)]
    past = (land[0] - b[0]) * (b[0] - a[0]) + (land[2] - b[2]) * (b[2] - a[2]) > 0
    if vin[1] > 0 and not (past and land[1] < b[1]):   # (a ball that crested past its last point came down)
        return True
    vout = [(roll[1][i] - roll[0][i]) / dt_out for i in range(3)]
    inx, inz, outx, outz = vin[0], vin[2], vout[0], vout[2]
    if math.hypot(inx, inz) < ROCK_MIN_SPEED:
        return None
    if inx * outx + inz * outz < 0:
        return True
    px, pz = outx - inx, outz - inz
    if math.hypot(px, pz) < ROCK_MIN_PUSH:
        return False
    off_back = math.degrees(abs((math.atan2(px, pz) - math.atan2(-inx, -inz) + math.pi) % (2 * math.pi) - math.pi))
    return off_back >= ROCK_SIDEWAYS_DEG


def tracks(entries: list[dict]) -> list[Track]:
    """A Track for each stroke the players hit (not a penalty's entry, a mulligan's taken-back stroke or
    the copy GSPro adds when a ball drops), in the file's order."""
    out = []
    copy_ends: dict[int, list[Point | None]] = {}   # id(stroke) -> where each copy of it ended
    for c, i in holed_copies(entries).items():
        copy_ends.setdefault(id(entries[i]), []).append(_xyz(entries[c].get("EndingPOS")))
    for _, e in swings(entries):
        launch = launch_of(e) or {}
        shot = e.get("activeShot") or {}
        sd = shot.get("sd") or {}
        start = _xyz(e.get("StartingPOS"))
        hole, number = e.get("Hole"), e.get("HoleShot")
        if start is None or not isinstance(hole, int) or not isinstance(number, int) or not e.get("PlayerName"):
            continue
        # Its penalty's entry follows it (the same player's, hole's and stroke's number on).
        pen = next((o.get("ShotResult") for o in entries
                    if o.get("ShotResult") in PENALTY_RESULTS and o.get("PlayerName") == e.get("PlayerName")
                    and o.get("Hole") == hole and o.get("HoleShot") == number + 1), None)
        penalty = pen is not None
        # GSPro adds a copy of it when the ball drops (holed, or a gimme): gspro_files.holed_copies.
        copies = copy_ends.get(id(e))
        dropped = bool(sd.get("isHoled")) or e.get("HoleResult") == HOLED or copies is not None
        dist = e.get("DistanceToPin")
        end = _xyz(e.get("EndingPOS"))
        # Put in the cup by its own drop (no copy follows it) but not ended there: a pick-up, not a hole-out.
        picked = e.get("HoleResult") == HOLED and sd.get("isHoled") and copies is None and end is not None \
            and isinstance(dist, (int, float)) and abs(math.dist(start, end) - dist) > AT_CUP_M
        # A gimme's copy is moved to the cup; a pick-up's (the hole conceded at the maximum, even with the
        # ball in the water) stays where the ball lay, its DistanceToPin from where it was struck (past
        # any gimme circle).
        picked = picked or (copies is not None and not sd.get("isHoled") and end is not None
                            and isinstance(dist, (int, float)) and dist > GIMME_MAX_M
                            and all(c is not None and math.dist(end, c) <= AT_CUP_M for c in copies))
        flight = [p for p in (_xyz(q) for q in sd.get("pos") or []) if p]
        land, secs = _xyz(sd.get("tdpoint")) if flight else None, shot.get("tdTime") if flight else None
        if flight and isinstance(secs, (int, float)):
            # GSPro samples the flight evenly up to the touchdown: timed before thinning loses the spacing.
            steps = len(flight) if land is not None and math.dist(land, flight[-1]) > 0.01 else max(1, len(flight) - 1)
            flight = [(*p, secs * i / steps) for i, p in enumerate(flight)]
        roll = []
        for q in sd.get("path") or []:
            if (p := _xyz((q or {}).get("pos"))) and isinstance(q.get("time"), (int, float)):
                roll.append((*p, float(q["time"])))
        td = sd.get("TDmaterial")
        t = Track(shot_id=str(e["ShotID"]), round_id=e.get("RoundID"), course_key=e.get("CourseKey"),
                  player=str(e["PlayerName"]), hole=hole + 1, shot_number=number,
                  ball_speed=float(launch.get("sp") or e.get("BallSpeed") or 0.0), putt=None if sd.get("isPutt") is None else bool(sd["isPutt"]),
                  start=start, end=None if penalty else end,
                  land=land, flight=_thin(flight), flight_s=secs,
                  roll=_thin(roll), lie_before=SURFACES.get(e.get("StartingSurface")),
                  lie_after=None if penalty else SURFACES.get(e.get("EndingSurface")),
                  to_pin_m=float(dist) if isinstance(dist, (int, float)) else None,
                  holed=not picked and (bool(sd.get("isHoled")) or e.get("HoleResult") == HOLED), penalty=penalty,
                  par=e.get("HolePar") if isinstance(e.get("HolePar"), int) else None,
                  penalty_kind=PENALTY_KINDS.get(pen), in_cup=not picked and bool(sd.get("isHoled")),
                  dropped=dropped and not picked, picked_up=picked,
                  ending_code=e.get("EndingSurface") if isinstance(e.get("EndingSurface"), int) else None,
                  club=CLUBS.get(e.get("ClubIndex")) if isinstance(e.get("ClubIndex"), int) else None,
                  landed_code=td if isinstance(td, int) and flight else None,
                  rock_kick=rock_kick(flight, land, roll) if flight and td == CONCRETE else None)
        out.append(t)
    return out


@dataclass
class PickBall:
    """A scramble ball the team picks from (Engine._file_pick_cards): who hit it, how far it lies from the
    pin and on what, or that a penalty followed it (no finish)."""
    name: str
    yards: float | None
    lie: str | None
    penalty: bool = False


def file_club(t: Track) -> str | None:
    """The club GSPro's file has for stroke `t`, as the booth would name it, or None where it can't say.
    GSPro writes ClubIndex (its club selection) when the ball comes to rest, not at impact
    (PlayerShotHistory), so it's the club selected then: a hole-out sets it to the putter (a chip-in
    reads PT), so a holed, dropped or picked-up stroke has none. A driver off the deck is taken as
    the booth takes the screen's (hud.deck_club: a 3-wood)."""
    if t.club is None or t.dropped or t.holed or t.in_cup or t.picked_up:
        return None
    return "3W" if t.club == "DR" and t.lie_before != "tee" and t.shot_number != 1 else t.club


def club_fix(t: Track, club: str | None) -> str | None:
    """The club GSPro's file has for stroke `t` (file_club) when the booth read none off the screen
    (`club`), else None: the screen's read is the club hit. The file's is the selection at rest (a
    chip-in's is the putter)."""
    return None if club else file_club(t)


def untracked(entries: list[dict], got: list[Track]) -> set[str]:
    """The ShotIDs of the file's entries that aren't strokes (`got`): a mulligan's taken-back stroke, a
    penalty's or a dropped ball's entry."""
    ids = {str(e["ShotID"]) for e in entries if isinstance(e, dict) and e.get("ShotID") is not None}
    return ids - {t.shot_id for t in got}


def _course_norm(s: str | None) -> str:
    s = (s or "").casefold()
    for tail in ("_gsp", "gsp"):
        s = s.removesuffix(tail)
    return "".join(ch for ch in s if ch.isalnum())


def course_fits(course_key: str | None, course: str | None) -> bool:
    """Whether GSPro's course key ("riviera_gsp") names the shots' course ("Riviera")."""
    k, c = _course_norm(course_key), _course_norm(course)
    return bool(k and c) and (k.startswith(c) or c.startswith(k))


def course_named(course_key: str | None, course: str | None, courses: Iterable[str] = ()) -> bool:
    """course_fits, unless the key is exactly another of the booth's `courses` ("augusta_national_par_3"
    is Augusta National Par 3's, not Augusta National's)."""
    k, c = _course_norm(course_key), _course_norm(course)
    if not (k and c):
        return False
    return c == k or not any(_course_norm(x) == k for x in courses) and course_fits(course_key, course)


def folder_is(course_key: str | None, folder: str | None) -> bool:
    """Whether GSPro's course key is the course folder `folder` ("balsams_gsp"): the folder the booth
    found the round's course card in is the course GSPro has loaded, whatever its listing calls it. Only
    case is ignored: "pine_valley_gsp" and "pinevalley_gsp" are two folders."""
    k, f = (course_key or "").strip().casefold(), (folder or "").strip().casefold()
    return bool(k and f) and k == f


def other_course(course_key: str | None, course: str | None, courses: Iterable[str] = (),
                 folder: str | None = None) -> bool:
    """Whether GSPro's course key is surely another course than `course`: with the course's GSPro folder
    known, any other folder's; else (by name) one of the booth's `courses` that isn't `course`
    (course_named). A key like no course's name can't be told apart by name."""
    if not course_key:
        return False
    if folder:
        return not folder_is(course_key, folder)
    if not course:
        return False
    courses = list(courses)
    return not course_named(course_key, course, courses) and any(course_fits(course_key, c) for c in courses)


def names_fit(gspro_name: str, player: str | None) -> bool:
    """Whether GSPro's short name ("Josh", "Josh M.") is the shots' player ("Josh Merritt"); two full
    names that differ past the first ("Alex Jones", "Alex Smith") are two players."""
    g, p = gspro_name.casefold().split(), (player or "").casefold().split()
    if not (g and p) or g[0] != p[0]:
        return False
    a, b = sorted((g[1:], p[1:]), key=len)
    if a and len(a) != len(b):   # (both full names: every word of the surname)
        return False
    return all(x == y or len(i := x.rstrip(".")) == 1 and y.startswith(i) or len(j := y.rstrip(".")) == 1
               and x.startswith(j) for x, y in zip(a, b))


LAUNCH_KEYS = ("sp", "el", "az", "ts", "sa")
LAUNCH_TOL = 0.006   # the log rounds each number to 2 places; the file has them whole


def same_launch(logged: dict, entry: dict) -> bool:
    """Whether a `LaunchExt Vars` line's numbers (rounded) are this entry's GhostData: the same ball."""
    return _launch_match(logged, launch_of(entry))


def ball_entries(logged: dict, entries: list) -> list[dict]:
    """The entries with a `LaunchExt Vars` line's ball (same_launch): its stroke, or a mulligan's taken-back
    one, never the copies GSPro adds of it when the hole ends (one per teammate in a scramble)."""
    copies = holed_copies(entries)
    return [e for i, e in enumerate(entries) if i not in copies and isinstance(e, dict) and same_launch(logged, e)]


def _launch_match(logged: dict, vals: dict | None) -> bool:
    return vals is not None and all(k in logged and k in vals and abs(logged[k] - vals[k]) <= LAUNCH_TOL
                                    for k in LAUNCH_KEYS)


def slot_players(credits: Iterable[tuple[int, dict]], entries: list) -> dict[int, str]:
    """GSPro's player index -> its PlayerName, from the shots GSPro's log credited to an index (its
    shooter's score line, after the ball stopped) with their launch numbers, each tied to the file's
    stroke with the same ball. An index whose shots name two players, a name two indices share, and a
    ball two players' entries share are left out: nothing's guessed."""
    # By ball speed in hundredths (within LAUNCH_TOL: the next one either side): a late round's file is
    # hundreds of strokes, checked against every shot credited.
    by_sp: dict[int, list[tuple[str, dict]]] = {}
    copies = holed_copies(entries)   # (a scramble's hole-out copies its ball onto every teammate)
    for i, e in enumerate(entries):
        if i not in copies and isinstance(e, dict) and e.get("PlayerName") and (vals := launch_of(e)) and "sp" in vals:
            by_sp.setdefault(round(vals["sp"] * 100), []).append((str(e["PlayerName"]), vals))
    votes: dict[int, set[str]] = {}
    for idx, launch in credits:
        if "sp" not in launch:
            continue
        k = round(launch["sp"] * 100)
        names = {n for b in (k - 1, k, k + 1) for n, vals in by_sp.get(b, ()) if _launch_match(launch, vals)}
        if len(names) == 1:
            votes.setdefault(idx, set()).update(names)
    # (a name voted in a slot another name was voted in too counts: a player who moved slots is in neither)
    taken: dict[str, int] = {}
    for idx, ns in votes.items():
        for name in ns:
            taken[name] = -1 if name in taken else idx
    return {idx: name for idx, ns in votes.items() if len(ns) == 1 and taken[name := next(iter(ns))] == idx}


def _of_round(entries: list, players: Iterable[str], speeds: list[float], course: str | None = None,
              courses: Iterable[str] = (), shot_ids: Iterable[str] = (), folder: str | None = None) -> bool:
    """Whether the file's strokes are the round's. Not when its course key is another course than the
    round's (other_course: another folder than `folder`, the round's GSPro course folder when known;
    else a course the booth knows, `courses`, other than the round's by name). Else, when the booth tied any of the round's shots to
    GSPro's strokes (`shot_ids`), when one of those is in it (GSPro's ShotIDs are its round's alone).
    Else when one of its players hit them and, when the booth recorded ball speeds, at least half of
    those are among them. A next round noticed late (even the same player's) has few strokes, mostly
    unlike the round's."""
    entries = [e for e in entries if isinstance(e, dict)]
    courses = list(courses)
    if any(other_course(e.get("CourseKey"), course, courses, folder) for e in entries):
        return False
    if ids := set(shot_ids):
        return any(str(e.get("ShotID")) in ids for e in entries if e.get("ShotID") is not None)
    names = {p.casefold() for p in players}
    if not any(isinstance(e, dict) and str(e.get("PlayerName") or "").casefold() in names for e in entries):
        return False
    got = [v["sp"] for _, e in swings(entries) if (v := launch_of(e))]
    # Each swing stands for one shot at most. Both in order, a shot takes the lowest swing still within
    # reach (the reach grows with speed), which matches as many as any pairing can.
    got, want, i, hits = sorted(got), sorted(speeds), 0, 0
    for sp in want:
        while i < len(got) and got[i] + max(0.6, 0.01 * got[i]) < sp:
            i += 1
        if i < len(got) and got[i] - max(0.6, 0.01 * got[i]) <= sp:
            i, hits = i + 1, hits + 1
    return not speeds or hits * 2 >= len(speeds)


def archive(src: Path, log_dir: str | Path, started: float, course: str | None, players: Iterable[str],
            speeds: Iterable[float] = (), keep: int = KEEP_ARCHIVES, *, courses: Iterable[str] = (),
            shot_ids: Iterable[str] = (), folder: str | None = None) -> Path | None:
    """Copy the round's file into log_dir/ARCHIVE_DIR as <start>-<course>.dat (the next round overwrites
    it), keeping the newest `keep`. `players` are the round's GSPro names, `speeds` the ball speeds the
    booth recorded in it, `courses` every course the booth has shots on, `shot_ids` GSPro's ShotIDs the
    booth tied the round's shots to, `folder` the round's GSPro course folder when known. None when there's no file of this round's to copy: missing, written before it
    started (well before, when there are speeds to match), unreadable (mid-write) after a few tries, or another round's (see _of_round)."""
    speeds = list(speeds)
    for attempt in range(ARCHIVE_READ_TRIES):
        if attempt:
            time.sleep(ARCHIVE_READ_WAIT_S)
        try:
            st = src.stat()
            data = src.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:   # GSPro holding it while it writes (a sharing violation on Windows)
            why = e
            continue
        # A while before the start can still be this round's (its strokes seen before the booth started
        # it), but only strokes the booth recorded can show that: without any, the last round's file.
        if st.st_mtime < started - (ARCHIVE_STALE_S if speeds else 0):
            return None
        try:
            entries = json.loads(data.decode("utf-8-sig"))
            break
        except ValueError as e:
            why = e
    else:
        log.warning("GSPro's round file stayed unreadable (mid-write?), not kept: %s", why)
        return None
    if not isinstance(entries, list) or not _of_round(entries, players, speeds, course, courses, shot_ids, folder):
        return None
    folder = Path(log_dir) / ARCHIVE_DIR
    stem = time.strftime("%Y-%m-%d-%H%M%S", time.localtime(started))
    if slug := re.sub(r"[^A-Za-z0-9]+", "-", course or "").strip("-")[:60]:
        stem += f"-{slug}"
    with _archiving:
        folder.mkdir(parents=True, exist_ok=True)
        # Two rounds started in the same second on the same course: "~" sorts the later one after.
        out, n = folder / f"{stem}.dat", 2
        while out.exists():
            out, n = folder / f"{stem}~{n}.dat", n + 1
        # Written aside and moved in whole, so a report made meanwhile (or a full disk) never sees half of it.
        part = out.with_suffix(".part")
        try:
            part.write_bytes(data)
            os.replace(part, out)
        finally:
            part.unlink(missing_ok=True)
        for old in newest_archives(log_dir)[keep:]:
            old.unlink(missing_ok=True)
    return out


def newest_archives(log_dir: str | Path) -> list[Path]:
    """The round files archive kept, newest first: named by when each round started."""
    return sorted((Path(log_dir) / ARCHIVE_DIR).glob("*.dat"), reverse=True)
