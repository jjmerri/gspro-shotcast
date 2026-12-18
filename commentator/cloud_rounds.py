"""Send this PC's rounds to RoundLocker Cloud, once paired (see roundlocker-cloud's docs/dev/thin-pc.md and
rounds-server.md).

Paired, the booth runs in the pairing's own cloud profile (cloud.locate), whose season file is bound
to the pairing as it's made (`bind`): every round record in it is that pairing's and goes up,
and nothing goes up from a file bound to another pairing, or to none.

A round is sent ONCE, when it's done: finished or abandoned, and quiet (what it would send hasn't
changed for QUIET_S, or CEILING_S after it was first seen over, whatever), as one body of its rows, with
the booth's decision as a hint (`round.league`, cloud_league.hint: the league and week it picked from the
account's leagues, or "not a league round"; none when it couldn't decide, or had no league to decide
by; for a round the players were asked about and nobody answered, "unanswered", only to a server
whose sync listed it, and once more without it should the server refuse it all the same: `_send`).
The cloud decides a round's league: it takes the booth's first decision only where nothing better
is known (roundlocker-cloud's league-setup.md, "Which league a round counts for"). From then on the round is
the cloud's: nothing that changes here afterwards (a startup repair, a round GSPro takes up again)
is sent, and corrections are made in the cloud.

The round's bytes are built as it is sent and nothing of a try is kept: the cloud takes a round
once and keeps the first it gets, so a retry, after a crash too, simply sends the round as it is
then. It counts as sent only on the cloud's own answer: JSON, `stored` (201), `duplicate` (200: it
had these bytes' content already) or `round_final` (409: it has the round as it was first sent).
Anything else is tried again, each time after a longer wait (an hour at most): a proxy's page or a
server error ends that look at the queue; the API's own refusal of one round (too big, not a round
body, another bay's) is kept as the round's error and shown (`cloud status`), tried again a day
later (MAX_REFUSALS times by one app version, then left behind till an update or `cloud upload
--retry-refused`), and the rounds after it go meanwhile. Nothing is deleted here: a sent round's
rows stay on this PC till a later day's booth start, when cloud_history.forget drops them if they're as sent (`sent_rows`) and the booth's
history file holds them (its record and its row here stay, so it's never thought unsent).

Only rounds go up. A practice stretch (what the booth stored outside any round: shots on a course
with no round on, and what it said) stays on this PC: it is never sent, never counted as waiting, and
never holds up an unpair. (Its shots are dropped once it's cloud_history.PRACTICE_DAYS old: the cloud
never has them.) (The booth can still move a stretch's rows into the round that follows, so
a stretch isn't settled the way a round is; range sessions may be sent one day, as their own thing.)

The queue (cloud_uploads) is kept in the profile's season.db, made the first time it's used.

No time of day is kept or compared here. Every wait (a round's quiet, the ceiling, a retry, a wait
the API asks for) is counted in elapsed seconds by the run that's uploading (`Pace`: the booth's
loop, or one `cloud upload`), so nothing depends on the PC's clock, or on it being put right.
A run that starts counts afresh: a round waits out its quiet again, and a retry is tried at once.
"""
from __future__ import annotations

import base64
import functools
import gzip
import hashlib
import io
import json
import re
import logging
import secrets
import sqlite3
import subprocess
import time
from time import monotonic as _monotonic
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from roundlocker_scoring import replay
from roundlocker_scoring.handicap import TEAM_BALL

from . import cloud_league
from .stored_stats import _hole


log = logging.getLogger(__name__)

FORMAT = 1                 # the body's format (roundlocker-cloud's contract/round-body-v1.schema.json)
RETRY_BASE_S = 30.0
RETRY_MAX_S = 3600.0
REFUSED_S = 86400.0        # how long a round the API refused waits for its next try
MAX_REFUSALS = 7           # refusals of one round by one app version before it isn't tried again

TABLES = """
CREATE TABLE IF NOT EXISTS cloud_uploads (
    uuid TEXT PRIMARY KEY,                 -- the round record's
    revision INTEGER NOT NULL DEFAULT 0,   -- 1 once the cloud has the round (a round is sent once), else 0
    error TEXT,                            -- why the last try didn't end with the cloud having it
    tries INTEGER NOT NULL DEFAULT 0,      -- failed tries so far (how long the next waits: Pace.retry)
    refusals INTEGER NOT NULL DEFAULT 0,   -- of those, the API's own refusals (MAX_REFUSALS: no more tries)
    refused_by TEXT,                       -- the app version they were counted by (another starts afresh)
    sent_rows TEXT                         -- its rows as the body sent was read from them (`rows_of`); NULL
                                           -- when the cloud kept an earlier build (round_final): not known
);
CREATE TABLE IF NOT EXISTS cloud_claim_codes (   -- a player's code to claim a round with (claim_codes)
    uuid TEXT NOT NULL,                    -- the round record's
    slot_id TEXT NOT NULL,
    code TEXT NOT NULL,                    -- made once and kept: the round's body carries its hash
    PRIMARY KEY (uuid, slot_id)
);
CREATE TABLE IF NOT EXISTS cloud_tenant (  -- what the cloud last said of the pairing's tenant (note_tenant)
    one INTEGER PRIMARY KEY CHECK (one = 1),
    venue INTEGER NOT NULL,                -- 1: a venue (its bays show claim cards), 0: a home tenant
    at REAL NOT NULL
);
"""
PAIRING = """
CREATE TABLE IF NOT EXISTS cloud_pairing (   -- the pairing this season file's rounds are for (bind)
    one INTEGER PRIMARY KEY CHECK (one = 1),
    api TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    bound_at REAL NOT NULL
)"""


THROTTLE_DEFAULT_S = 300.0   # a 429 with no Retry-After
THROTTLE_MAX_S = 86400.0     # (the API's longest allowance is a day's)



# When a round is done, and so sent. A round goes to RoundLocker Cloud once, and nothing that changes
# here afterwards follows it, so it waits till the booth has stopped adding to it: it has ended, and
# what would be sent hasn't changed for QUIET_S (no shot or line added, no shot's data changed),
# as the uploader has watched it (Pace: elapsed seconds, not the time of day).
# "What would be sent" is the body itself, less the two columns that say when a line was spoken
# (lines.aired_at, aired_seconds: filled as the sign-off airs, up to a minute and a half after the
# round, for this PC's own highlight cuts). A round goes once it's known what was said, not once
# it has been said: the claim cards are up the moment a round ends, so the round should be on the
# cloud soon after. (The record's own change counter, round_records.gen, can't be used: airing a
# line moves it.) Measured on a booth's logs (212 shots, 4 rounds): GSPro's round-file data for a shot
# lands within 20 s of it (median 7), a round is declared over 5 to 14 s after its last shot, and the
# closer is written about 7 s after that. CEILING_S after the uploader first saw it over (within
# cloud_booth.DRAIN_S of its end) a round goes whatever is still changing, so one can't be held back for good. What comes later stays on this PC: a closer that
# takes longer than QUIET_S to be written, the air times of the last lines, and what the round file
# gives after the ceiling (it can give a stroke up to store.FILE_END_DUE_S = 600 s after it: a
# pick-up on the last hole, say).
QUIET_S = 30.0
CEILING_S = 180.0


class Pace:
    """What one run of the uploader (the booth's loop, or one `cloud upload`) remembers between its
    looks at the queue, timed in elapsed seconds on its own clock (time.monotonic), never by the
    time of day: when it first saw each finished round, what that round would send and since when
    that has stood, when a failed round is next tried, and how long the API said to wait. None of
    it is kept on disk: another run starts afresh."""

    def __init__(self) -> None:
        self.seen: dict[str, float] = {}               # round -> when this run first saw it over
        self.stood: dict[str, tuple[str, float]] = {}  # round -> (what it would send: _signature; since when)
        self.retry: dict[str, float] = {}              # round -> not tried again before
        self.hold: float | None = None                 # nothing at all is sent before (the API's 429)
        # The server takes an `unanswered` league hint: its last sync listed it (set by each drain),
        # and it hasn't refused one this run (a server rolled back since: _send). Either moving
        # changes what an asked, unanswered round would send, so a round still waiting out its
        # quiet starts it again (a delay only: the ceiling still holds).
        self.hint_unanswered = False
        self.unanswered_refused = False

    @property
    def unanswered(self) -> bool:
        """A round asked about and not answered goes up with its `unanswered` hint (cloud_league.hint)."""
        return self.hint_unanswered and not self.unanswered_refused

    def clock(self) -> float:
        return _monotonic()

    def note(self, uuid: str, sig: str) -> None:
        """A look at a finished round: one first seen, or that would now send something else,
        stands from now."""
        now = self.clock()
        self.seen.setdefault(uuid, now)
        if uuid not in self.stood or self.stood[uuid][0] != sig:
            self.stood[uuid] = (sig, now)

    def ready(self, uuid: str, settle: float) -> bool:
        """Done: quiet for QUIET_S as last looked at, or `settle` (the ceiling) since first seen over."""
        if uuid not in self.seen:
            return False
        now = self.clock()
        return now - self.seen[uuid] >= settle or now - self.stood[uuid][1] >= QUIET_S

    def held(self) -> float:
        """Seconds still to wait before anything is sent (0: none)."""
        return 0.0 if self.hold is None else max(0.0, self.hold - self.clock())

    def waits(self, uuid: str) -> bool:
        """Whether a round that failed is still waiting for its next try."""
        return uuid in self.retry and self.retry[uuid] > self.clock()

    def only(self, uuids: set[str]) -> None:
        """Forget every round but these (the ones over and not sent): one sent, gone, or taken up
        again is seen anew if it comes back."""
        for kept in (self.seen, self.stood, self.retry):
            for uuid in set(kept) - uuids:
                del kept[uuid]



class Blocked(Exception):
    """The cloud refuses every upload from this PC for now; the message says why."""


class NotThisPairing(Exception):
    """The season file isn't bound to this pairing: nothing is sent from it."""


@dataclass
class Drained:
    sent: list[str] = field(default_factory=list)       # record uuids the cloud has (acknowledged now)
    settling: int = 0                                    # over, and not done yet (still changing, or just seen)
    waiting: int = 0                                     # left for a later try (the network, a refusal, an odd answer)


def connect(db_path: str) -> sqlite3.Connection:
    """The season file (which must exist), with the cloud's tables. Autocommit, each commit synced to
    disk."""
    db = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=rw", uri=True, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous = FULL")
    db.executescript(TABLES)
    # (columns added since the table was first made; another process may be adding them just now)
    for name, kind in (("sent_rows", "TEXT"), ("refusals", "INTEGER NOT NULL DEFAULT 0"), ("refused_by", "TEXT")):
        if name not in {r[1] for r in db.execute("PRAGMA table_info(cloud_uploads)")}:
            try:
                db.execute(f"ALTER TABLE cloud_uploads ADD COLUMN {name} {kind}")
            except sqlite3.OperationalError:
                if name not in {r[1] for r in db.execute("PRAGMA table_info(cloud_uploads)")}:
                    raise
    db.execute(PAIRING)
    return db


def rows_of(db: sqlite3.Connection, uuid: str) -> str:
    """How many shots, side rows and cards a round record has, and the newest of each: what tells a round
    that gained rows since it was sent (taken up again and played on, its cards written again) from one
    that's as the cloud has it (cloud_history.forget drops only that). An edit to a row's values doesn't
    move it: a startup repair of a card's stats is still the round the cloud has."""
    return json.dumps([list(db.execute(f"SELECT COUNT(*), MAX(id) FROM main.{t} WHERE {c} = ?", (uuid,)).fetchone())
                       for t, c in (("shots", "record_uuid"), ("rounds", "round_uuid"),
                                    ("player_rounds", "round_uuid"))])


@contextmanager
def _txn(db: sqlite3.Connection, mode: str = "") -> Iterator[None]:
    db.execute(f"BEGIN {mode}")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def bind(db_path: str, key: tuple | list) -> None:
    """Bind a season file to a pairing (cloud.folder_key: its API, tenant and device), as its data
    folder is made. Once bound, it's bound for good."""
    db = connect(db_path)
    try:
        with _txn(db, "IMMEDIATE"):
            got = bound(db)
            if got is not None and got != tuple(key):
                raise NotThisPairing(f"{db_path} is already bound to another RoundLocker Cloud pairing")
            db.execute("INSERT OR IGNORE INTO cloud_pairing (one, api, tenant_id, device_id, bound_at) "
                       "VALUES (1, ?, ?, ?, ?)", (*key, time.time()))
    finally:
        db.close()


def bound(db: sqlite3.Connection) -> tuple | None:
    """The pairing (API, tenant, device) a season file is bound to, or None."""
    row = db.execute("SELECT api, tenant_id, device_id FROM cloud_pairing WHERE one = 1").fetchone()
    return tuple(row) if row else None


# Bodies


def claim_codes(db: sqlite3.Connection, uuid: str) -> dict[str, str]:
    """A code for each of a round's players, by slot: what a customer at a venue claims the round with
    (roundlocker-cloud's docs/dev/claims.md; the bay's cards, cloud_cards, show it as a QR). Made here,
    once, when first asked for, and kept with the round: its body carries each code's hash
    (`slots[].claim_hash`), and the cloud keeps the first hash it's sent, so a code must never change.
    Made for every round: a tenant that isn't a venue ignores the hashes. Not inside a transaction of
    the caller's."""
    with _txn(db, "IMMEDIATE"):
        for (slot,) in db.execute("SELECT slot_id FROM round_slots WHERE round_uuid = ?", (uuid,)).fetchall():
            db.execute("INSERT OR IGNORE INTO cloud_claim_codes (uuid, slot_id, code) VALUES (?, ?, ?)",
                       (uuid, slot, secrets.token_urlsafe(16)))
        return {r["slot_id"]: r["code"] for r in
                db.execute("SELECT slot_id, code FROM cloud_claim_codes WHERE uuid = ?", (uuid,))}


def note_tenant(db_path: str, key: tuple | None, venue: bool) -> None:
    """Keep what the cloud last said of the pairing's tenant (`claim_cards` in its answer about this PC:
    a venue's bays show them), for cloud_history.forget: a venue's sent rounds go from this PC once their
    day is over. Only in a season file bound to `key` (None: not checked)."""
    db = connect(db_path)
    try:
        with _txn(db, "IMMEDIATE"):
            if key is not None and bound(db) != tuple(key):
                raise NotThisPairing(f"{db_path} isn't bound to this pairing")
            db.execute("INSERT INTO cloud_tenant (one, venue, at) VALUES (1, ?, ?) ON CONFLICT (one) DO UPDATE"
                       " SET venue = excluded.venue, at = excluded.at", (int(venue), time.time()))
    finally:
        db.close()


def claim_hash(code: str) -> str:
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def _rows(db: sqlite3.Connection, query: str, *args: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in db.execute(query, args)]


def _without(row: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in keys}


# The cloud's limits (its roundbody.py and rounds.py): a track of more points, or more tags, isn't
# sent; a round over either size goes without its heaviest optional parts (encode).
MAX_POINTS = 5_000
MAX_TAGS = 50
MAX_TEES, MAX_TEE_NAME = 32, 50      # a course card's tees, and a tee's name
MAX_COURSE_YARDS, MAX_COURSE_HOLES = 100_000, 200   # a tee box's whole-course length, and its holes
MAX_TEXT = 4_000                   # a line's text (longer is cut: the scores must still go)
MAX_BODY = 4 * 1024 * 1024         # compressed
MAX_INFLATED = 32 * 1024 * 1024    # as JSON
_SHOT_FLAGS = ("is_putt", "attributed", "is_league", "is_tournament", "mulligan", "shared_ball", "picked")
_CARD_FLAGS = ("is_league", "is_tournament", "complete")


def _wire(row: dict[str, Any], *drop: str, flags: tuple[str, ...] = (), holes: tuple[str, ...] = (),
          lists: tuple[str, ...] = (), most: int = MAX_POINTS, dates: tuple[str, ...] = ()) -> dict[str, Any]:
    """A table's row as the cloud's format has it (its contract/round-body-v1.schema.json): without
    the `drop` columns, the 0/1 `flags` as true/false, the columns kept as JSON text as what they
    hold (`holes`: a hole number -> whole number map; `lists`: a list of at most `most`), and an
    empty `dates` column as not known. What can't be read is sent as not known (null), never as
    text, nor as a guess: a flag that's neither 0 nor 1 isn't made true."""
    out = _without(row, *drop)
    for k in flags:
        v = out.get(k)
        out[k] = None if isinstance(v, bool) or v not in (0, 1) else v == 1
    for k in holes:
        out[k] = _holes(out.get(k))
    for k in lists:
        out[k] = _list(out.get(k), most)
    for k in dates:
        out[k] = out.get(k) or None
    return out


def _loads(text: Any) -> Any:
    try:
        return json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None


def _holes(text: Any) -> dict[str, int] | None:
    data = _loads(text)
    if not isinstance(data, dict):
        return None
    # (a hole's number as it's written, "7": not "07" as well, which would be the same hole twice)
    return {k: v for k, v in data.items()
            if isinstance(k, str) and k.isascii() and k.isdigit() and k == str(int(k))
            and isinstance(v, int) and not isinstance(v, bool)}


def _list(text: Any, most: int = MAX_POINTS) -> list | None:
    data = _loads(text)
    return data if isinstance(data, list) and len(data) <= most else None


# One ball between partners (handicap_index.SHARED_BALL): a team that played it has one card.
_SHARED_BALL = ("scramble", "alternate")


def _legacy_team(slots: list[dict[str, Any]], cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`slots`, with an old team's players put on its card's side. Before the booth recorded who was on
    a side (`rounds.players`), a one-ball team's card was filed under the team's name ("Dylan & Mom"),
    which no player is called, so the migration (round_record.reconcile) left its players with no side
    and the card went nowhere. When exactly one such card is in the round (shared-ball format, no
    players listed, a side no slot has), the unsided legacy players its label names (their name, or its
    first word: "Dan" in "Dan and Derek") are its players. One it doesn't name stays a side of one: they
    may not have been on the team (one who left before scoring a hole has no card of their own, nor
    does a misread name), and the cloud keeps a round as first sent."""
    labelled = {s["side"] for s in slots if s["side"] is not None}
    orphans = {c["side"] for c in cards
               if c["side"] not in labelled and c.get("players") is None and c.get("format") in _SHARED_BALL}
    if len(orphans) != 1:
        return slots
    (team,) = orphans
    words = set(re.split(r"[^\w']+", str(team).lower())) - {"", "and"}

    def named(name: Any) -> bool:
        n = str(name or "").strip().lower()
        return bool(n) and (n in words or n.split()[0] in words)

    members = {s["slot_id"] for s in slots
               if s["side"] is None and s.get("matched_by") == "legacy" and named(s.get("name"))}
    return [s | {"side": team} if s["slot_id"] in members else s for s in slots]


def _sides(slots: list[dict[str, Any]]) -> tuple[list[str], dict[str, str]]:
    """(each slot's side key, in order; side label -> its key). The players under one label are one
    side; a player with no label is a side of one. A side's key is made from its players' slot ids,
    so it's the same however often the body is built, and needs nothing kept in the season file. The
    cloud ties a side's card to its players by this key, never by the label (which is made of names)."""
    members: dict[Any, list[str]] = {}
    for s in slots:
        members.setdefault(s["side"] if s["side"] is not None else ("alone", s["slot_id"]), []).append(s["slot_id"])
    key = {group: hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()[:16] for group, ids in members.items()}
    keys = [key[s["side"] if s["side"] is not None else ("alone", s["slot_id"])] for s in slots]
    return keys, {group: k for group, k in key.items() if isinstance(group, str)}


def _course_card(tees: list[dict[str, Any]], folder: str | None,
                 lengths: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """The course's own card as GSPro's course files have it (kept in course_tees as each course is
    loaded): par and stroke index by hole, each tee's rating, slope and yards by hole. A league's results in the
    cloud put a player's strokes on the holes by it. `folder`: GSPro's folder for the course when
    its round file named it (the round was surely played from it); None when the card was found by
    the course's name alone. `lengths`: the course's tee_lengths rows, each tee box's whole-course
    length from its course file (GKD), which the round page shows beside the tee played, as this
    PC's stats page does. None for a course with no card and no lengths."""
    # (a box's length as the cloud's format holds it; '' is the row saying the file had none)
    boxes = [{"tee": str(t["tee"])[:MAX_TEE_NAME], "yards": t["yards"], "holes": t["holes"]} for t in lengths or []
             if t["tee"] and all(isinstance(t[k], int) and not isinstance(t[k], bool) for k in ("yards", "holes"))
             and 0 < t["yards"] <= MAX_COURSE_YARDS and 0 < t["holes"] <= MAX_COURSE_HOLES][:MAX_TEES]
    if not tees and not boxes:
        return None
    first = tees[0] if tees else {"par": None, "hole_index": None}   # (par and index: the same on every tee's row)
    return {
        "folder": folder,
        "par": _holes(first["par"]), "index": _holes(first["hole_index"]),
        "lengths": boxes,
        # (As many, and names as long, as the cloud's format takes: a course file's odd tee mustn't
        # cost the round its upload.)
        "tees": [{"name": str(t["tee"])[:MAX_TEE_NAME], "rating": t["rating"], "slope": t["slope"],
                  # each hole's length from it: the cloud picks the tee a round was played from by them,
                  # as the booth's handicap index does (a yardage the cloud's format can't hold is left out)
                  "yards": {h: y for h, y in (_holes(t.get("yards")) or {}).items() if 0 < y <= 1000}}
                 for t in tees[:MAX_TEES]],
    }


def body(db: sqlite3.Connection, uuid: str, unanswered: bool = False) -> tuple[dict[str, Any], int] | None:
    """A record's v1 body and the gen it was read at, or None if the record is gone. Local integer ids
    become uids or are dropped. The round's league is the booth's decision, as a hint the cloud may
    take or not (cloud_league.hint); none when it had none to make (`unanswered`: the server takes
    a hint that the players were asked and didn't answer).

    A player is named in one place, their slot (erasing an account in the cloud takes the name from
    its slot). So a shot and a card say whose they are by `slot_id` alone, with no `player`, and a
    scorecard doesn't list its side's `players`: every slot and every scorecard carries its side's key
    (`side_id`, _sides). Not sent either: what only this PC's own pages use
    (a shot's raw launch-monitor message, what a track replaced, the row-level left-out and
    excluded marks, which `edit` carries, and the record's change counters)."""
    with _txn(db):   # (one snapshot: a record's rows and its gen read together)
        rec = db.execute("SELECT * FROM round_records WHERE uuid = ?", (uuid,)).fetchone()
        if rec is None:
            return None
        rec = dict(rec)
        dataset = db.execute("SELECT dataset_id FROM meta").fetchone()[0]
        session = db.execute("SELECT id, started_at, date FROM sessions WHERE id = ?",
                             (rec["session_id"],)).fetchone()
        shots = _rows(db, "SELECT * FROM shots WHERE record_uuid = ? ORDER BY ts, id", uuid)
        uid_of = {s["id"]: s["uid"] for s in shots}
        tracks = _rows(db, "SELECT t.* FROM shot_tracks t JOIN shots s ON s.id = t.shot_id "
                           "WHERE s.record_uuid = ? ORDER BY t.shot_id", uuid)
        lines = _rows(db, "SELECT * FROM lines WHERE record_uuid = ? ORDER BY ts, id", uuid)
        cards = _rows(db, "SELECT * FROM rounds WHERE round_uuid = ? ORDER BY id", uuid)
        weeks = _rows(db, "SELECT w.* FROM week_results w JOIN rounds r ON r.id = w.round_id "
                          "WHERE r.round_uuid = ? ORDER BY w.id", uuid)
        players = _rows(db, "SELECT * FROM player_rounds WHERE round_uuid = ? ORDER BY id", uuid)
        slots = _rows(db, "SELECT * FROM round_slots WHERE round_uuid = ? ORDER BY seat, slot_id", uuid)
        codes = {r["slot_id"]: r["code"] for r in
                 db.execute("SELECT slot_id, code FROM cloud_claim_codes WHERE uuid = ?", (uuid,))}
        tees = _rows(db, "SELECT * FROM course_tees WHERE course = ? COLLATE NOCASE ORDER BY tee", rec["course"])
        lengths = _rows(db, "SELECT tee, yards, holes FROM tee_lengths WHERE course = ? COLLATE NOCASE ORDER BY tee",
                        rec["course"])
        folder = db.execute("SELECT folder FROM round_folders WHERE record_uuid = ?", (uuid,)).fetchone()
        league = cloud_league.hint(db, uuid, slots, unanswered)   # (the booth's decision, kept with the record)
        layouts = _rows(db, "SELECT * FROM hole_layouts WHERE course IN (SELECT DISTINCT course FROM shots"
                            " WHERE record_uuid = ?) COLLATE NOCASE ORDER BY id", uuid)
        # (The next round's first shot in the same sessions: a layout logged after it is that round's.)
        until = db.execute("SELECT MIN(ts) FROM shots WHERE session_id IN (SELECT session_id FROM shots WHERE"
                           " record_uuid = ?) AND ts > (SELECT MAX(ts) FROM shots WHERE record_uuid = ?)"
                           " AND record_uuid IS NOT ?", (uuid, uuid, uuid)).fetchone()[0]
    slots = _legacy_team(slots, cards)
    keys, side_of = _sides(slots)
    card_side = {c["id"]: c["side"] for c in cards}
    # One card a side: its last (a booth that stopped between writing a round's cards and marking it
    # over writes them again when the round is finished; the cloud takes one card for a side).
    last = {c["side"]: c["id"] for c in cards}
    cards = [c for c in cards if last[c["side"]] == c["id"]]
    for c in cards:
        if c["side"] not in side_of:   # (a card none of the round's players is on: nobody's to file)
            log.warning("RoundLocker Cloud: round %s: the card for %r has no player in the round; not sent", uuid, c["side"])
    flags = cards + shots
    mark = ("tournament" if any(r.get("is_tournament") for r in flags)
            else "league" if any(r.get("is_league") for r in flags)
            else "practice" if rec["kind"] == "practice" else None)
    return {
        "format": FORMAT,
        "dataset_id": dataset,
        "round": _without(rec, "uuid", "session_id", "gen", "finishes_gen")
        | {"id": uuid, "session": dict(session) if session else None, "league_id": None, "league": league},
        # (A slot's claim code goes as its hash; made before a finished round is looked at: _watch.)
        "slots": [_without(s, "round_uuid") | {"side_id": key}
                  | ({"claim_hash": claim_hash(codes[s["slot_id"]])} if s["slot_id"] in codes else {})
                  for s, key in zip(slots, keys)],
        "shots": [_wire(s, "id", "session_id", "record_uuid", "player", "raw", "left_out", "excluded",
                        flags=_SHOT_FLAGS, lists=("tags",), most=MAX_TAGS) for s in shots],
        "shot_tracks": [_wire(t, "shot_id", "was", lists=("flight", "roll")) | {"shot_uid": uid_of[t["shot_id"]]}
                        for t in tracks],
        "lines": [_without(ln, "id", "session_id", "record_uuid", "shot_id", "excluded")
                  | {"shot_uid": uid_of.get(ln["shot_id"])}
                  | ({"text": ln["text"][:MAX_TEXT]} if isinstance(ln["text"], str) else {}) for ln in lines],
        "scorecards": [_wire(c, "id", "session_id", "round_uuid", "players", "excluded", flags=_CARD_FLAGS,
                             holes=("scores", "hole_pars"), dates=("date",)) | {"side_id": side_of[c["side"]]}
                       for c in cards if c["side"] in side_of],
        "player_rounds": [_wire(p, "id", "session_id", "round_uuid", "player", "excluded", flags=_CARD_FLAGS,
                                holes=("scores", "hole_pars")) | {"penalties": _penalties(p, shots)} for p in players],
        "week_results": [_wire(w, "id", "round_id", "gross", "team_id", "flight", holes=("holes",))
                         | ({"side_id": side_of[card_side[w["round_id"]]]} if card_side.get(w["round_id"]) in side_of
                            else {}) for w in weeks],
        "edit": {"excluded": any(c["excluded"] for c in cards), "mark": mark,
                 "left_out": [s["uid"] for s in shots if s["left_out"]]},
        "course_card": _course_card(tees, folder["folder"] if folder else None, lengths),
        "hole_layouts": _hole_layouts(layouts, shots, until),
    }, rec["gen"]


def _penalties(card: dict[str, Any], shots: list[dict[str, Any]]) -> int | None:
    """A player's penalty strokes, as the booth counts a side's (Round.side_stats): the gaps in their
    ball's stroke numbers on the holes their card scored, but not a gap that's a stroke the record
    lacks (one next to the green). The store keeps no player's own count. None when their strokes are
    a team's ball (a one-ball format, or GSPro's copied team scores) or the card scored no hole; a hole
    with a stroke whose number wasn't read, read twice or past its score isn't counted (which stroke
    is missing isn't known)."""
    mine = [s for s in shots
            if (s["slot_id"] == card["slot_id"] if card["slot_id"] else s["player"] == card["player"])]
    scored = _holes(card["scores"])
    if card["fmt"] in TEAM_BALL or any(s["shared_ball"] for s in mine) or not scored:
        return None
    by_hole: dict[int, list[dict[str, Any]]] = {}
    for s in mine:
        if not s["mulligan"] and s["outcome"] != "gimme" and (number := _hole(s["hole"])[0]) is not None \
                and str(number) in scored:
            by_hole.setdefault(number, []).append(s)
    count = 0
    for number, rows in by_hole.items():
        numbers = [r["shot_number"] for r in rows]
        # (a stroke past the hole's score: one misread, from another hole)
        if not all(numbers) or len(set(numbers)) < len(numbers) or max(numbers) > scored[str(number)]:
            continue
        rows.sort(key=lambda r: r["shot_number"])
        count += sum(b["shot_number"] - a["shot_number"] - 1 for a, b in zip(rows, rows[1:])
                     if b["shot_number"] - a["shot_number"] > 1 and not _lacks_one(a, b))
    return count


def _lacks_one(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """A gap between two strokes that's one the record lacks, not a penalty (_missing_between), by
    their lies where known: a putter off the green (from the fringe into water) can be a penalty."""
    return (a["lie_after"] == "green" if a["lie_after"] else bool(a["is_putt"])) \
        or (b["lie_before"] == "green" if b["lie_before"] else bool(b["is_putt"]))


def _point(x: Any, z: Any) -> list[float] | None:
    return [x, z] if isinstance(x, (int, float)) and isinstance(z, (int, float)) else None


def _hole_layouts(layouts: list[dict[str, Any]], shots: list[dict[str, Any]],
                  until: float | None = None) -> list[dict[str, Any]]:
    """Each hole the round played, as its replay is drawn (roundlocker_scoring.replay._layout_for, as
    the booth's own page picks them): the tee (this round's, else the course's latest), this round's
    pin (none for a round quit before GSPro logged it: the cloud estimates it as the booth does), the
    course designer's aim point, par and tee box. World metres, x and z (the map from above)."""
    holes: dict[int, list[dict[str, Any]]] = {}
    for s in shots:
        if (m := replay._HOLE.match(s.get("hole") or "")) is not None:
            holes.setdefault(int(m.group(1)), []).append(s)
    sessions = {s["session_id"] for s in shots}   # (all the round's: a booth restarted mid-round starts another)
    out = []
    for hole, rows in sorted(holes.items()):
        this, any_ = replay._layout_for(layouts, rows[0]["course"], hole, sessions, rows[0]["ts"], rows[-1]["ts"], until)
        lo = this or any_
        if lo is None:
            continue
        out.append({"hole": hole, "par": lo["par"], "tee_box": ((this or {}).get("tee_box") or None) and this["tee_box"][:MAX_TEE_NAME],
                    "tee": _point(any_["tee_x"], any_["tee_z"]) if any_ else None,
                    "pin": _point(this["pin_x"], this["pin_z"]) if this else None,
                    "waypoint": _point(lo["wp_x"], lo["wp_z"])})
    return out


def _json(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()


def encode(b: dict[str, Any]) -> bytes:
    """The bytes sent for a round: gzip with no timestamp, so building it again gives the same bytes.

    A round too big for the cloud (MAX_BODY compressed, MAX_INFLATED as JSON) goes without its
    heaviest optional parts, in the order the cloud's API gives, till it fits: the tracks' flight and
    roll paths, then the tracks, then the commentary, then the tees' yards. The scores, cards and shots always go; one
    still too big is sent whole, and the cloud says so (413)."""
    out = dict(b)
    lighter = (
        lambda: out.update(shot_tracks=[t | {"flight": None, "roll": None} for t in out["shot_tracks"]]),
        lambda: out.update(shot_tracks=[]),
        lambda: out.update(lines=[]),
        # (the tees' yards: the cloud then picks a round's tee by its length, as with no layout)
        lambda: out.update(course_card=out["course_card"] and {
            **out["course_card"], "tees": [{k: v for k, v in t.items() if k != "yards"} for t in out["course_card"]["tees"]]}),
    )
    whole = None
    for drop in (None, *lighter):
        if drop is not None:
            drop()
        data = _json(out)
        packed = gzip.compress(data, mtime=0)
        whole = whole or packed
        if len(data) <= MAX_INFLATED and len(packed) <= MAX_BODY:
            if drop is not None:
                log.warning("RoundLocker Cloud: round %s is too big whole; sent without some of its tracks or commentary",
                            out["round"].get("id"))
            return packed
    return whole


# Draining the queue


def _signature(b: dict[str, Any]) -> str:
    """A hash of what a round would send, less when its lines were spoken: what has to stand still for
    QUIET_S before the round goes."""
    lines = [_without(ln, "aired_at", "aired_seconds") for ln in b["lines"]]
    return hashlib.sha256(_json(b | {"lines": lines})).hexdigest()


# Rounds that are over and not on the cloud, oldest first: what a drain looks at. One the cloud has
# is never sent again, whatever changes here afterwards.
_OVER = f"""SELECT r.uuid FROM round_records r LEFT JOIN cloud_uploads u ON u.uuid = r.uuid
           WHERE r.kind = 'round' AND r.state != 'in_progress' AND COALESCE(u.revision, 0) = 0
             AND (COALESCE(u.refusals, 0) < {MAX_REFUSALS} OR u.refused_by IS NOT ?)
           ORDER BY r.started_at, r.uuid"""


def _watch(db: sqlite3.Connection, pace: Pace, rows: list[sqlite3.Row]) -> set[str]:
    """Look at each finished round, and note whether what it would send has changed since it was
    last looked at: what its quiet is measured from (Pace.ready). Returns the rounds that can't be
    built (left unsent, and shown as behind): one of those mustn't hold up the others."""
    pace.only({r["uuid"] for r in rows})
    bad = set()
    for r in rows:
        if pace.waits(r["uuid"]):
            continue   # (not sent before its wait is over: looked at again then, as it's built)
        try:
            claim_codes(db, r["uuid"])   # (before its body is first read: the hashes are part of it)
            got = body(db, r["uuid"], pace.unanswered)
            if got is not None:
                pace.note(r["uuid"], _signature(got[0]))
        except Exception:   # noqa: BLE001 - a damaged row, a value that can't be sent
            log.warning("RoundLocker Cloud: round %s can't be read to send", r["uuid"], exc_info=True)
            bad.add(r["uuid"])
    return bad


def _build(db: sqlite3.Connection, uuid: str, pace: Pace, settle: float) -> bytes | None:
    """The round's bytes to send now, built as it is sent (a round is sent once and the cloud keeps
    the first it gets, so nothing is gained by keeping them between tries). None if there's nothing
    to send yet: the record is gone, it isn't a done round any more (checked on the very body that's
    built: a round the booth took up again since the queue was looked at isn't sent in progress), or
    it says something else than when it was last looked at (its quiet starts again, from now, unless
    the ceiling has passed)."""
    claim_codes(db, uuid)   # (for a player who joined since it was last looked at: every slot sent has its hash)
    rows = rows_of(db, uuid)   # (before the body is read: a row written in between is one the marker hasn't)
    got = body(db, uuid, pace.unanswered)
    if got is None:
        return None
    b = got[0]
    if any("claim_hash" not in s for s in b["slots"]):
        return None   # (a player who joined in the instant since the codes were made: built at the next look)
    pace.note(uuid, _signature(b))
    if b["round"]["kind"] != "round" or b["round"]["state"] == "in_progress" or not pace.ready(uuid, settle):
        return None
    db.execute("INSERT OR IGNORE INTO cloud_uploads (uuid) VALUES (?)", (uuid,))
    db.execute("UPDATE cloud_uploads SET sent_rows = ? WHERE uuid = ?", (rows, uuid))   # (the last build is the one sent)
    return encode(b)


def _backoff(db: sqlite3.Connection, uuid: str, pace: Pace, error: str, refused: bool = False) -> bool:
    """Not sent: when it's tried again. A failure to reach the cloud waits longer each time, an hour
    at most. `refused` (a no to this round alone: the API's own, or a 413 on its size from whatever
    answered) waits REFUSED_S: a try that reaches the API is charged to this PC's daily allowance, so
    rounds it keeps refusing mustn't spend what the others need, and one too big won't fit later.
    The wait is this run's alone (a restart, or `cloud upload`, tries at once), so refusals are counted
    on the PC: after MAX_REFUSALS by this app version it isn't tried again till the app updates or
    `cloud upload --retry-refused`; it stays behind, and its error says so. Returns whether it will be
    tried again."""
    tries, refusals, by = db.execute(
        "SELECT tries, refusals, refused_by FROM cloud_uploads WHERE uuid = ?", (uuid,)).fetchone()
    # (the exponent capped, not only the wait: a round that waits for weeks mustn't overflow)
    wait = REFUSED_S if refused else min(RETRY_MAX_S, RETRY_BASE_S * 2 ** min(tries, 30))
    pace.retry[uuid] = pace.clock() + wait
    version = _version()
    if refused:
        refusals, by = (refusals + 1 if by == version else 1), version
    again = not (refused and refusals >= MAX_REFUSALS)
    if not again:
        error += f" (refused {refusals} times: not tried again till an update or `cloud upload --retry-refused`)"
    db.execute("UPDATE cloud_uploads SET tries = tries + 1, refusals = ?, refused_by = ?, error = ? WHERE uuid = ?",
               (refusals, by, error, uuid))
    return again


@functools.cache
def _version() -> str:
    """The running app's version; a source checkout's (whose package version stays put across
    `git pull`) gets its commit too, so an update there also resets refusals."""
    from .updater import current_version

    version = current_version()
    root = Path(__file__).resolve().parent.parent
    if (root / ".git").exists():
        try:
            rev = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                                 text=True, timeout=5,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            rev = ""
        if rev:
            version += "+" + rev
    return version


def retry_refused(db_path: str) -> int:
    """Rounds left behind after MAX_REFUSALS refusals are tried again (their count starts afresh).
    Returns how many."""
    db = connect(db_path)
    try:
        return db.execute(f"UPDATE cloud_uploads SET refusals = 0 WHERE revision = 0 AND refusals >= {MAX_REFUSALS}").rowcount
    finally:
        db.close()


def _throttle(r: Any, pace: Pace) -> float:
    """The API's allowance for this PC is spent (429): its limits are the device's, not a round's, so
    this run sends nothing more for as long as it said (Retry-After), counted from this answer.
    Returns how long that is."""
    try:
        wait = float(r.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        wait = THROTTLE_DEFAULT_S
    wait = min(max(wait, 1.0), THROTTLE_MAX_S) if wait == wait else THROTTLE_DEFAULT_S   # (not a number: nan)
    pace.hold = pace.clock() + wait
    return wait


def _answer(r: Any) -> dict[str, Any] | None:
    """The cloud's JSON answer, or None for anything else (a proxy's page, say)."""
    if not str(r.headers.get("content-type", "")).split(";")[0].strip().lower() == "application/json":
        return None
    try:
        got = r.json()
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


def _sent(db: sqlite3.Connection, uuid: str, out: Drained) -> None:
    """The cloud has the round: it's never sent again."""
    db.execute("UPDATE cloud_uploads SET revision = 1, tries = 0, error = NULL WHERE uuid = ?", (uuid,))
    out.sent.append(uuid)


def send_pictures(cl: Any, db: sqlite3.Connection, uuid: str) -> int:
    """The minimap of each hole the round played (hole_images, grabbed at the tee) that the cloud
    wants: what it draws the hole's replay over. The cloud decides (`check`): it wants a hole it has
    no picture of, or a smaller one; and it says which pictures an admin removed, whose copy here is
    deleted so the booth grabs the hole afresh the next time it's played (and that one goes). Nothing
    of what was sent is kept here. Never stops a drain: what doesn't go is asked about again after
    the next round there. Returns how many went."""
    from PIL import Image

    rec = db.execute("SELECT course FROM round_records WHERE uuid = ?", (uuid,)).fetchone()
    if rec is None or not rec["course"]:
        return 0
    course = rec["course"]
    holes = {int(m.group(1)) for (h,) in db.execute("SELECT DISTINCT hole FROM shots WHERE record_uuid = ?", (uuid,))
             if (m := replay._HOLE.match(h or ""))}
    sessions = {s for (s,) in db.execute("SELECT DISTINCT session_id FROM shots WHERE record_uuid = ?", (uuid,))}
    held: dict[int, dict[str, Any]] = {}
    for hole in sorted(h for h in holes if h <= 200):
        im = db.execute("SELECT id, image, ball_x, ball_y, pin_x, pin_y, session_id FROM hole_images WHERE course = ?"
                        " COLLATE NOCASE AND hole = ? AND ball_x IS NOT NULL AND pin_x IS NOT NULL ORDER BY id DESC"
                        " LIMIT 1", (course, hole)).fetchone()
        if im is None:
            continue
        try:
            w, h = Image.open(io.BytesIO(im["image"])).size
        except Exception:   # noqa: BLE001 - not a picture after all: nothing to send
            continue
        held[hole] = {"row": im, "sha256": hashlib.sha256(im["image"]).hexdigest(), "width": w, "height": h}
    if not held:
        return 0
    try:
        r = cl.request("POST", "/api/devices/hole-pictures/check", body={
            "course": course,
            "holes": [{"hole": n, "sha256": p["sha256"], "width": p["width"], "height": p["height"]}
                      for n, p in held.items()]})
        answer = r.json() if r.status_code == 200 else None
    except Exception as e:   # noqa: BLE001 - the network: next time
        log.info("RoundLocker Cloud: hole pictures not checked (%s)", e)
        return 0
    if not isinstance(answer, dict):
        log.info("RoundLocker Cloud: hole pictures not checked (%s)", r.status_code)
        return 0

    def drop(hole: int) -> None:
        # An admin removed it as wrong: grab the hole afresh (the booth keeps one a hole, and grabs
        # a hole that has none).
        row = held[hole]["row"]   # (that picture only: not one grabbed since, which can reuse its id)
        db.execute("DELETE FROM hole_images WHERE id = ? AND image = ?", (row["id"], row["image"]))
        db.commit()
        log.info("RoundLocker Cloud: %s hole %s's picture was removed in the cloud; it's grabbed again next time",
                 course, hole)

    for hole in answer.get("drop") or []:
        if hole in held:
            drop(hole)
    sent = 0
    for hole in answer.get("send") or []:
        if hole not in held:
            continue
        im = held[hole]["row"]
        try:
            r = cl.request("PUT", "/api/devices/hole-pictures", body={
                "course": course, "hole": hole, "jpeg": base64.b64encode(im["image"]).decode(),
                "ball": [im["ball_x"], im["ball_y"]], "pin": [im["pin_x"], im["pin_y"]],
                # (taken in this round, or in an earlier one at the course: the cloud says which)
                "round_id": uuid if im["session_id"] in sessions else None})
        except Exception as e:   # noqa: BLE001 - the network: next time
            log.info("RoundLocker Cloud: hole %s's picture not sent (%s)", hole, e)
            return sent
        if r.status_code == 429:
            return sent
        if r.status_code == 200:
            sent += 1
            try:
                if r.json().get("removed") is True:
                    drop(hole)
            except ValueError:
                pass
        else:
            log.info("RoundLocker Cloud: hole %s's picture refused (%s)", hole, r.status_code)
    return sent


def _send(cl: Any, db: sqlite3.Connection, uuid: str, built: bytes, pace: Pace, out: Drained) -> bool:
    """Send a round's bytes and act on the answer. False to stop draining for now."""
    from .cloud import CloudError, Unreachable, _message

    try:
        r = cl.request("PUT", f"/api/rounds/{uuid}", raw=built,
                       headers={"Content-Encoding": "gzip", "Content-Type": "application/json"})
    except Unreachable as e:   # (the network, or a refresh that got no answer)
        _backoff(db, uuid, pace, str(e))
        out.waiting += 1
        return False
    except CloudError:   # (not paired, or paired elsewhere meanwhile: nothing more is sent)
        raise
    except Exception as e:   # noqa: BLE001 - the network
        _backoff(db, uuid, pace, f"couldn't reach RoundLocker Cloud: {e}")
        out.waiting += 1
        return False
    answer = _answer(r) or {}
    status, error = answer.get("status"), answer.get("error")
    if (r.status_code, error) == (422, "invalid_body") and not pace.unanswered_refused \
            and _league_refused(answer) and (without := _without_unanswered(built)) is not None:
        # A server rolled back since its sync listed `unanswered`: the round once more without the
        # hint, as an older server is sent it, and no more of them this run.
        pace.unanswered_refused = True
        log.warning("RoundLocker Cloud refused round %s's unanswered league hint (HTTP 422): sent without it,"
                    " and no more of them this run", uuid)
        return _send(cl, db, uuid, without, pace, out)
    # The cloud's own word that it has the round: taken now, here already with these same bytes'
    # content (a lost answer, or a crash before it was noted), or here already as it was first sent
    # (it changed on this PC between two tries: a round is sent once, and stays as it first went).
    if (r.status_code, status) in ((201, "stored"), (200, "duplicate")) or (r.status_code, error) == (409, "round_final"):
        _sent(db, uuid, out)
        if error == "round_final":   # (it holds an earlier build, not these rows: cloud_history.forget keeps it)
            db.execute("UPDATE cloud_uploads SET sent_rows = NULL WHERE uuid = ?", (uuid,))
        try:
            send_pictures(cl, db, uuid)
        except sqlite3.Error as e:   # (a locked file: the pictures go after the next round there)
            log.info("RoundLocker Cloud: the round's hole pictures weren't sent (%s)", e)
        return True
    if r.status_code == 409 and error == "not_bay_writer":
        raise Blocked("another PC now writes this bay's rounds on RoundLocker Cloud: pair this PC again to send its rounds")
    if r.status_code == 403 and error == "league_suspended":
        raise Blocked(f"RoundLocker Cloud isn't taking rounds from this PC: {_message(r)}")
    if r.status_code == 429:
        wait = _throttle(r, pace)
        db.execute("UPDATE cloud_uploads SET error = ? WHERE uuid = ?",
                   (f"RoundLocker Cloud: this PC's upload allowance is spent; waiting {int(wait)}s", uuid))
        log.warning("RoundLocker Cloud: this PC's upload allowance is spent; nothing sent for %ds", int(wait))
        out.waiting += 1
        return False
    # Anything else isn't the cloud having it: the round is tried again later, and shows as behind
    # in the tray while it keeps failing. A refusal of this round alone (the API's own JSON error
    # for it: another bay's, too big, not a body it reads) waits a day and doesn't hold up the
    # rounds after it. Anything else stops this drain, since the next round would likely get the
    # same: an answer the API didn't write (a proxy's page, a server error), or one it says to try
    # again (`action: retry`: it is behind this app, or busy).
    # A 413 is this round's alone however it's worded: past the API's own cap it says so, past Lambda's
    # 6 MB request limit Lambda answers itself ({"Message": ...}, no error code), and holding up every
    # round after it, hourly, for a body that will never fit would strand them all.
    refused = r.status_code == 413 or (
        isinstance(error, str) and r.status_code in (409, 422) and answer.get("action") != "retry")
    if r.status_code == 413 and not isinstance(error, str):   # (Lambda's or a proxy's, not the API's words)
        what = "the round is too big to send"
    else:
        what = _message(r) if refused else "an answer this PC doesn't understand" if r.status_code in (200, 201) else ""
    again = _backoff(db, uuid, pace, f"RoundLocker Cloud: HTTP {r.status_code}" + (f": {what}" if what else ""), refused)
    if refused:
        log.warning("RoundLocker Cloud won't take round %s (%s): HTTP %s: %s", uuid,
                    "tried again later" if again else f"refused {MAX_REFUSALS} times: not tried again", r.status_code, what)
    if again:
        out.waiting += 1
    return refused


def _league_refused(answer: dict[str, Any]) -> bool:
    """The API's `invalid_body` names the round's league hint among the parts it refused (`fields`:
    [{loc, msg}])."""
    fields = answer.get("fields")
    return isinstance(fields, list) and any(
        isinstance(f, dict) and isinstance(f.get("loc"), list) and f["loc"][:2] == ["round", "league"]
        for f in fields)


def _without_unanswered(built: bytes) -> bytes | None:
    """A round's bytes with no league hint, when the bytes carried an `unanswered` one; else None."""
    try:
        b = json.loads(gzip.decompress(built))
    except (OSError, ValueError):
        return None
    league = b.get("round", {}).get("league") if isinstance(b, dict) else None
    if not isinstance(league, dict) or league.get("how") != "unanswered":
        return None
    return encode(b | {"round": b["round"] | {"league": None}})


def lock_path(db_path: str) -> Path:
    return Path(db_path).with_name(Path(db_path).name + ".upload.lock")


def drain(cl: Any, db_path: str, pace: Pace | None = None, settle: float = CEILING_S,
          wait: float = 60.0) -> Drained:
    """Send every done round the cloud doesn't have yet. `cl`: a paired cloud.Cloud; `db_path`: the
    season file in its pairing's profile (cloud.locate). `pace`: what this run of the uploader
    remembers between drains (the same one each time; without one nothing goes, unless `settle` is 0). `settle`: the ceiling (shorter only to
    test). One drain at a time across processes: waits `wait` seconds for another to finish, then
    TimeoutError. Raises NotThisPairing when the file isn't bound to `cl`'s pairing, Blocked when the
    cloud refuses this PC, NotPaired / PairingChanged when the stored pairing isn't `cl`'s any more."""
    from . import cloud_leagues
    from .cloud import folder_identity, home_for
    from .locks import file_lock

    key = tuple(cl.identity[:3])
    home = home_for(key)
    if Path(db_path).resolve() != (home / "logs" / "season.db").resolve() or folder_identity(home) != key:
        raise NotThisPairing(f"{db_path} isn't this pairing's profile's season file; nothing sent")
    with file_lock(lock_path(db_path), wait, "another upload holds"):
        db = connect(db_path)
        try:
            if bound(db) != key:
                raise NotThisPairing(f"{db_path} isn't bound to this pairing; nothing sent")
            pace = Pace() if pace is None else pace
            hows = cloud_leagues.hint_hows(Path(db_path).parent, cl.bound)
            if hows is not None:   # (not readable just now: the last word this run had stands)
                pace.hint_unanswered = "unanswered" in hows
            return _drain(cl, db, pace, settle)
        finally:
            db.close()


def _drain(cl: Any, db: sqlite3.Connection, pace: Pace, settle: float) -> Drained:
    out = Drained()
    rows = db.execute(_OVER, (_version(),)).fetchall()
    bad = _watch(db, pace, rows)
    held = pace.held() > 0   # (the API said to wait: the whole queue does)
    for row in rows:
        uuid = row["uuid"]
        if uuid in bad:
            continue
        if not pace.ready(uuid, settle):
            out.settling += 1
            continue
        if held:
            out.waiting += 1
            continue
        if pace.waits(uuid):
            continue
        try:
            built = _build(db, uuid, pace, settle)
        except Exception:   # noqa: BLE001 - it could be read a moment ago (_watch), and can't now
            log.warning("RoundLocker Cloud: round %s can't be read to send", uuid, exc_info=True)
            continue
        if built is None:
            if uuid in pace.seen and not pace.ready(uuid, settle):
                out.settling += 1   # (it changed as it was built: its quiet starts again)
            continue
        if not _send(cl, db, uuid, built, pace, out):
            break
    return out


# How `cloud status` words each kind of record (status, outstanding).
STATUS_WORDS = (("in_progress", "in progress"), ("never", "not sent yet"), ("sent", "on RoundLocker Cloud"))


def _kinds(db: sqlite3.Connection) -> list[tuple[str, str, str | None]]:
    """(record uuid, kind, why its last try failed) for every round (not practice stretches: those
    are never sent), from round_records joined to the queue. (A round that's over and not sent is
    "never", whether it's still settling or not: only the run that's uploading knows that, see Pace.)"""
    out = []
    for r in db.execute(
            """SELECT r.uuid, r.state, u.revision, u.error
               FROM round_records r LEFT JOIN cloud_uploads u ON u.uuid = r.uuid
               WHERE r.kind = 'round' ORDER BY r.started_at, r.uuid"""):
        if r["revision"]:
            kind = "sent"   # (the cloud has it: for good, whatever has happened to it here since)
        else:
            kind = "in_progress" if r["state"] == "in_progress" else "never"
        out.append((r["uuid"], kind, r["error"]))
    return out


def status(db_path: str) -> dict[str, int]:
    """How this PC's rounds stand, counted from its round records (STATUS_WORDS' kinds)."""
    db = connect(db_path)
    try:
        counts = dict.fromkeys((k for k, _ in STATUS_WORDS), 0)
        for _, kind, _ in _kinds(db):
            counts[kind] += 1
        return counts
    finally:
        db.close()


def behind(db_path: str) -> int:
    """How many finished rounds aren't on RoundLocker Cloud, whatever the reason (just over, never
    sent, refused). The one measure of upload health: while it stays above 0 for long, the tray is
    red (cloud_booth) and `cloud upload` fails."""
    db = connect(db_path)
    try:
        return sum(kind == "never" for _, kind, _ in _kinds(db))
    finally:
        db.close()


def outstanding(db_path: str) -> list[tuple[str, str]]:
    """(uuid, what) for each round record that isn't on RoundLocker Cloud as it stands here."""
    db = connect(db_path)
    try:
        words = dict(STATUS_WORDS)
        return [(uuid, words[kind] + (f" ({error})" if error and kind == "never" else ""))
                for uuid, kind, error in _kinds(db) if kind != "sent"]
    finally:
        db.close()
