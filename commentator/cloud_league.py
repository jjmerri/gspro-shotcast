"""A paired booth's leagues in the booth: each league the cloud keeps for this PC, as the booth reads
a league, and the round's decision kept with it (roundlocker-cloud's docs/dev/league-cloud.md, A2a).

`load` makes a `CloudLeague` per active league with a setup (revision 1 on) that cloud_leagues kept
for this pairing, the default league first. One is **live** when the PC holds a matching pair (its
setup and a pack built from that setup's revision, known current within cloud_leagues.AGE_DAYS);
otherwise it's **stale**: it can only make a round undecided (Engine._decide_round). No league at
all, and the booth reads the empty League, as before.

A CloudLeague is a League read from the setup (prior art's league_data: no IDs, a team's flight by
its name), with what the setup and pack add:
- the IDs a round's hint names (`cloud_id`, each team's and week's), and the flights;
- **exact matching only** (`match_player`, `match_team`: a name, GSPro name or alias, ignoring case;
  a HUD player box's text is cut at its score marker first, as the engine's _gspro_name cuts it):
  none of the booth's many match calls can fall back to a contains or a close spelling, so a
  walk-in's near name never picks a league, a team or a member's history. `fuzzy()` lends the base
  class's rules for one question: could a league fit by an OCR read (then the round is undecided);
- the week's handicaps from the pack (`handicap`: for `week_id`, the decided week; none means the
  net isn't scored, as on the server, never the booth's own index), and the week's stroke index
  candidates (`week_indexes`);
- the dates as the server reads them: a week has **started** when its start_date is no later than
  the UTC date 14 hours on (the hint's rule, the server's assignment.apply_hint); it's **open** while
  its end_date isn't before the league's day (its time zone's date, else the PC's local date: never
  stricter than the server, which counts a late round with the week's frozen handicaps);
- `played`: whether a team has a round the server counts for a week (the pack's `played`, which
  counts an abandoned league round as the server does, plus this bay's own rounds decided for the
  week that the pack doesn't list yet and the worker may not have run for: `local_played`).
`prompt_text` leaves the setup's cloud-only keys out.

Its earlier seasons: `history`, a cloud_seasons.CloudHistory of the league's seasons part as
cloud_leagues kept it (none held: an empty one). The engine takes it up with the league
(Engine._use_league).

The decision (a round's league and week, "not a league round" or "undecided", and its teams) is kept
in the profile's season.db (`cloud_league_decisions`, made the first time it's used), so a restarted
booth resumes it and the upload sends it as the round's hint (`hint`, cloud_rounds.body). With it,
how it was made (`auto`, the booth's checks, or `asked`, the players' answer to "League round?") and
the leagues the players were asked about."""
from __future__ import annotations

import contextlib
import datetime
import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .league import League

log = logging.getLogger(__name__)

STARTED_AHEAD_H = 14   # a week has started by the UTC date this many hours on (the server's hint rule)
REFUSED_DAYS = 7       # a round the cloud refused (or that keeps failing) counts as played this long
# The setup's keys the booth's commentators don't need (IDs and the scoring's settings).
CLOUD_ONLY = ("flights", "handicap_updates", "handicap_allowances", "points_table", "timezone", "stroke_index")

# The pack's talk section, there only with the Booth (roundlocker-cloud's league_pack.TALK, WEEK_TALK).
TALK = ("flights", "ctp", "longest_drive", "holes")
WEEK_TALK = ("net", "flight")

LEAGUE, NOT_LEAGUE, UNDECIDED = "league", "not_league", "undecided"


def league_data(setup: dict[str, Any]) -> dict[str, Any]:
    """A setup in league.json's shape: no IDs, a team's flight by its name, no empty fields. What the
    booth reads (and, but for CLOUD_ONLY, what reaches the commentators' prompt) is what a league file
    would give."""
    flights = {f.get("id"): f.get("name") for f in setup.get("flights") or [] if isinstance(f, dict)}

    def plain(item: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in item.items() if k != "id" and v is not None and v != []}

    teams = []
    for t in setup.get("teams") or []:
        if not isinstance(t, dict):
            continue
        team = plain(t)
        if t.get("flight") is not None:
            team["flight"] = flights.get(t["flight"]) or t["flight"]
        team["players"] = [plain(p) for p in t.get("players") or [] if isinstance(p, dict) and p.get("name")]
        teams.append(team)
    out = {k: v for k, v in setup.items() if k not in ("teams", "schedule")}
    return out | {"teams": teams, "schedule": [plain(w) for w in setup.get("schedule") or [] if isinstance(w, dict)]}


class CloudLeague(League):
    """One of the account's leagues, from its kept setup and (live) pack."""

    def __init__(self, league_id: str, setup: dict[str, Any], pack: dict[str, Any] | None = None,
                 name: str | None = None, default: bool = False, revision: int | None = None,
                 pending: bool = False, seasons: dict[str, Any] | None = None) -> None:
        data = league_data(setup)
        if not str(data.get("league_name") or "").strip() and name:
            data["league_name"] = name
        super().__init__(data)
        self.cloud_id, self.pack, self.default = league_id, pack, default
        # What it was read from (Engine._leagues keeps one object while this is the same), and whether
        # a newer setup is waiting for its pack (`pending`: its data may be about to change).
        self.revision, self.pending = revision, pending
        # (a pack's generation is the server's build; this bay's round list and the Booth's talk can
        # differ within one, as its ETag says)
        self.key = (league_id, revision, (pack or {}).get("generation"), pack is not None, pending,
                    json.dumps((pack or {}).get("rounds"), sort_keys=True), "ctp" in (pack or {}),
                    (seasons or {}).get("generation"))
        self.setup = setup
        # (imported here, not at the top: the uploader imports this module for its hint, and needn't
        # load History's imports)
        from .cloud_seasons import CloudHistory

        self.history = CloudHistory(seasons)   # (its earlier seasons: the seasons part's)
        self.week_id: str | None = None   # the week a round was decided for: its handicaps (Engine._pick_round)
        self._fuzzy = False
        flights = {f["id"]: str(f.get("name") or "") for f in setup.get("flights") or []
                   if isinstance(f, dict) and f.get("id")}
        self._gross_flights = {f["id"] for f in setup.get("flights") or []
                               if isinstance(f, dict) and f.get("id") and f.get("scoring") == "gross"}
        self.team_ids: dict[str, str] = {}
        self.person_ids: dict[str, str] = {}
        self._flights: dict[str, tuple[str, str]] = {}
        for t in setup.get("teams") or []:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            if t.get("id"):
                self.team_ids[t["name"]] = t["id"]
            if t.get("flight") in flights:
                self._flights[t["name"]] = (t["flight"], flights[t["flight"]])
            for p in t.get("players") or []:
                if isinstance(p, dict) and p.get("name") and p.get("id"):
                    self.person_ids[p["name"]] = str(p["id"])
        # The schedule's entries (as `schedule` has them) beside their IDs, in the setup's order.
        self.week_ids: list[tuple[dict[str, Any], str | None]] = [
            (e, w.get("id")) for e, w in zip(self.schedule, [w for w in setup.get("schedule") or []
                                                              if isinstance(w, dict)])]
        self.timezone = setup.get("timezone") if isinstance(setup.get("timezone"), str) else None
        self._teams = {t: i for i, t in enumerate(pack.get("teams") or [])} if pack else {}
        weeks = (pack or {}).get("weeks") or {}
        self._weeks = {w: i for i, w in enumerate(weeks.get("id") or [])}
        rounds = (pack or {}).get("rounds") or {}
        ids = rounds.get("id") or []
        self._listed = set(ids)

        def column(name: str) -> list:
            got = rounds.get(name)
            return got if isinstance(got, list) and len(got) == len(ids) else [0] * len(ids)

        # The pack's word on each of this bay's rounds it lists: (counted, its stats in the drive).
        self._word = {u: (bool(c), bool(c) and bool(d)) for u, c, d in zip(ids, column("counted"), column("drive"))}

    @property
    def talk(self) -> bool:
        """The pack has its talk section (the week board, closest to the pin, the longest drive, the
        holes): the account has the Booth as well as league play (cloud_talk)."""
        pack = self.pack or {}
        weeks = pack.get("weeks") or {}
        return all(k in pack for k in TALK) and all(k in weeks for k in WEEK_TALK)

    @property
    def live(self) -> bool:
        """A matching pair held: the league can decide a round."""
        return self.pack is not None

    # ---- names: exact only ------------------------------------------------------------------------

    @contextlib.contextmanager
    def fuzzy(self) -> Iterator[None]:
        """The base class's OCR-tolerant matching, for the question whether a league could fit."""
        was, self._fuzzy = self._fuzzy, True
        try:
            yield
        finally:
            self._fuzzy = was

    def match_player(self, text: str | None) -> str | None:
        """Exactly a player's name, GSPro name or alias: the text, or a HUD player box's name in it
        (cut at the score or shot marker, "MikeD E Shot 1" -> "MikeD")."""
        if self._fuzzy:
            return super().match_player(text)
        return self.exact_player(text) or (self.exact_player(_box_name(text)) if text else None)

    def match_team(self, text: str | None) -> str | None:
        if self._fuzzy:
            return super().match_team(text)
        if not text:
            return None
        lowered = text.lower().strip()
        for team in self.data.get("teams", []):
            if team.get("name") and lowered in {str(n).lower() for n in [team["name"], *(team.get("aliases") or []),
                                                                         team.get("nickname")] if n}:
                return team["name"]
        return None

    # ---- the pack ---------------------------------------------------------------------------------

    def handicap(self, player: str) -> float | None:
        """The decided week's handicap from the pack; none for that week, none at all (the net isn't
        scored, as on the server). With no week decided (a practice round's read on form), as a league
        file's: the setup's, else the booth's own index."""
        if self.week_id is None:
            return super().handicap(player)
        got = (((self.pack or {}).get("handicaps") or {}).get(self.week_id) or {}).get(self.person_ids.get(player, ""))
        return float(got) if isinstance(got, (int, float)) and not isinstance(got, bool) else None

    def week_card(self, week: Any) -> dict[str, Any] | None:
        return None   # (Squabbit's cards are a league file's)

    def week_of(self, entry: dict[str, Any] | None) -> str | None:
        """A schedule entry's week ID."""
        return next((i for e, i in self.week_ids if e is entry), None) if entry else None

    def entry_of(self, week_id: str | None) -> dict[str, Any] | None:
        return next((e for e, i in self.week_ids if i == week_id), None) if week_id else None

    def week_indexes(self, entry: dict[str, Any] | None) -> list[dict[int, int]] | None:
        """The stroke index candidates for a week, in the order the server tries them: the round takes
        the first that ranks its own holes (Round._allocate_hole_strokes), else GSPro's card."""
        at = self._weeks.get(self.week_of(entry) or "")
        if at is None:
            return None
        got = (((self.pack or {}).get("weeks") or {}).get("stroke_index") or [])
        out = []
        for cand in (got[at] if at < len(got) and isinstance(got[at], list) else []):
            if isinstance(cand, dict):
                try:
                    out.append({int(h): int(v) for h, v in cand.items()})
                except (TypeError, ValueError):
                    continue
        return out or None

    def played(self, week_id: str, team: str) -> bool:
        """The pack says `team` has a round the server counts for this week (abandoned ones too)."""
        at, t = self._weeks.get(week_id), self._teams.get(self.team_ids.get(team, ""))
        rows = (((self.pack or {}).get("weeks") or {}).get("played") or [])
        if at is None or t is None or at >= len(rows) or not isinstance(rows[at], list) or t >= len(rows[at]):
            return False
        return bool(rows[at][t])

    def gross(self, team: str | None, week_id: str | None = None) -> bool:
        """`team` is scored gross for the week (`week_id`, else the decided one): the pack's word (the
        flight it plays the week in, as the server scores it), else its flight's in the setup now. The
        pack's word is a 0 or 1; a column with anything else in it isn't read at all."""
        if not team:
            return False
        at, t = self._weeks.get(week_id or self.week_id or ""), self._teams.get(self.team_ids.get(team, ""))
        rows = ((self.pack or {}).get("weeks") or {}).get("gross")
        ok = isinstance(rows, list) and all(
            isinstance(r, list) and all(c is None or (type(c) is int and c in (0, 1)) for c in r) for r in rows)
        if ok and at is not None and t is not None and at < len(rows) and t < len(rows[at]) \
                and rows[at][t] is not None:
            return rows[at][t] == 1
        return (self.flight(team) or ("",))[0] in self._gross_flights

    def listed(self, uuid: str) -> bool:
        """The pack lists this round of the bay's (its word on it is in `played` already)."""
        return uuid in self._listed

    def in_drive(self, uuid: str) -> bool:
        """The pack's longest drive has this round of the bay's stats in it (listed, counted and its
        stats counted: a round can be in `played`, `ctp` and `holes` before the drive)."""
        return self._word.get(uuid, (False, False))[1]

    def drive_waits(self, uuid: str) -> bool:
        """The pack counts this round of the bay's, but its stats aren't in the longest drive yet."""
        return self._word.get(uuid, (False, False)) == (True, False)

    # ---- dates ----------------------------------------------------------------------------------

    def day(self, now: float) -> str:
        """The league's day: its time zone's date when the setup has one, else the PC's local date."""
        if self.timezone:
            try:
                from zoneinfo import ZoneInfo

                return datetime.datetime.fromtimestamp(now, ZoneInfo(self.timezone)).date().isoformat()
            except Exception:   # (no time zone data on this PC, or a name it doesn't know: the PC's day)
                pass
        return time.strftime("%Y-%m-%d", time.localtime(now))

    @staticmethod
    def started_by(now: float) -> str:
        """The latest start_date of a week that has started: the UTC date 14 hours on, as the server
        keeps a hint's week (by the latest day it is anywhere)."""
        return datetime.datetime.fromtimestamp(now + STARTED_AHEAD_H * 3600, datetime.timezone.utc).date().isoformat()

    def open_weeks(self, fits: Callable[[dict[str, Any]], bool], now: float) -> tuple[list[dict[str, Any]], str | None]:
        """The weeks a round on a course can be for (`fits`: the week is on it), open and started,
        first due first (then as scheduled); else ([], why not)."""
        on = [e for e in self.schedule if fits(e)]
        if not on:
            return [], "isn't on this year's schedule"
        started, day = self.started_by(now), self.day(now)
        begun = [e for e in on if str(e.get("start_date") or "") <= started]
        if not begun:
            return [], f"week {on[0].get('week')} ({on[0].get('course')}) hasn't started"
        open_ = [e for e in begun if not e.get("end_date") or str(e["end_date"]) >= day]
        if not open_:
            last = begun[-1]
            return [], f"week {last.get('week')} ({last.get('course')}) was due by {last.get('end_date')}"
        order = {id(e): n for n, e in enumerate(self.schedule)}
        return sorted(open_, key=lambda e: (str(e.get("end_date") or "9999"), order[id(e)])), None

    # ---- the talk ---------------------------------------------------------------------------------

    @property
    def flights(self) -> dict[str, tuple[str, str]]:
        return dict(self._flights)

    def flight(self, team: str | None) -> tuple[str, str] | None:
        return self._flights.get(team) if team else None

    def prompt_text(self) -> str:
        import yaml

        notes = {k: v for k, v in self.data.items() if k not in ("schedule", "pronunciations", *CLOUD_ONLY)}
        if not notes:
            return "(none)"
        return yaml.safe_dump(notes, sort_keys=False, allow_unicode=True)


def _box_name(text: str) -> str:
    """GSPro's name in the player box: cut at the score or shot marker (engine.common._gspro_name's
    rule, kept here so the uploader needn't import the engine)."""
    return re.split(r"\s+(?:(?:E|[+-]\d+|Shot|\d+(?:st|nd|rd|th))\b|\()", text.strip(), maxsplit=1)[0].strip()


def load(logs: str | Path, bound: list | tuple, default: str | None = None,
         now: float | None = None) -> list[CloudLeague]:
    """The booth's leagues: every active league with a setup kept for this pairing, live (a matching
    pair) or stale (a setup alone), the default league first, then by name."""
    from . import cloud_leagues

    pairs = cloud_leagues.kept(logs, bound, now)
    seasons = cloud_leagues.kept_seasons(logs, bound, now)
    out = []
    for league_id, entry in cloud_leagues.kept_setups(logs, bound).items():
        if league_id in pairs:
            setup_entry, pack = pairs[league_id]
            setup = setup_entry["setup"]
        else:
            setup, pack = entry["setup"], None
        try:
            out.append(CloudLeague(league_id, setup, pack, name=entry.get("name"), default=league_id == default,
                                   revision=entry["revision"] if pack is None else setup_entry["revision"],
                                   pending=bool(entry.get("next")), seasons=seasons.get(league_id)))
        except Exception as e:   # noqa: BLE001 - a setup this app can't read: that league is left out
            log.warning("RoundLocker Cloud: league %s's setup can't be read (%s); left out", league_id, e)
    return sorted(out, key=lambda lg: (not lg.default, lg.name.lower(), lg.cloud_id))


# ---- the decision, kept with the round ---------------------------------------------------------------

_TABLE = """CREATE TABLE IF NOT EXISTS cloud_league_decisions (
    uuid TEXT PRIMARY KEY,                       -- the round record
    outcome TEXT NOT NULL,                       -- league / not_league / undecided
    league_id TEXT,                              -- the league decided for (league)
    week_id TEXT,                                -- its week
    teams TEXT NOT NULL DEFAULT '{}',            -- {"names": {gspro name, casefolded: team id}, "players": {roster name: team id},
                                                 --  "aliases": {misread gspro name, casefolded: roster name} (confirmed by asking)}
    at REAL NOT NULL,
    how TEXT NOT NULL DEFAULT 'auto',            -- auto (the booth's checks) / asked (the players' answer)
    asked TEXT NOT NULL DEFAULT '[]'             -- the leagues the players were asked about: [league id]
)"""
_ADDED = {"how": "TEXT NOT NULL DEFAULT 'auto'", "asked": "TEXT NOT NULL DEFAULT '[]'"}   # (since A2a's table)


def _table(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE name = 'cloud_league_decisions'").fetchone() is not None


def _columns(db: sqlite3.Connection) -> set[str]:
    return {row[1] for row in db.execute("PRAGMA table_info(cloud_league_decisions)")}


def keep(db: sqlite3.Connection, uuid: str, outcome: str, league_id: str | None = None, week_id: str | None = None,
         names: dict[str, str] | None = None, players: dict[str, str] | None = None, how: str = "auto",
         asked: list[str] | None = None, aliases: dict[str, str] | None = None) -> None:
    """A round's decision, kept (replacing what it had)."""
    db.execute(_TABLE)
    have = _columns(db)
    for col, kind in _ADDED.items():   # (a table A2a made: the columns since)
        if col not in have:
            db.execute(f"ALTER TABLE cloud_league_decisions ADD COLUMN {col} {kind}")
    db.execute("INSERT OR REPLACE INTO cloud_league_decisions (uuid, outcome, league_id, week_id, teams, at, how, asked)"
               " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (uuid, outcome, league_id, week_id,
                json.dumps({"names": names or {}, "players": players or {}}
                           | ({"aliases": aliases} if aliases else {}), sort_keys=True), time.time(),
                how, json.dumps(sorted(set(asked or [])))))
    db.commit()


def decision(db: sqlite3.Connection, uuid: str) -> dict[str, Any] | None:
    """A round's decision kept: {outcome, league_id, week_id, names, players, aliases, how, asked}, or None."""
    if not _table(db):
        return None
    extra = [c for c in _ADDED if c in _columns(db)]
    row = db.execute(f"SELECT outcome, league_id, week_id, teams{''.join(', ' + c for c in extra)}"
                     " FROM cloud_league_decisions WHERE uuid = ?", (uuid,)).fetchone()
    if row is None:
        return None
    got = dict(zip(extra, row[4:]))
    try:
        teams = json.loads(row[3])
    except ValueError:
        teams = {}
    try:
        asked = [str(x) for x in json.loads(got.get("asked") or "[]")]
    except (ValueError, TypeError):
        asked = []
    return {"outcome": row[0], "league_id": row[1], "week_id": row[2],
            "names": teams.get("names") or {}, "players": teams.get("players") or {},
            "aliases": teams.get("aliases") or {}, "how": got.get("how") or "auto", "asked": asked}


def unlisted(db: sqlite3.Connection, league: CloudLeague, week_id: str | None = None, but: str | None = None,
             now: float | None = None, drive: bool = False, refused: bool = True,
             since: str | None = None) -> list[tuple[str, str | None, dict[str, Any]]]:
    """This bay's rounds decided for `league` (for `week_id`, when given) that the pack doesn't list
    yet and the worker may not have run for: what the booth adds to the pack's word itself, as the
    server will count them. That is a round not sent yet, or sent and played today (by the PC's date);
    one the cloud refused, or that keeps failing, only while it was played within REFUSED_DAYS. One
    sent before today the pack would list if the server counted it. `but`: a round left out (the one
    being decided or continued). `drive`: for the longest drive, a round the pack counts but whose
    stats it hasn't yet (drive_waits) is added too, by the same rules. `refused` False: a round the
    cloud refused or that keeps failing never (a stand-in net for the board). `since` (YYYY-MM-DD):
    only rounds played on or after it (the season's). Each (uuid, week id, its teams: {"names",
    "players"}), oldest decision first."""
    if not _table(db):
        return []
    now = time.time() if now is None else now
    uploads = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'cloud_uploads'").fetchone() is not None
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    out = []
    for uuid, week, teams in db.execute(
            "SELECT uuid, week_id, teams FROM cloud_league_decisions WHERE outcome = 'league' AND league_id = ?"
            " AND (? IS NULL OR week_id = ?) AND uuid IS NOT ? ORDER BY at, uuid",
            (league.cloud_id, week_id, week_id, but)).fetchall():
        if league.listed(uuid) and not (drive and league.drive_waits(uuid)):
            continue
        played = db.execute("SELECT started_at FROM round_records WHERE uuid = ?", (uuid,)).fetchone()
        at = played[0] if played and played[0] is not None else now
        up = db.execute("SELECT revision, error FROM cloud_uploads WHERE uuid = ?", (uuid,)).fetchone() if uploads else None
        if since is not None and time.strftime("%Y-%m-%d", time.localtime(at)) < since:
            continue
        if up is not None and up[0]:
            if time.strftime("%Y-%m-%d", time.localtime(at)) != today:
                continue   # (sent before today: the pack has the server's word on it)
        elif up is not None and up[1] and (not refused or at < now - REFUSED_DAYS * 86400):
            continue
        try:
            got = json.loads(teams)
        except ValueError:
            continue
        out.append((uuid, week, got if isinstance(got, dict) else {}))
    return out


def local_played(db: sqlite3.Connection, league: CloudLeague, week_id: str, team: str, but: str | None = None,
                 now: float | None = None) -> bool:
    """This bay has a round decided for `team` in this league's week that the pack doesn't list yet
    and the worker may not have run for (`unlisted`): it counts as played, as the server will count
    it. `but`: the round being decided (or continued)."""
    team_id = league.team_ids.get(team)
    if not team_id:
        return False
    return any(team_id in {*(got.get("names") or {}).values(), *(got.get("players") or {}).values()}
               for _, _, got in unlisted(db, league, week_id, but, now))


def hint(db: sqlite3.Connection, uuid: str, slots: list[dict[str, Any]],
         unanswered: bool = False) -> dict[str, Any] | None:
    """The upload's `round.league` for a round (roundlocker-cloud's league-setup.md, "From the PC"):
    decided, {how: auto, league_id, week_id, teams: {slot id: team id}}; not a league round,
    {how: auto, league_id: null}; undecided, or no decision (no league loaded), None. Decided by the
    players' answer to "League round?": how `asked` (league_id null is their "Practice"). Whenever the
    players were asked, `asked` names the leagues (an auto decision after a question nobody answered
    is one the leagues' admins see as unconfirmed). Asked but not answered and not decided:
    {how: unanswered, asked} when the server takes it (`unanswered`: its sync's `hint_hows` lists it,
    cloud_leagues.hint_hows), so the leagues' admins see the round as asked; else none, as an older
    server refuses a `how` it doesn't know (and would read a hint with no league as a decision)."""
    d = decision(db, uuid)
    if d is None or d["outcome"] == UNDECIDED:
        return {"how": "unanswered", "asked": d["asked"]} if unanswered and d and d["asked"] else None
    how = "asked" if d["how"] == "asked" else "auto"
    asked = {"asked": d["asked"]} if d["asked"] else {}
    if d["outcome"] == NOT_LEAGUE or not d["league_id"]:
        return {"how": how, "league_id": None} | asked
    teams = {}
    for s in slots:
        team = d["players"].get(s.get("player") or "") or d["names"].get(str(s.get("name") or "").casefold())
        if team and s.get("slot_id"):
            teams[s["slot_id"]] = team
    return {"how": how, "league_id": d["league_id"], "week_id": d["week_id"], "teams": teams} | asked
