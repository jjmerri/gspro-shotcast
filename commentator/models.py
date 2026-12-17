import math
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .hud import Hud, Scorecard

PUTTER_CODES = {"PT", "PUTTER"}


@dataclass
class Shot:
    shot_number: int | None = None
    units: str = "Yards"
    ball_speed: float | None = None
    vla: float | None = None
    hla: float | None = None
    total_spin: float | None = None
    spin_axis: float | None = None
    back_spin: float | None = None
    side_spin: float | None = None
    carry: float | None = None
    club_speed: float | None = None
    angle_of_attack: float | None = None
    face_to_target: float | None = None
    path: float | None = None
    loft: float | None = None   # dynamic loft at impact
    # Strike location on the face, in mm from centre. Only measured when the player has the club
    # markers the EYE XO2 needs (club_measured), so these are present for some players and not others.
    vertical_face_impact: float | None = None
    horizontal_face_impact: float | None = None
    # Whether the monitor actually reported club data this shot (ShotDataOptions.ContainsClubData).
    # The EYE XO2 needs club markers for it, so it's false for players without the stickers.
    club_measured: bool = False
    # From GSPro's player-info messages, not the launch monitor.
    club: str | None = None
    handed: str | None = None
    distance_to_target: float | None = None
    # GSPro's own call (its log's putting/regular mode for this shot): the putter was selected. When
    # known it decides is_putt outright, since the club, not the lie or the ball speed, makes a putt.
    putter: bool | None = None
    timestamp: float = field(default_factory=time.time)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_gspro(cls, msg: dict[str, Any], player_info: dict[str, Any] | None = None) -> "Shot":
        ball = dict(msg.get("BallData") or {})
        club = msg.get("ClubData") or {}
        info = player_info or {}
        # Uneekor sends back and side spin with SpinAxis and TotalSpin left at 0.
        back, side = ball.get("BackSpin"), ball.get("SideSpin")
        if back and side is not None and not ball.get("SpinAxis") and not ball.get("TotalSpin"):
            ball["TotalSpin"] = math.hypot(back, side)
            ball["SpinAxis"] = math.degrees(math.atan2(side, back))
        # GSPconnect writes sentinels for a roll it can't measure (a putt): VLA 99999, a huge
        # CarryDistance. Clear them so the shot reads as the putt it is, not an impossible one.
        vla = ball.get("VLA")
        if vla is not None and not -20 <= vla <= 80:
            ball["VLA"] = None
        carry = ball.get("CarryDistance")
        if carry is not None and not 0 <= carry <= 450:
            ball["CarryDistance"] = 0.0
        total = ball.get("TotalSpin")
        if total is not None and total > 14000:  # a putt's unmeasured-spin sentinel (e.g. 141420 @ 45)
            ball["TotalSpin"] = ball["SpinAxis"] = None
        return cls(
            shot_number=msg.get("ShotNumber"),
            units=msg.get("Units") or "Yards",
            ball_speed=ball.get("Speed"),
            vla=ball.get("VLA"),
            hla=ball.get("HLA"),
            total_spin=ball.get("TotalSpin"),
            spin_axis=ball.get("SpinAxis"),
            back_spin=ball.get("BackSpin"),
            side_spin=ball.get("SideSpin"),
            carry=ball.get("CarryDistance"),
            club_speed=club.get("Speed"),
            angle_of_attack=club.get("AngleOfAttack"),
            face_to_target=club.get("FaceToTarget"),
            path=club.get("Path"),
            loft=club.get("Loft"),
            vertical_face_impact=club.get("VerticalFaceImpact"),
            horizontal_face_impact=club.get("HorizontalFaceImpact"),
            club_measured=bool((msg.get("ShotDataOptions") or {}).get("ContainsClubData")),
            # No guess from the monitor's loft: that's dynamic loft, degrees above the club's own (a
            # driver at 22° read as a 4-hybrid or 5-iron on every drive of a round). GSPro's club box wins.
            club=info.get("Club"),
            handed=info.get("Handed"),
            distance_to_target=info.get("DistanceToTarget"),
            raw=msg,
        )

    @property
    def is_putt(self) -> bool:
        if self.putter is not None:
            return self.putter
        if self.club and self.club.upper() in PUTTER_CODES:
            return True
        # No club info (the EYE XO2 never reports club): a slow ball with no real launch is a putt.
        # The monitor can't measure launch on a rolling ball, so a putt arrives with a sentinel VLA
        # that from_gspro blanks to None (and occasionally a literal 0.0); a weak chip keeps a real,
        # higher launch. So a missing or near-zero launch is a putt, while a genuine high launch at
        # low speed (a soft lob) stays a full shot. Requiring vla < 5 with None treated as "not a
        # putt" was the bug: it sent every real putt down the full-shot path.
        if self.club is not None:
            return False
        speed = self.ball_speed if self.ball_speed is not None else 99
        return speed < 20 and (self.vla is None or self.vla < 5)


@dataclass
class ShotEvent:
    shot: Shot
    # Replay files can supply these so the pipeline runs without a screen.
    player_hint: str | None = None
    hud_hint: "Hud | None" = None
    # Replay only: the HUD as it read at impact, and the impact screenshot.
    impact_hud_hint: "Hud | None" = None
    impact_image: bytes | None = None
    # Wall-clock time the shot feed wrote the message, when it says (GSPconnect's log does).
    logged_at: float | None = None
    # A feed that delivers a shot late fills these in at impact (monotonic time, the booth's snapshot).
    impact_at: float | None = None
    impact_state: Any = None
    skill_test: bool = False    # struck in GSPro's Skill Test (taken at impact): never a round's shot
    impact_read: Any = None     # the booth's screen read at impact (a task)
    impact_seq: int | None = None   # the booth's shot count it took at impact
    seq: int | None = None          # its place in the booth's shot count, once handle_shot has counted it
    setup_hud: Any = None       # this stroke's setup read, kept at impact for an impact read that misses
    buffer_frames: Any = None   # the HUD buffer's frames before this shot, kept at impact (HudBuffer)
    landed: bool = False        # the feed only had it once the ball came to rest (GSPro 3.59's shot files)
    round_shot_id: str | None = None   # the ShotID of GSPro's round file entry the feed took it from
    # When the booth took it off the feed (monotonic) and GSPro's "Shot Fired" count then: the shot
    # may queue behind other events before it's handled.
    received_at: float | None = None
    received_fires: int | None = None


@dataclass
class PreShotEvent:
    """A player has set up for a new shot (the player box changed and settled)."""

    hud: "Hud"
    player_hint: str | None = None
    image: bytes | None = None
    # The pre-shot model calls, started at setup so they overlap the rest of the HUD read. Its result
    # is ({call_name: raw_json}, facts_text) over the concurrent line/branch/hazard calls. None when
    # the event isn't driven by the live watcher (e.g. replay).
    model_task: Any = None


@dataclass
class HoleChangeEvent:
    previous: str | None
    current: str
    course: str | None = None
    # Not a new hole but a fix to the hole we're on: "revert" (the last change was a misread banner
    # that flipped back) or "log" (GSPro's log says the group is on another hole than the count).
    correction: str | None = None


@dataclass
class RoundStartEvent:
    """Everyone is on the first tee at even par: the round is about to begin."""

    hud: "Hud"
    # The booth came up mid-round (GSPro's log shows shots already played on this course): track the
    # round from the current hole, with no opener.
    joined: bool = False


@dataclass
class ScorecardEvent:
    card: "Scorecard | None"   # None: GSPro's log posted a score on the hole in play (no card read)


@dataclass
class RoundEndEvent:
    reason: str
    abandoned: bool = False   # quit before the last hole: no closer, no round stats recorded
    restart: bool = False     # GSPro restarted mid-round (a crash, say): never a quit after the week's holes


@dataclass
class Line:
    speaker: str
    text: str


# Whether a line was heard. The speech queue marks each line it takes "queued", then settles it as
# "aired" (it started playing) or "dropped" (late, superseded, cut by the next swing: never heard), so
# what the booth remembers saying (its recent lines, its calls) is only what went out. A line that
# never went through the queue (no voice: a replay, a test) counts as said.
def when_aired(line: Line, fn, *, unqueued_now: bool = True) -> None:
    """Run `fn` once `line` has been heard; never, if it's dropped. A line not queued yet runs it now,
    or with `unqueued_now` off (a hook set before the line is queued), once it airs."""
    state = getattr(line, "_speech", None)
    if state == "queued" or (state is None and not unqueued_now):
        line.__dict__.setdefault("_air_hooks", []).append(fn)
    elif state != "dropped":
        fn()


def if_dropped(line: Line, fn) -> None:
    """Run `fn` if `line` is dropped without being heard (now, if it already was)."""
    state = getattr(line, "_speech", None)
    if state == "queued":
        line.__dict__.setdefault("_drop_hooks", []).append(fn)
    elif state == "dropped":
        fn()


def queue_line(line: Line) -> None:
    """The speech queue took the line (one already heard stays heard)."""
    if getattr(line, "_speech", None) != "aired":
        line._speech = "queued"


def settle_line(line: Line, aired: bool, log=None) -> None:
    """The speech queue is done with the line: it was heard, or it was dropped (or cut off early)."""
    if getattr(line, "_speech", None) in ("aired", "dropped"):
        return
    line._speech = "aired" if aired else "dropped"
    hooks = line.__dict__.pop("_air_hooks" if aired else "_drop_hooks", [])
    line.__dict__.pop("_drop_hooks" if aired else "_air_hooks", None)
    for fn in hooks:
        try:
            fn()
        except Exception:
            if log is not None:
                log.exception("A line's %s hook failed", "on-air" if aired else "dropped")
