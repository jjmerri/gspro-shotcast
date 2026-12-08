"""Repairs to rows an older version or a missed read left wrong, and finishes filled later.

Part of Store (commentator/store/core.py), which is these parts together."""
import itertools
import json
import math
import re
import sqlite3

from .common import log
from ..sources.gspro_log import M_TO_YD


class RepairsMixin:
    """Repairs to rows an older version or a missed read left wrong, and finishes filled later."""

    HOLE_VISIT_SECONDS = 1800   # a hole's strokes are played well inside this; a later round's aren't

    def _repair_stranded_openers(self) -> None:
        """An opener aired over the load before a round that started a new session (the booth idle for
        hours) stayed in the old session's practice stretch, a record of its own with no shot, so the
        round showed none. Its opener lines from the last PRACTICE_IDLE_SECONDS before the round are the
        round's (round_record.Live.begin now moves them as it starts), and the stretch left empty goes.
        Only openers: other talk with no shot before a round can't be told from practice's."""
        from ..round_record import PRACTICE_IDLE_SECONDS
        for p, sid in self.db.execute(
                "SELECT uuid, session_id FROM round_records p WHERE kind = 'practice' AND state != 'in_progress'"
                " AND NOT EXISTS (SELECT 1 FROM shots WHERE record_uuid = p.uuid)").fetchall():
            last = self.db.execute("SELECT MAX(ts) FROM lines WHERE record_uuid = ? AND kind = 'opener'",
                                   (p,)).fetchone()[0]
            if last is None:
                continue
            r = self.db.execute(
                "SELECT uuid, session_id, started_at FROM round_records WHERE kind = 'round' AND started_at >= ?"
                " AND started_at - ? <= ? AND session_id IS NOT ? ORDER BY started_at LIMIT 1",
                (last, last, PRACTICE_IDLE_SECONDS, sid)).fetchone()
            if not r:
                continue
            n = self.db.execute("UPDATE lines SET record_uuid = ?, session_id = COALESCE(?, session_id)"
                                " WHERE record_uuid = ? AND kind = 'opener' AND shot_id IS NULL AND ts > ?",
                                (r[0], r[1], p, r[2] - PRACTICE_IDLE_SECONDS)).rowcount
            log.info("Moved %d opener line(s) from practice stretch %s into round %s", n, p, r[0])
            if not self.db.execute("SELECT 1 FROM lines WHERE record_uuid = ? LIMIT 1", (p,)).fetchone():
                self.db.execute("DELETE FROM round_slots WHERE round_uuid = ?", (p,))
                self.db.execute("DELETE FROM round_records WHERE uuid = ?", (p,))

    OPENING_SHOT_LEAD_SECONDS = 60   # an opening tee shot struck before its round started comes this soon before it

    def _repair_stranded_opening_shots(self) -> None:
        """A round's opening tee shot struck before the booth's first setup read started the round (a quick
        swing) was left in a practice stretch of its own, so the round had no first stroke on its opening
        hole (the engine takes it in now, _adopt_quick_openers). A stretch of nothing but shot 1s, each
        struck just before a round in its session on the same course started, on that round's opening hole,
        by a named player of it who has no stroke 1 there: the shot is the round's, filed as the player's
        other shots in it are (league or not, format, shared ball, slot). Two such for one player and round:
        neither (which was the opener isn't known). The stretch left empty goes."""
        from ..round_record import Live, _same

        def hole_no(label: str | None) -> str | None:
            m = re.match(r"Hole (\d+)", label or "")
            return m[1] if m else None

        live, found, emptied = Live(self.db), {}, set()
        for p, sid in self.db.execute("SELECT uuid, session_id FROM round_records WHERE kind = 'practice'"
                                      " AND state != 'in_progress'").fetchall():
            rows = self.db.execute("SELECT id, ts, player, hole, shot_number, course, uid, outcome, derived_from"
                                   " FROM shots WHERE record_uuid = ?", (p,)).fetchall()
            shots = [s[:6] for s in rows if s[4] == 1]
            uids = {s[6] for s in rows if s[4] == 1}
            if not shots or any(s[4] != 1 and not (s[7] == "gimme" and s[8] in uids) for s in rows):
                continue   # (a gimme off one of them, a putt conceded off the tee, goes with it)
            emptied.add(p)
            for shot_id, ts, player, hole, _, course in shots:
                if not player or player == "unknown" or not (course or "").strip() or hole_no(hole) is None:
                    continue
                r = self.db.execute(
                    "SELECT uuid, course FROM round_records WHERE kind = 'round' AND session_id IS ? AND started_at >= ?"
                    " AND started_at - ? <= ? ORDER BY started_at LIMIT 1",
                    (sid, ts, ts, self.OPENING_SHOT_LEAD_SECONDS)).fetchone()
                if not r or not _same(course, r[1]):
                    continue
                first = self.db.execute("SELECT hole FROM shots WHERE record_uuid = ? ORDER BY ts, id LIMIT 1",
                                        (r[0],)).fetchone()
                if not first or hole_no(first[0]) != hole_no(hole):
                    continue
                # The player's shots in it: under this name, or in the slot it is (GSPro's name or the roster's).
                slot = live._find(r[0], player)
                theirs = self.db.execute("SELECT hole, shot_number FROM shots WHERE record_uuid = ?"
                                         " AND (player = ? OR slot_id = ?)", (r[0], player, slot)).fetchall()
                if theirs and not any(n in (1, None) and hole_no(h) == hole_no(hole) for h, n in theirs):
                    found.setdefault((r[0], slot or player), []).append((shot_id, p, player, slot))
        touched = set()
        for (u, _), got in found.items():
            if len(got) != 1:
                log.info("Left practice shots %s: more than one could be round %s's opener for %s",
                         [g[0] for g in got], u, got[0][2])
                continue
            shot_id, p, player, slot = got[0]
            mate = self.db.execute("SELECT is_league, fmt, attributed, shared_ball, is_tournament, slot_id, excluded, player"
                                   " FROM shots"
                                   " WHERE record_uuid = ? AND (player = ? OR slot_id = ?)"
                                   " ORDER BY slot_id = ? DESC, ts, id LIMIT 1", (u, player, slot, slot)).fetchone()
            # A round taken out of the stats, or deleted, takes it out too. Its name: one the player's shots
            # in the slot go by (another name for the same slot, theirs).
            name = player if not slot or mate[5] != slot or self.db.execute(
                "SELECT 1 FROM shots WHERE record_uuid = ? AND slot_id = ? AND player = ?", (u, slot, player)
            ).fetchone() else mate[7]
            slot_id = mate[5] or live.slot(u, player)
            for sid in [shot_id, *self.gimmes_of([shot_id])]:
                self.db.execute("UPDATE shots SET is_league = ?, fmt = ?, attributed = ?, shared_ball = ?,"
                                " is_tournament = ?, record_uuid = ?, slot_id = ?, excluded = MAX(excluded, ?),"
                                " player = ? WHERE id = ?", (*mate[:5], u, slot_id, mate[6] or 0, name, sid))
                self.db.execute("UPDATE lines SET record_uuid = ?, excluded = MAX(excluded, ?) WHERE shot_id = ?",
                                (u, mate[6] or 0, sid))
            touched.add(u)
            log.info("Moved opening shot %s from practice stretch %s into round %s", shot_id, p, u)
        for p in emptied:
            if not self.db.execute("SELECT 1 FROM shots WHERE record_uuid = ?1 UNION ALL"
                                   " SELECT 1 FROM lines WHERE record_uuid = ?1 LIMIT 1", (p,)).fetchone():
                self.db.execute("DELETE FROM round_slots WHERE round_uuid = ?", (p,))
                self.db.execute("DELETE FROM round_records WHERE uuid = ?", (p,))
        for u in touched:
            try:
                self.refresh_round_stats(u)
            except Exception:
                log.exception("Couldn't work round %s's stats out again: left as recorded", u)

    def refresh_round_stats(self, uuid: str | None) -> int:
        """A recorded round's FIR, GIR, scrambling, sand, putts, penalties and longest drive, worked out
        again from its shots as the store has them now (GSPro's round file corrects the screen's reads,
        after the round's rows may have been written): its rows that come out different are updated, all
        or none of them. A round the store can't place every stroke of is left as it is
        (stored_stats.recompute). How many rows changed; not committed."""
        from ..stored_stats import PLAYER_COLUMNS, SIDE_COLUMNS, player_values, recompute, side_values
        if not uuid:
            return 0
        changed = 0
        # The write lock before the shots are read: a correction another connection makes meanwhile
        # waits, and notes the round again after this (else the stats would be the shots from before it).
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")   # (else the savepoint's release would commit it)
        self.db.execute("SAVEPOINT round_stats")
        try:
            if (got := recompute(self.db, uuid)) is None:
                got = ({}, {})
            for table, cols, stats, values in (("rounds", SIDE_COLUMNS, got[0], side_values),
                                               ("player_rounds", PLAYER_COLUMNS, got[1], player_values)):
                for row_id, st in stats.items():
                    new = values(st)
                    old = self.db.execute(f"SELECT {', '.join(cols)} FROM {table} WHERE id = ?", (row_id,)).fetchone()
                    if old is None or tuple(old) == new:
                        continue
                    self.db.execute(f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                                    (*new, row_id))
                    changed += 1
        except BaseException:
            self.db.execute("ROLLBACK TO round_stats")
            self.db.execute("RELEASE round_stats")
            raise
        self.db.execute("RELEASE round_stats")
        return changed

    def _note_round_stats_due(self) -> None:
        """Each round record whose shots are written, deleted or changed (by any connection: the booth,
        the stats page, a backfill) is noted in round_stats_due, for refresh_changed_round_stats."""
        self.db.execute("CREATE TABLE IF NOT EXISTS round_stats_due (uuid TEXT PRIMARY KEY)")
        for event, rows in (("INSERT", ("NEW",)), ("UPDATE", ("NEW", "OLD")), ("DELETE", ("OLD",))):
            notes = " ".join(f"INSERT OR IGNORE INTO round_stats_due SELECT {r}.record_uuid"
                             f" WHERE {r}.record_uuid IS NOT NULL;" for r in rows)
            self.db.execute(f"CREATE TRIGGER IF NOT EXISTS shots_{event.lower()}_stats_due AFTER {event} ON shots"
                            f" BEGIN {notes} END")

    def refresh_changed_round_stats(self) -> int:
        """refresh_round_stats for each round whose shots have changed since this was last done (GSPro's
        round file correcting a rest, or taking a match back), committed. A round that can't be worked
        out again is left as recorded. The database busy (the stats page writing), the rest are left
        noted for the next time. How many rows changed."""
        changed = 0
        for (uuid,) in self.db.execute("SELECT uuid FROM round_stats_due").fetchall():
            try:
                changed += self.refresh_round_stats(uuid)
            except sqlite3.OperationalError as e:
                if "locked" in str(e) or "busy" in str(e):
                    if self.db.in_transaction:
                        self.db.rollback()
                    log.warning("Round stats left to work out again later: %s", e)
                    return changed
                log.exception("Couldn't work round %s's stats out again: left as recorded", uuid)
            except Exception:
                log.exception("Couldn't work round %s's stats out again: left as recorded", uuid)
            # (in the refresh's own transaction, its write lock still held, its changes rolled back to its
            # savepoint if it failed: a correction made meanwhile waited, and notes the round again after)
            self.db.execute("DELETE FROM round_stats_due WHERE uuid = ?", (uuid,))
            self.db.commit()
        return changed

    def _repair_round_stats(self) -> None:
        """Rounds recorded before their stats read the store's lies and drives (the screen's, which GSPro's
        round file corrects: a drive read in the rough that stopped in the fairway was a fairway missed)."""
        uuids = [u for (u,) in self.db.execute(
            "SELECT round_uuid FROM rounds WHERE round_uuid IS NOT NULL UNION "
            "SELECT round_uuid FROM player_rounds WHERE round_uuid IS NOT NULL").fetchall()]
        changed = 0
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")   # (the database busy fails the open, as any migration)
        for u in uuids:
            try:
                changed += self.refresh_round_stats(u)
            except Exception:
                log.exception("Couldn't work round %s's stats out again: left as recorded", u)
        log.info("Round stats from the stored shots: %d row(s) of %d round(s) corrected", changed, len(uuids))

    PICKED_UP_OFF_PIN_M = 1.0   # a holed ball's end this far from its round's pin was never in (a logged
                                # pin can sit a few tenths off the cup GSPro drops the ball into)
    PIN_AFTER_ROUND_S = 300     # how long after its round's end the hole's pin may be logged

    def _repair_picked_up_holes(self) -> None:
        """A hole GSPro auto-conceded at the maximum score marks the last stroke dropped in its round file,
        where the ball lay, so it was stored holed with no distance left (Evan's 6-iron from 172 yards at
        Dinosaur Mountain, 48 m short). Its ball stopped where the round file has it: holed no more (a
        putt missed), and a full shot left that far from the hole's pin that round. The pin is the one
        GSPro logged for the hole after the stroke, within its round (not the next one's): its layout, or
        one course_layout.fill_missing stored (stamped with a shot's time) from a pin GSPro logged setting
        the hole up that round, before the stroke. None (a round quit early, a course file's pin) and the shot is left be."""
        rows = self.db.execute(
            "SELECT s.id, s.session_id, s.course, s.hole, s.ts, s.is_putt, r.started_at, r.ended_at,"
            " t.end_x, t.end_y, t.end_z, (SELECT MIN(n.started_at) FROM round_records n WHERE"
            " n.session_id = r.session_id AND n.started_at > r.started_at) AS next_at FROM shots s"
            " JOIN shot_tracks t ON t.shot_id = s.id JOIN round_records r ON r.uuid = s.record_uuid"
            " WHERE s.outcome = 'holed' AND t.end_x IS NOT NULL AND r.ended_at IS NOT NULL").fetchall()
        for r in rows:
            if not (m := re.match(r"Hole (\d+)\b", r["hole"] or "")):
                continue
            until = r["ended_at"] + self.PIN_AFTER_ROUND_S
            if r["next_at"] is not None:
                until = min(until, r["next_at"])
            pin = self.db.execute(
                "SELECT pin_x, pin_y, pin_z FROM hole_layouts h WHERE session_id = ? AND course = ? COLLATE NOCASE"
                " AND hole = ? AND pin_x IS NOT NULL AND ts >= ? AND ts <= ? AND (NOT EXISTS (SELECT 1 FROM shots x"
                " WHERE x.session_id = h.session_id AND x.ts = h.ts) OR EXISTS (SELECT 1 FROM logged_pins p WHERE"
                " p.session_id = h.session_id AND abs(p.x - h.pin_x) < 0.01 AND abs(p.y - h.pin_y) < 0.01"
                " AND abs(p.z - h.pin_z) < 0.01 AND p.ts >= ? AND p.ts <= ?)) ORDER BY ts LIMIT 1",
                (r["session_id"], r["course"], int(m[1]), max(r["ts"] - 60, r["started_at"] or 0), until,
                 (r["started_at"] or 0) - 60, r["ts"])).fetchone()
            if pin is None:
                continue
            off = math.dist((r["end_x"], r["end_y"], r["end_z"]), tuple(pin))
            if off <= self.PICKED_UP_OFF_PIN_M:
                continue
            if r["is_putt"]:   # (a putt keeps no distance left: its miss is what counts)
                self.db.execute("UPDATE shots SET outcome = 'missed', finish_yards = NULL WHERE id = ?", (r["id"],))
                self.db.execute("UPDATE shot_tracks SET finish_yards = NULL WHERE shot_id = ?", (r["id"],))
                log.info("Shot %s: a picked-up hole's last putt, missed", r["id"])
                continue
            left = round(off * M_TO_YD, 1)
            self.db.execute("UPDATE shots SET outcome = NULL, finish_yards = ? WHERE id = ?", (left, r["id"]))
            self.db.execute("UPDATE shot_tracks SET finish_yards = ? WHERE shot_id = ?", (left, r["id"]))
            log.info("Shot %s: a picked-up hole's last stroke, not holed: %.1f yd from the pin", r["id"], left)

    PICKED_UP_GIMME_YD = 1.0   # a conceded putt left this far beyond its gimme circle was never in it
    GIMME_RADIUS_YD = 3.0      # the circle's radius when it wasn't logged (none of the season's was wider)
    STALE_TO_PIN_YD = 0.5      # a pick-up's putt is "left" where the stroke before it was struck from

    def _repair_picked_up_gimmes(self) -> None:
        """A hole GSPro auto-conceded at the maximum, its ball short of the cup (Cody's wedge in the
        water at Bethpage), can be followed in its round file by the copy a ball that drops gets, so its
        last stroke was taken as stopping in the gimme circle and given a conceded putt from GSPro's
        stale distance, where that stroke was struck (57.8 yards). That putt goes; a putt that left it is
        missed, and a full shot's finish taken from it is unknown. Its round's stats are worked out again."""
        self.db.execute("CREATE TABLE IF NOT EXISTS round_stats_due (uuid TEXT PRIMARY KEY)")
        rows = self.db.execute(
            "SELECT g.id, g.session_id, g.player, g.hole, g.shot_number, g.derived_from, g.to_pin_yards,"
            " g.record_uuid FROM shots g WHERE g.outcome = 'gimme' AND g.to_pin_yards > COALESCE(g.gimme_yards, ?) + ?",
            (self.GIMME_RADIUS_YD, self.PICKED_UP_GIMME_YD)).fetchall()
        cols = "id, is_putt, outcome, to_pin_yards, finish_yards, record_uuid"
        for g in rows:
            left = self.db.execute(f"SELECT {cols} FROM shots WHERE uid = ?", (g["derived_from"],)).fetchone() \
                if g["derived_from"] is not None else None
            left = left or self.db.execute(   # (the same round's stroke numbered one before it)
                f"SELECT {cols} FROM shots WHERE id < ? AND session_id IS ? AND record_uuid IS ? AND player IS ?"
                " AND hole IS ? AND shot_number + 1 = ? ORDER BY id DESC LIMIT 1",
                (g["id"], g["session_id"], g["record_uuid"], g["player"], g["hole"], g["shot_number"])).fetchone()
            if left is None or left["to_pin_yards"] is None \
                    or abs(left["to_pin_yards"] - g["to_pin_yards"]) > self.STALE_TO_PIN_YD:
                continue
            self.db.execute("DELETE FROM shots WHERE id = ?", (g["id"],))
            if left["is_putt"]:
                if left["outcome"] == "conceded":
                    self.db.execute("UPDATE shots SET outcome = 'missed' WHERE id = ?", (left["id"],))
            elif left["finish_yards"] is not None and abs(left["finish_yards"] - g["to_pin_yards"]) <= 0.05:
                self.db.execute("UPDATE shots SET finish_yards = NULL WHERE id = ?", (left["id"],))
                self.db.execute("UPDATE shot_tracks SET finish_yards = NULL WHERE shot_id = ?"
                                " AND abs(finish_yards - ?) <= 0.05", (left["id"], g["to_pin_yards"]))
            for uuid in {g["record_uuid"], left["record_uuid"]} - {None}:
                self.db.execute("INSERT OR IGNORE INTO round_stats_due VALUES (?)", (uuid,))
            log.info("Shot %s: a picked-up hole's conceded putt from %.1f yd, taken out", g["id"], g["to_pin_yards"])

    def _repair_tee_finishes(self) -> None:
        """A full shot saved as finishing on the tee kept the lie it was hit from (Corey's opening drive at
        Bethpage, 275 yards). Its real lie is where the next stroke on the hole was played from: the same
        player's, or in a scramble, when this was the ball picked, everyone's next (left alone unless they
        all agree, the player's own among them: another team's may come first). Not mulligans (hit again) or whiffs."""
        rows = self.db.execute(
            "SELECT id, session_id, player, course, hole, shot_number, fmt, picked, ts FROM shots "
            "WHERE lower(lie_after) = 'tee' AND is_putt = 0 AND COALESCE(mulligan, 0) = 0 "
            "AND total_yards >= 10 AND shot_number IS NOT NULL").fetchall()
        for r in rows:
            # The hole visit: until the player starts the hole over (a restart: their count goes back).
            reset = self.db.execute(
                "SELECT MIN(ts) FROM shots WHERE session_id = ? AND course = ? AND hole = ? AND player = ? "
                "AND ts > ? AND shot_number <= ? AND COALESCE(mulligan, 0) = 0",
                (r["session_id"], r["course"], r["hole"], r["player"], r["ts"], r["shot_number"])).fetchone()[0]
            until = min(r["ts"] + self.HOLE_VISIT_SECONDS, reset if reset is not None else float("inf"))
            nxt = self.db.execute(
                "SELECT player, fmt, lie_before FROM shots WHERE session_id = ? AND course = ? AND hole = ? "
                "AND shot_number = ? AND ts > ? AND ts < ? AND COALESCE(mulligan, 0) = 0 ORDER BY ts, id",
                (r["session_id"], r["course"], r["hole"], r["shot_number"] + 1, r["ts"], until)).fetchall()
            if r["fmt"] == "scramble":
                nxt = [n for n in nxt if n["fmt"] == "scramble"]
                lies = {(n["lie_before"] or "").lower() for n in nxt}
                # The picker plays on from their own ball too: without their next stroke (a penalty, a
                # missed shot), another team's could be all there is.
                mine = any(n["player"] == r["player"] for n in nxt)
                nxt = nxt[:1] if r["picked"] and mine and len(lies) == 1 else []
            else:
                nxt = [n for n in nxt if n["player"] == r["player"]][:1]
            if nxt and nxt[0]["lie_before"] and not nxt[0]["lie_before"].lower().startswith("tee"):
                self.db.execute("UPDATE shots SET lie_after = ? WHERE id = ?", (nxt[0]["lie_before"], r["id"]))

    def _repair_misread_first_strokes(self) -> None:
        """A mid-hole stroke whose HUD strip was read "shot 1" was saved off the tee (Dan's lob wedge from
        19.6 yards at Sand Valley's 2nd, the third): the stroke after the player's last on that visit to
        the hole, from where that left them, and the round's phantom penalty (a gap in the strokes) gone.
        Only well short of the hole's length, and only where the next stroke comes after it; after a stroke
        that may have cost a penalty, only numbered from the next stroke. Not in alternate shot, where the
        partner's strokes come between a player's own."""
        rows = self.db.execute("SELECT id, session_id, player, course, hole, shot_number, lie_after, mulligan, "
                               "is_putt, to_pin_yards, ts, fmt FROM shots ORDER BY session_id, player, ts, id").fetchall()

        def visit(seq):
            """The strokes on the same visit to the hole, back to (or on to) a stroke 1: a restart."""
            for o in seq:
                if o["hole"] != r["hole"] or o["course"] != r["course"]:
                    return
                if o["mulligan"] or not o["shot_number"]:
                    continue
                yield o
                if o["shot_number"] == 1:
                    return

        fixes = {}
        for _, group in itertools.groupby(rows, key=lambda x: (x["session_id"], x["player"])):
            group = list(group)
            for i, r in enumerate(group):
                if r["shot_number"] != 1 or r["mulligan"] or r["is_putt"] or r["to_pin_yards"] is None \
                        or r["fmt"] == "alternate":
                    continue
                m = re.search(r"(\d+) yards", r["hole"] or "")
                if not m or r["to_pin_yards"] > 0.75 * int(m.group(1)):
                    continue
                before = list(visit(reversed(group[:i])))
                if not before or (n := max(o["shot_number"] for o in before)) < 2:
                    continue
                after = next(visit(group[i + 1:]), None)
                if after is not None and after["shot_number"] != 1 and after["shot_number"] <= n + 1:
                    continue
                last, num = max(before, key=lambda o: o["ts"]), n + 1
                if last["lie_after"] in (None, "water"):
                    # A penalty may come between (wet, or no finish saved: out of bounds): only the next stroke
                    # tells, while the stroke itself took none. In a scramble too: the drop may be the team's.
                    if after is None or after["shot_number"] == 1 or r["lie_after"] in (None, "water"):
                        continue
                    num = after["shot_number"] - 1
                restart = next((o["ts"] for o in group[i + 1:] if o["hole"] == r["hole"] and o["course"] == r["course"]
                                and not o["mulligan"] and o["shot_number"] == 1), None)
                fixes[r["id"]] = (r, num, last, min(o["ts"] for o in before), restart)
        if not fixes:
            return
        # Every number as saved, before any is changed: two partners' misreads on one hole share a gap.
        holes, updates = {}, []
        for r, n, last, began, restart in fixes.values():
            rnd = self._round_of(r)
            if r["fmt"] == "scramble":
                # The ball played is the team's pick: a teammate's saved lie for the same stroke on this visit
                # to the hole (after the player's stroke 1, before their restart), else unknown (the player's
                # own last finish may not be the ball picked).
                team = rnd[1] if rnd else []
                marks = ",".join("?" * len(team))
                until = min(x for x in (restart, rnd[4] if rnd else None, r["ts"] + 300) if x is not None)
                mates = self.db.execute(
                    f"SELECT DISTINCT lie_before FROM shots WHERE session_id = ? AND course = ? AND hole = ? "
                    f"AND player != ? AND player IN ({marks}) AND shot_number = ? AND mulligan = 0 "
                    f"AND ts > ? AND ts > ? - 300 AND ts < ? "
                    f"AND lie_before IS NOT NULL AND lie_before != 'tee' AND id NOT IN ({','.join('?' * len(fixes))})",
                    (r["session_id"], r["course"], r["hole"], r["player"], *team, n, began, r["ts"], until,
                     *fixes)).fetchall() if team else []
                lie = mates[0][0] if len(mates) == 1 else None
            else:
                lie = last["lie_after"] if last["lie_after"] not in (None, "water") else None
            updates.append((n, lie, r["id"]))
            if rnd:
                holes.setdefault((rnd[0], r["hole"]), (r, rnd))
        self.db.executemany("UPDATE shots SET shot_number = ?, lie_before = CASE WHEN lie_before = 'tee' "
                            "THEN ? ELSE lie_before END WHERE id = ?", updates)
        left: dict[int, int] = {}
        for (rid, _), (r, (_, team, penalties, start, ended)) in holes.items():
            marks = ",".join("?" * len(team))
            got = self.db.execute(
                f"SELECT id, shot_number FROM shots WHERE session_id = ? AND course = ? AND hole = ? AND mulligan = 0 "
                f"AND shot_number IS NOT NULL AND ts > ? AND ts <= ? AND player IN ({marks})",
                (r["session_id"], r["course"], r["hole"], start, ended, *team)).fetchall()
            nums = sorted({x["shot_number"] for x in got})
            was = sorted({1 if x["id"] in fixes else x["shot_number"] for x in got})

            def gaps(seq):
                return sum(b - a - 1 for a, b in zip(seq, seq[1:]) if b - a > 1)
            if (delta := gaps(was) - gaps(nums)) > 0 and (have := left.get(rid, penalties)):
                left[rid] = max(0, have - delta)
        for rid, penalties in left.items():
            self.db.execute("UPDATE rounds SET penalties = ? WHERE id = ?", (penalties, rid))

    def _round_of(self, shot: sqlite3.Row) -> tuple | None:
        """The saved round a shot was played in (id, its side's players, penalties, the window of its
        shots): the session's first round on that course to end after it whose side has the player."""
        for rid, players, side, penalties, ended in self.db.execute(
                "SELECT id, players, side, penalties, ended_at FROM rounds WHERE session_id = ? AND ended_at >= ? "
                "AND lower(course) = lower(?) ORDER BY ended_at", (shot["session_id"], shot["ts"], shot["course"])):
            try:
                team = [p for p in json.loads(players or "[]") if isinstance(p, str)] or [side]
            except ValueError:
                team = [side]
            if shot["player"] not in team:
                continue
            start = self.db.execute("SELECT MAX(ended_at) FROM rounds WHERE session_id = ? AND ended_at < ? - 120",
                                    (shot["session_id"], ended)).fetchone()[0]
            return rid, team, penalties, start if start is not None else float("-inf"), ended
        return None

    def _repair_alternate_finishes(self) -> None:
        """Alternate shot's full shots were given the hole's end (the gimme radius, or 0 for the partner's
        holed putt) as their finish: the player's own next stroke, on the next hole. The team's next
        stroke is where it finished. Shots don't name their team or round, so each saved alternate
        round's own shots are taken: its session, after the round before it ended, its players."""
        rounds = self.db.execute("SELECT session_id, ended_at, players FROM rounds WHERE format = 'alternate' "
                                 "AND players IS NOT NULL").fetchall()
        for session_id, ended_at, players in rounds:
            try:
                team = [p for p in json.loads(players) if isinstance(p, str)]
            except ValueError:
                continue
            if not team:
                continue
            # Each side of a round is saved a moment apart: the round before ended minutes earlier.
            start = self.db.execute("SELECT MAX(ended_at) FROM rounds WHERE session_id = ? AND ended_at < ?",
                                    (session_id, ended_at - 120)).fetchone()[0]
            marks = ",".join("?" * len(team))
            shots = self.db.execute(
                f"SELECT id, hole, shot_number, is_putt, to_pin_yards, finish_yards, outcome FROM shots "
                f"WHERE session_id = ? AND ts > ? AND ts <= ? AND player IN ({marks}) AND fmt = 'alternate' "
                f"AND mulligan = 0 ORDER BY id",
                (session_id, start if start is not None else float("-inf"), ended_at, *team)).fetchall()
            for n, (sid, hole, num, putt, _, finish, outcome) in enumerate(shots):
                if putt or finish is None or num is None or outcome == "holed":
                    continue
                for _, nhole, nnum, _, npin, _, nout in shots[n + 1:]:
                    if nhole != hole:
                        break
                    if nnum == num + 1 and nout != "gimme" and npin is not None:
                        self.db.execute("UPDATE shots SET finish_yards = ? WHERE id = ?", (npin, sid))
                        break

    def drop_finish(self, shot_id: int, yards: float | None, lie: str | None = None,
                    was: str | None = None) -> None:
        """Take back the finish fill_finish wrote (`yards`), and the lie written with it (`lie`, over `was`),
        unless another has replaced them since."""
        if yards is not None:
            self.db.execute("UPDATE shots SET finish_yards = NULL WHERE id = ? AND finish_yards = ?", (shot_id, yards))
        if lie is not None:
            self.db.execute("UPDATE shots SET lie_after = ? WHERE id = ? AND lie_after = ?", (was, shot_id, lie))
        self.db.commit()

    def fill_finish(self, shot_id: int | None, yards: float, replace: bool = False) -> bool:
        """A shared ball's finish from where the team's next stroke started, unless one's already known
        (or over it, with `replace`). Whether it was written."""
        if shot_id is None or self._tracked_finish(shot_id):
            return False
        only_unknown = "" if replace else " AND finish_yards IS NULL"
        cur = self.db.execute(f"UPDATE shots SET finish_yards = ? WHERE id = ? AND outcome IS NOT 'holed'{only_unknown}",
                              (yards, shot_id))
        self.db.commit()
        return cur.rowcount > 0

    def tee_finishes(self, shot_ids: list[int]) -> dict[int, float]:
        """Shot id -> how far from the hole it finished on the green (0 in the hole), for those known."""
        if not shot_ids:
            return {}
        rows = self.db.execute(
            f"""SELECT id, finish_yards, outcome FROM shots WHERE id IN ({",".join("?" * len(shot_ids))})
                AND mulligan = 0 AND ((finish_yards IS NOT NULL AND lie_after = 'green') OR outcome = 'holed')""",
            shot_ids).fetchall()
        return {r["id"]: 0.0 if r["outcome"] == "holed" else r["finish_yards"] for r in rows}

    def fill_tee_finish(self, shot_id: int | None, yards: float) -> None:
        """A tee shot's finish on the green from the HUD at the next stroke, when GSPro's log couldn't
        give one (alternate shot's shared ball has no per-player log index)."""
        if shot_id is None or self._tracked_finish(shot_id):
            return
        self.db.execute("UPDATE shots SET finish_yards = COALESCE(finish_yards, ?), lie_after = 'green' WHERE id = ?",
                        (yards, shot_id))
        self.db.commit()
