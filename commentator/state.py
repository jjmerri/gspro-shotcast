import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .models import Line, Shot
from .wordwatch import WordWatch

if TYPE_CHECKING:
    from .hud import Hud


@dataclass
class ShotRecord:
    player: str
    shot: Shot
    hole: str | None
    hud: "Hud"
    tags: list[str]
    # Where this shot sits in a tracked round: which hole of it (1 = the round's first hole),
    # that hole's par, the lie it was hit from and GSPro's shot number (penalties included).
    round_id: int | None = None
    hole_seq: int | None = None
    par: int | None = None
    lie_before: str | None = None
    shot_number: int | None = None
    mulligan: bool = False   # GSPro took it back: kept for the record, left out of the round's stats
    to_pin_before: str | None = None   # the HUD's distance to the pin when the swing was set up
    shot_id: int | None = None   # its row in the store
    outcome: str | None = None   # how it ended, from GSPro's log: holed / missed / conceded (inside the gimme)
    picked: bool | None = None   # a scramble ball the team played on (True) or lifted (False); None if not known
    carry_game: float | None = None   # GSPro's own carry (elevation and conditions), when it was on screen
    cup: str | None = None   # how the ball met the cup, from GSPro's log: lip_out / lip_in / flagstick
    gimme_edge: bool = False   # struck from just outside the gimme circle (its last stroke nearly conceded it)
    impact_seq: int | None = None   # the booth's count of strokes at impact: ties a mid-flight call to this one
    impact_at: float | None = None   # when it was struck (monotonic)
    log_hole: int | None = None   # the course hole GSPro's log put it on: its score line's, else the impact's
    # The store's lie at rest and drive length (GSPro's round file over the screen's reads), for the round's
    # stats; once `synced`, they stand even when empty (a correction taken back, a penalty: no resting lie).
    drive_yards: float | None = None
    rest_lie: str | None = None
    synced: bool = False


class RecentLines(deque):
    """The booth's last lines, plus the round's tally of the descriptive words it has leaned on, and
    the last mid-flight calls (they're one in many lines, so the recent lines soon lose them)."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.words = WordWatch()
        self.flight: deque[str] = deque(maxlen=8)
        self.evicted: deque[Line] = deque(maxlen=8)   # trimmed off the front, for forget() to put back

    def clear(self) -> None:
        super().clear()
        self.evicted.clear()


@dataclass
class SessionState:
    """What the booth remembers during the night. Rebuilt every run; nothing persists."""

    recent_lines_max: int = 30
    current_hole: str | None = None
    last_comment_at: float = 0.0
    shots: list[ShotRecord] = field(default_factory=list)
    recent_lines: RecentLines = field(default_factory=RecentLines)

    def record_shot(self, rec: ShotRecord) -> None:
        self.shots.append(rec)

    def record_lines(self, lines: list[Line]) -> None:
        for line in lines:
            self.recent_lines.append(line)
            self.recent_lines.words.add(line.text)
        while len(self.recent_lines) > self.recent_lines_max:
            self.recent_lines.evicted.append(self.recent_lines.popleft())
        if lines:
            self.last_comment_at = time.time()

    def forget(self, line: Line) -> None:
        """A line dropped before it aired (models.if_dropped): nobody heard it, so it's not a recent line."""
        recent = self.recent_lines
        for i, x in enumerate(recent):
            if x is line:
                del recent[i]
                if recent.evicted:   # the line it pushed out comes back
                    recent.appendleft(recent.evicted.pop())
                return
        for i, x in enumerate(recent.evicted):
            if x is line:
                del recent.evicted[i]
                return

    def player_shots(self, player: str) -> list[ShotRecord]:
        return [r for r in self.shots if r.player == player]

    def hole_recap(self, hole: str | None, name=lambda player: player) -> list[str]:
        """`name` maps a player to how the booth refers to them (a team, in alternate shot)."""
        from .facts import SCORE_NAMES, club_name

        out = []
        for r in self.shots:
            if r.hole != hole or r.mulligan:   # a swing GSPro took back never happened on the card
                continue
            what = "putt" if r.shot.is_putt else (club_name(r.shot.club) or "shot")
            # Every putt is named for what it's for, so the recap's "look at birdie" is grounded and a
            # par putt isn't recalled as a birdie one.
            if r.shot.is_putt and r.shot_number and r.par \
                    and (score := SCORE_NAMES.get(r.shot_number - r.par)):
                what = f"putt for {score.split(' ', 1)[1]}"
            desc = f"{name(r.player)}: {f'stroke {r.shot_number}, ' if r.shot_number else ''}{what}"
            carry = r.carry_game or r.shot.carry   # GSPro's carry, not the launch monitor's flat one
            if carry and not r.shot.is_putt:
                desc += f", carried {round(carry)}"
            if r.outcome == "conceded":
                desc += ", stopped inside the gimme circle"
            elif r.hud.lie:
                desc += f", finished in the {r.hud.lie}"
            if r.outcome == "holed" or (r.shot.is_putt and r.outcome == "missed"):
                desc += f", {r.outcome}"
            if r.picked is True:
                desc += " (the team played on from this ball)"
            elif r.picked is False:
                desc += " (not used: the team played another ball)"
            out.append(desc)
            if r.outcome == "conceded":
                # GSPro counts the tap-in nobody hits: a stroke and a putt on the card
                out.append(f"{name(r.player)}: conceded tap-in (counts as a putt)")
        return out
