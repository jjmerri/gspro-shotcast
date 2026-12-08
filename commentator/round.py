"""A league round: who's in it, the format, handicaps, hole scores and the numbers behind the story.

Everything is computed here so the booth never has to count: the model is told "hit 3 of 6
fairways", never handed a list of shots to tally.
"""

import copy
import difflib
import itertools
import logging
import re
import uuid
from dataclasses import dataclass, field

from shotcast_scoring import round as scoring
from shotcast_scoring.handicap import TEAM_BALL
from shotcast_scoring.round import normalize_format

from . import handicap
from .facts import club_name, ctp_feet, to_yards, wrong_green_yards
from .hud import Scorecard
from .league import League
from .store import COUNTS_AS_ROUND_HOLES, is_drive

log = logging.getLogger(__name__)

FORMATS = {
    "scramble": "Scramble: both players hit, the team picks the better ball and both play the next shot from "
                "there. One team score per hole.",
    "best_ball": "Best ball: each player plays their own ball, and on every hole the team takes the better of "
                 "the two net scores.",
    "aggregate": "Team sum: each player plays their own ball, and the team score is both players' net scores "
                 "added together, so every stroke counts.",
    "alternate": "Alternate shot: one ball per team. The partners take turns on the tee hole by hole, then "
                 "alternate every shot until the ball is holed.",
}
# Alternate shot with one GSPro profile for the team: the HUD can't say which partner hit.
ALTERNATE_UNNAMED = "GSPro shows the ball under one player's name, so who hit any given shot isn't known."
FORMAT_NAMES = {"scramble": "scramble", "best_ball": "best ball", "aggregate": "team sum", "alternate": "alternate shot"}
# A format's allowances (fractions of each player's course handicap) default to shotcast_scoring.round's,
# which match the Shed Sim League's Squabbit settings; the league file can override them under
# "handicap_allowances".

RESULT_NAMES = {-3: "albatross", -2: "eagle", -1: "birdie", 0: "par", 1: "bogey", 2: "double bogey"}


def result_name(diff: int) -> str:
    if diff <= -3:
        return "albatross"
    return RESULT_NAMES.get(diff, "triple bogey or worse")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


_OCR_ALIKE = str.maketrans({"0": "o", "1": "l", "i": "l", "|": "l", "!": "l", "5": "s", "$": "s"})


def name_key(name: str) -> str:
    """A name as OCR's look-alike characters can't tell apart (0/o, 1/l/i, 5/s): letters and digits."""
    return re.sub(r"[^a-z0-9]", "", name.casefold().translate(_OCR_ALIKE))


def name_ratio(a: str, b: str) -> float:
    """How alike two names read, look-alike characters aside (1.0: the same)."""
    return difflib.SequenceMatcher(None, name_key(a), name_key(b)).ratio()


def misread_of(a: str, b: str) -> bool:
    """Whether two different names could be one misread as the other: the same but for OCR's look-alike
    characters, alike by name_ratio, or the same length with one letter different ("ray" for Jay, too
    short a name for the ratio to tell)."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return False
    if ka == kb:   # (OCR's look-alikes: "J0hn" for John)
        return a.casefold() != b.casefold()
    if len(ka) == len(kb) >= 3 and sum(x != y for x, y in zip(ka, kb)) == 1:
        return True
    return name_ratio(a, b) >= 0.8


def to_par(n: int) -> str:
    return "even par" if n == 0 else (f"{n} over par" if n > 0 else f"{-n} under par")


@dataclass
class Side:
    """Whoever owns a score: one player, or a team playing one ball."""

    key: str
    label: str
    players: list[str]          # roster names behind it
    gspro: list[str]            # GSPro names whose shots and scorecard rows belong to it
    team: str | None = None
    strokes: int | None = None  # handicap strokes for this round, after the format's allowance
    # Per player, for best ball: strokes received on each hole of the round.
    hole_strokes: dict[int, int] = field(default_factory=dict)


@dataclass
class SideStats:
    holes_scored: int = 0
    gross: int = 0
    par: int = 0
    scores: dict[int, int] = field(default_factory=dict)  # hole of the round -> strokes
    pars: dict[int, int] = field(default_factory=dict)    # hole of the round -> par, for the scored holes
    fir: tuple[int, int] = (0, 0)  # hit, chances
    gir: tuple[int, int] = (0, 0)
    scramble: tuple[int, int] = (0, 0)  # up-and-downs made, greens missed (the chances)
    sand: tuple[int, int] = (0, 0)      # sand saves made, greenside bunker holes (the chances)
    putts: int = 0
    putt_holes: int = 0
    one_putts: int = 0
    three_putts: int = 0
    penalties: int = 0
    water_holes: list[int] = field(default_factory=list)   # holes of the round where a ball found the water
    longest_drive: float | None = None
    source: str = "scorecard"


class Round:
    _ids = itertools.count(1)

    def __init__(
        self, *, league: League, gspro_players: list[str], course: str | None, scheduled_format: str | None,
        holes: int = 9, start_hole: int | None = None, schedule: dict | None = None, is_league: bool = True,
        slot_names: list[str] | None = None,
    ) -> None:
        self.id = next(Round._ids)
        self.uuid = str(uuid.uuid4())   # its record in season.db (round_record), written as it starts
        self.league = league
        self.course = course
        # GSPro's setup-screen slots in order (every named slot, league player or not), captured only
        # when the round was built from that screen. GSPro indexes players by slot, so this is the only
        # trustworthy source of a name -> GSPro index map; a tee-time roster is in honour order instead.
        self.slot_names = slot_names
        # The slots as GSPro's setup screen showed them (not a guess, nor the tee's order): GSPro's log
        # names its players by these, so a shot GSPro hid the name for can be named from the log at once.
        self.setup_slots = list(slot_names) if slot_names else None
        # slot_names is only a guess at GSPro's order (the tee's top-to-bottom order, or the last setup's
        # players): GSPro's log is attributed to a player only once screen reads have placed them.
        self.slot_guess = False
        # GSPro name -> GSPro log slot -> screen reads that named them on a shot the log gave that slot.
        self.slot_reads: dict[str, dict[int, int]] = {}
        self.slot_held: dict[str, int] = {}   # the slots GSPro's log was last read by, in a guessed order
        # GSPro name -> GSPro log slot, from GSPro's round file: a shot the log credited to the slot is
        # the same ball (its launch numbers) as the file's stroke under that name (Engine._learn_file_slots).
        # Taken over the screen reads and the setup screen.
        self.file_slots: dict[str, int] = {}
        # A real league match (scheduled course, in date, correct team and player count) versus a
        # practice round the booth still calls, minus the league framing (points, standings, handicap).
        self.is_league = is_league
        self.holes = holes
        # The hole of the round the booth's voice provider was chosen at (Engine._pick_round_voice):
        # a round joined partway is voiced, and estimated, from there on. None: not chosen yet.
        self.voice_from_seq: int | None = None
        # Rounds start on 1 or 10, and a lone "1" in the hole box rarely OCRs, so an unread start is
        # a placeholder until the first scorecard shows which hole got the first score.
        self.start_hole = start_hole or 1
        self.start_hole_assumed = start_hole is None
        # False while the count is only a default (GSPro's setup HOLES tab unread, no schedule): the
        # opener mustn't announce it.
        self.holes_confirmed = True
        self.schedule = schedule or {}
        self.seq = 1  # which hole of the round is being played
        self.par: dict[int, int] = {}
        self.index: dict[int, int] = {}
        # The course's static card (par, stroke index per hole), read from GSPro's files; authoritative.
        self.course_card = None
        # The GSPro course folder its log had loaded as the round started (engine._start_round).
        self.loaded_folder: str | None = None
        self.card_scores: dict[str, dict[int, int]] = {}  # GSPro name -> hole of the round -> strokes
        # The same, from GSPro's log: its own count of each finished hole, which beats a screen read (a
        # scorecard cell OCR can miss). The on-screen card fills any hole the log didn't settle.
        self.log_scores: dict[str, dict[int, int]] = {}
        self.scorecard_seen = False
        self.ended = False
        self.closing = False   # its end is being handled (the last shots drained before `ended`)
        self.stored_rows: list[int] = []   # this round's rounds rows, once recorded at its end
        # GSPro's log said every hole in the round is holed out ("Round Is Complete"). With the log
        # followed, this (not the guessed hole count) is what says the round is over.
        self.log_complete = False
        # A round quit early is scored only through its last finished hole (the one in progress, with no
        # card score yet, would otherwise be guessed from its last putt).
        self.stats_through: int | None = None
        # (player, hole of the round) the player picked up on: GSPro capped the score at its maximum,
        # so the strokes on the card past the last one played are the cap, not penalties or putts.
        self.picked_up: set[tuple[str, int]] = set()
        # The setup screen showed a shamble or alternate shot: GSPro copies balls between teammates in
        # those too, so its log mustn't turn the round into a scramble.
        self.no_scramble = False
        # A practice scramble's teams as GSPro tied them (play_scramble); until then they're the league's,
        # a guess: Josh played with Paul, not his league partner Corey.
        self.teams_known = False
        # The setup screen's team colours (GSPro names), when they set a practice round's teams.
        self.colour_teams: list[list[str]] | None = None
        # GSPro's game mode on the setup screen and who it put together (Engine._apply_setup_format):
        # the setup read is gone once the round starts, and a league round made practice plays it again.
        self.setup_mode: str | None = None
        self.setup_groups: list[list[str]] | None = None
        self.ctp_holes = [int(h) for h in self.schedule.get("ctp_holes") or []]
        # Squabbit's card for this league week (`squabbit --cards`): its stroke index, tee rating and
        # slope, and the format's handicap settings are what the league's net scores use.
        self.week_card = league.week_card(self.schedule.get("week")) if is_league else None
        # A paired booth's league week's stroke index candidates (League.week_indexes): the first that
        # ranks the round's holes is its index, as the server strokes it. None: the course card's.
        self.index_candidates = league.week_indexes(self.schedule) if is_league else None
        # Hole of the round -> who -> how far their tee shot finished from the hole.
        self.ctp_results: dict[int, dict[str, str]] = {}
        # The tee shot (season store id) each result was read for: GSPro's log has its own finish to check.
        self.ctp_tees: dict[tuple[int, str], int | None] = {}
        # A scramble's tee shots up for the pick (from GSPro's round file): hole of the round -> player -> (yards, None off the
        # green; the shot's season store id).
        self.ctp_picks: dict[int, dict[str, tuple[float | None, int | None]]] = {}
        # The season store's last shot id when the round started: the week's earlier CTP tee shots
        # are the ones at or below it (this round's come from ctp_results instead).
        self.shot_floor: int | None = None
        # A practice round only for its holes (set up for 18 on a front-nine week): the week it would be.
        # Quit after exactly the week's holes, it's that league round after all (Round.make_league).
        self.league_if_holes: dict | None = None
        # Made practice (the players said so, or a kept decision): never promoted to league by the booth.
        self.kept_practice = False
        # What the setup screen showed as it started (holes, holes read, game mode, mode read): what
        # its players are judged by again if they change on the first hole (Engine._league_now).
        self.setup_seen: tuple | None = None
        # Its players changed on the first tee since it was judged (a misread put right, one added).
        self.players_put_right = False
        self.booked_practice = False   # started in a practice booking (Engine._start_round)
        # Played on the Simulator Golf Tour (GSPro syncs it there, from just after its first stroke): a
        # tournament round, which counts in neither the league's stats nor practice's.
        self.is_tournament = False
        # GSPro names seen setting up their first tee shot, in order: the first tee goes in slot order.
        self.teed: list[str] = []
        # A first-tee name a letter or two off someone who'd already teed off: a misread, or another
        # player (Mike and Mikey). Held (casefolded) with who'd teed off before it and where it was
        # seen, until a read at another shot (or the scorecard) shows it's a player.
        self.held: dict[str, tuple[str, list[str], tuple]] = {}
        # A guest's name as each HUD read spelled it (league players go by the league's name), and the
        # names guests were renamed from (a shot in flight then still has the old one).
        self.spellings: dict[str, dict[str, int]] = {}
        self.renamed: dict[str, str] = {}
        # (GSPro slot index, GSPro name) -> screen reads that named the player GSPro's log had up: two
        # confirm the slot, so a shot GSPro hid the name for goes to whoever the log has up.
        self.log_agree: dict[tuple[int, str], int] = {}
        # Slots a screen read contradicted: the setup screen's word for them doesn't count any more.
        self.log_doubt: set[int] = set()
        # Where each recorded shot's player came from (screen, setup read, GSPro's log, ...), for the
        # round's summary in the log.
        self.name_sources: dict[str, int] = {}
        # Where each off-the-tee setup's lie came from: "round file", else the fallback and why the file
        # had none ("screen (holed)", "GSPro's log (penalty)", "none (...)").
        self.lie_sources: dict[str, int] = {}
        self.box_hidden = 0       # shots GSPro's player box was hidden for at impact
        # GSPro's physics settings and launch monitor as its log gave them with the round's shots (see
        # GsproState's physics), stored with the round.
        self.physics: dict = {}
        self.log_disagreed = 0    # shots the screen and GSPro's log named different players for
        # The last scorecard's rows in order, each with the round's player it went to (None: nobody's).
        self.card_rows: list[tuple[str, str | None]] = []
        # Players who left partway (GSPro name -> the last hole of the round they played): their scores
        # stay, but nothing waits on them past it, and GSPro closed their slot up.
        self.left: dict[str, int] = {}
        # Players added partway (GSPro name -> the hole of the round they joined on), and the holes a
        # player who left and came back missed: none of those are theirs to finish.
        self.joined: dict[str, int] = {}
        self.skipped: dict[str, set[int]] = {}
        # The hole of the round each player has held their GSPro slot since, when that's not the first
        # (they joined late, or a slot above closed up): the log's scores in that slot before it are
        # someone else's.
        self.slot_since: dict[str, int] = {}
        # Each time GSPro's player menu was opened during the round (see GsproState.player_menus): the
        # hole of the round it was opened on, or just after, how many shots the booth had then, and how
        # many GSPro had fired.
        self.menus: list[tuple[int, int, int]] = []
        # Players who teed off since the menu opened in a slot someone else had (one removed, one added, so
        # GSPro's count didn't change): name, league match, the hole of the round, the GSPro slot. They're
        # added once the hole's done and who left is clear (see the engine's _note_departures).
        self.arrivals: list[tuple[str, str | None, int, int]] = []

        self.roster = {g: league.match_player(g) for g in gspro_players}
        # GSPro names (casefolded) read a letter off that the players confirmed as a member (cloud mode's
        # "League round?"): the member's, for every read of the name this round (Engine._player).
        self.league_aliases: dict[str, str] = {}
        teams: dict[str, list[str]] = {}
        for g, player in self.roster.items():
            team = league.player_team.get(player) if player else league.match_team(g)
            teams.setdefault(team or g, []).append(g)
        self.teams = teams
        self.format, self.format_warning = self._resolve_format(normalize_format(scheduled_format))
        self.sides = self._build_sides()
        if self.week_card or self.index_candidates:
            self._allocate_hole_strokes()

    # ---- setup ----------------------------------------------------------------------------

    def _resolve_format(self, scheduled: str | None) -> tuple[str | None, str | None]:
        """One GSPro player per two-person team means one ball per team; the schedule says which kind."""
        # A practice round isn't a league team format: take only an explicit format, never infer one
        # from the ball count. A lone league player practising is not playing alternate shot.
        if not self.is_league:
            return scheduled, None
        one_ball = [t for t, gs in self.teams.items() if len(gs) == 1 and len(self.league.team_players.get(t, [])) >= 2]
        if self.teams and len(one_ball) == len(self.teams):
            fmt = scheduled if scheduled in TEAM_BALL else "alternate"
            warning = (f"schedule says {FORMAT_NAMES[scheduled]} but each team has one ball in GSPro; "
                       "treating it as alternate shot") if scheduled and scheduled not in TEAM_BALL else None
            return fmt, warning
        if scheduled == "alternate":
            # GSPro's own alternate shot mode: both partners set up, one ball, the HUD naming who's hitting.
            if self.teams and all(len(gs) == 2 and len(self.league.team_players.get(t, [])) == 2
                                  for t, gs in self.teams.items()):
                self.no_scramble = True   # GSPro copies the ball between partners here: not a scramble
                return "alternate", None
            return None, "schedule says alternate shot but the partners aren't one team in GSPro; format not used"
        return scheduled, None

    def add_player(self, g: str, teed: list[str] | None = None, after: str | None = None,
                   first: bool = False, joined: int | None = None) -> bool:
        """A GSPro player the round's start missed (the setup screen unread and not first up on the
        tee): into the roster as their own side, and into the slot order. That's right after `after`
        (the scorecard row above theirs), first in it if `first`, or else right after the last of
        `teed` (who'd set up their first tee shot before them: the first tee goes in slot order),
        ahead of anyone not up yet. The format stays as it was. `joined`: the hole of the round they joined
        GSPro's round on (not missed from the start), so the holes before it aren't theirs. True if added."""
        if g in self.left:
            return self._rejoin(g, joined or self.seq)
        if g in self.roster:
            return False
        self.renamed.pop(g, None)   # a name someone was renamed from is now this player's
        player = self.roster[g] = self.league.match_player(g)
        team = self.league.player_team.get(player) if player else self.league.match_team(g)
        self.teams.setdefault(team or g, []).append(g)
        if self.slot_names is not None:
            if first:
                at = 0
            elif after is not None and after in self.slot_names:
                at = self.slot_names.index(after) + 1
            else:
                done = set(self.teed if teed is None else teed) | set(self.slot_names[:1])  # first up teed
                at = 1 + max((i for i, n in enumerate(self.slot_names) if n and n in done), default=-1)
            if at < len(self.slot_names) and not self.slot_names[at]:
                self.slot_names[at] = g
            else:
                # Those after move down one, into the next unread slot if there is one: a slot count
                # read from the setup screen stays, and the players past that gap keep theirs.
                self.slot_names.insert(at, g)
                gap = next((i for i in range(at + 1, len(self.slot_names)) if not self.slot_names[i]), None)
                if gap is not None:
                    del self.slot_names[gap]
        if joined and joined > 1:
            self.slot_since[g] = self.joined[g] = joined
        self.teed.append(g)
        self.sides = self._build_sides()
        if self.course_card:
            self.apply_course_card(self.course_card)
        elif self.week_card:
            self._allocate_hole_strokes()
        return True

    def _rejoin(self, g: str, at: int) -> bool:
        """A player who'd left, back in on hole `at`: GSPro adds them as a new last slot."""
        self.skipped.setdefault(g, set()).update(range(self.left.pop(g) + 1, at))
        if self.slot_names is not None:
            self.slot_names.append(g)
        self.slot_since[g] = at
        return True

    def leave_player(self, g: str, last_seq: int) -> bool:
        """A player who left partway, after hole `last_seq` of the round: still in the round with the
        scores they have, but nothing waits on them past it. GSPro closes their slot up, so everyone after
        them moves up one from the next hole (what they logged in their old slot before then stays
        theirs). True if they left."""
        if g not in self.roster or g in self.left or len(self.roster) - len(self.left) < 2:
            return False
        self.left[g] = last_seq
        if g in self.log_scores:   # what their slot logged after is whoever moved up into it
            self.log_scores[g] = {seq: v for seq, v in self.log_scores[g].items() if seq <= last_seq}
        slot = self.slot_names.index(g) if self.slot_names and g in self.slot_names else self.file_slots.get(g)
        for order in (self.slot_names, self.setup_slots):
            if order is not None and g in order:
                at = order.index(g)
                for n in order[at + 1:]:
                    if n and order is self.slot_names:
                        self.slot_since[n] = max(self.slot_since.get(n, 1), last_seq + 1)
                del order[at]
        # What GSPro's round file and the screen reads placed in the slots after theirs moves up too.
        self.file_slots.pop(g, None)
        self.slot_reads.pop(g, None)
        if slot is not None:
            self.file_slots = {n: i - (i > slot) for n, i in self.file_slots.items() if i != slot}
            self.slot_reads = {n: {i - (i > slot): c for i, c in reads.items() if i != slot}
                               for n, reads in self.slot_reads.items()}
        self.slot_held.pop(g, None)
        return True

    def plays(self, side: Side, seq: int) -> bool:
        """Whether hole `seq` of the round is one this side is playing: not once all of it has left."""
        return not side.gspro or any(self.playing(g, seq) for g in side.gspro)

    def playing(self, g: str, seq: int) -> bool:
        """Whether GSPro player `g` was in the round on hole `seq` (not before joining, nor after leaving)."""
        return self.joined.get(g, 1) <= seq <= self.left.get(g, seq) and seq not in self.skipped.get(g, ())

    def remove_player(self, g: str) -> bool:
        """A player the round was started with who was never there (a misread setup slot): out of the
        roster, its team and every record. Their slot is left empty rather than closed up, so everyone
        else keeps their GSPro index. True if removed."""
        if g not in self.roster or len(self.roster) < 2:
            return False
        del self.roster[g]
        self.teams = {t: [x for x in gs if x != g] for t, gs in self.teams.items()}
        self.teams = {t: gs for t, gs in self.teams.items() if gs}
        if self.colour_teams:
            self.colour_teams = [[x for x in gs if x != g] for gs in self.colour_teams]
        if self.slot_names is not None:
            self.slot_names = [None if n == g else n for n in self.slot_names]
        if self.setup_slots is not None:
            self.setup_slots = [None if n == g else n for n in self.setup_slots]
        for d in (self.card_scores, self.log_scores, self.spellings, self.slot_reads, self.slot_held, self.file_slots,
                  self.left, self.slot_since, self.joined, self.skipped):
            d.pop(g, None)
        self.teed = [x for x in self.teed if x != g]
        self.renamed = {k: v for k, v in self.renamed.items() if v != g}
        self.log_agree = {k: n for k, n in self.log_agree.items() if k[1] != g}
        self.picked_up = {(x, seq) for x, seq in self.picked_up if x != g}
        for results in (*self.ctp_results.values(), *self.ctp_picks.values()):
            results.pop(g, None)
        self.card_rows = [(n, None if x == g else x) for n, x in self.card_rows]
        self.sides = self._build_sides()
        if self.course_card:
            self.apply_course_card(self.course_card)
        elif self.week_card:
            self._allocate_hole_strokes()
        return True

    def take_as_player(self, old: str, new: str) -> bool:
        """A guest the round took from a misread of a league player's GSPro name (`new`): it's them, with
        their league name, still in the group GSPro has them in. True if taken."""
        if old not in self.roster or self.roster[old] is not None or new in self.roster:
            return False
        player = self.league.match_player(new)
        if not player or player in self.roster.values() or not self.rename_player(old, new):
            return False
        self.roster[new] = player
        self.sides = self._build_sides()
        if self.course_card:
            self.apply_course_card(self.course_card)
        elif self.week_card:
            self._allocate_hole_strokes()
        return True

    def make_league(self, entry: dict, holes: int, scheduled_format: str | None = None) -> None:
        """A round started as practice found to be this league week after all (set up for 18, quit
        after the week's nine): the league's teams, format (`scheduled_format` overriding the
        schedule's, as config's round_format does), Squabbit card and strokes, over `holes`."""
        self._league_sides(entry, scheduled_format)
        self.ctp_holes = [int(h) for h in entry.get("ctp_holes") or []]
        self.holes = holes   # the strokes are for the holes the week plays
        self.sides = self._build_sides()
        self.set_holes(holes, confirmed=True)
        if not self.course_card and not self.week_card:
            self._allocate_hole_strokes()   # (set_holes only re-allocates from a card)

    def make_practice(self) -> None:
        """A league round the players said is only practice: no league week, Squabbit card, strokes,
        closest-to-the-pin holes or scheduled format, and never promoted back (make_league). The
        format is GSPro's own again once the engine re-reads it (Engine._league_answer). Squabbit's par
        stays where GSPro's course card doesn't say: it's the same course's."""
        self.is_league, self.schedule, self.week_card = False, {}, None
        self.kept_practice = True
        self.index_candidates = None
        self.league_if_holes, self.ctp_holes = None, []
        self.format, self.format_warning, self.no_scramble, self.teams_known = None, None, False, False
        self.sides = self._build_sides()
        if self.course_card:
            self.apply_course_card(self.course_card)

    def league_view(self, entry: dict, scheduled_format: str | None = None) -> "Round":
        """This practice round as league week `entry` would have it (its league teams and format), for
        posting its scores as they're played: it shares this round's scores and changes nothing of it."""
        v = copy.copy(self)
        v.par, v.index = dict(self.par), dict(self.index)
        v._league_sides(entry, scheduled_format)
        return v

    def _league_sides(self, entry: dict, scheduled_format: str | None) -> None:
        self.is_league, self.schedule = True, entry
        self.week_card = self.league.week_card(entry.get("week"))
        self.index_candidates = self.league.week_indexes(entry)
        self.teams_known = False
        teams: dict[str, list[str]] = {}
        for g, player in self.roster.items():
            team = self.league.player_team.get(player) if player else self.league.match_team(g)
            teams.setdefault(team or g, []).append(g)
        self.teams = teams
        was = self.format
        self.format, self.format_warning = self._resolve_format(
            normalize_format(scheduled_format or entry.get("format")))
        if was == "scramble":   # GSPro played a scramble (play_scramble): that's the format, whatever the schedule
            self.format, self.format_warning = "scramble", None
        elif was == "alternate" and (alt := self._resolve_format("alternate"))[0] == "alternate":
            self.format, self.format_warning = alt   # GSPro's alternate shot mode (play_alternate)
        self.sides = self._build_sides()

    def rename_player(self, old: str, new: str) -> bool:
        """A guest admitted under a misread of their name: every record of the round goes to the name
        GSPro shows. True if renamed."""
        if old not in self.roster or new in self.roster:
            return False
        self.renamed = {k: (new if v == old else v) for k, v in self.renamed.items() if k != new}
        self.renamed[old] = new
        self.roster = {(new if g == old else g): p for g, p in self.roster.items()}
        def team_key(t: str, gs: list[str]) -> str:
            if t == old:
                return new
            # (a practice team named for its players, "Brian & ray": named for them again)
            return " & ".join(new if g == old else g for g in gs) if len(gs) > 1 and t == " & ".join(gs) else t
        self.teams = {team_key(t, gs): [new if g == old else g for g in gs] for t, gs in self.teams.items()}
        if self.colour_teams:
            self.colour_teams = [[new if g == old else g for g in gs] for gs in self.colour_teams]
        if self.setup_groups:
            self.setup_groups = [[new if g == old else g for g in gs] for gs in self.setup_groups]
        if self.slot_names is not None:
            self.slot_names = [new if n == old else n for n in self.slot_names]
        for d in (self.card_scores, self.log_scores, self.spellings, self.slot_reads,
                  self.slot_held, self.file_slots, self.left, self.slot_since, self.joined, self.skipped):
            if old in d:
                d[new] = d.pop(old)
        self.teed = [new if g == old else g for g in self.teed]
        self.log_agree = {(i, new if g == old else g): n for (i, g), n in self.log_agree.items()}
        if self.setup_slots is not None:
            self.setup_slots = [new if n == old else n for n in self.setup_slots]
        self.held = {k: (raw, [new if g == old else g for g in teed], at) for k, (raw, teed, at) in self.held.items()}
        self.picked_up = {(new if g == old else g, seq) for g, seq in self.picked_up}
        for results in (*self.ctp_results.values(), *self.ctp_picks.values()):
            if old in results:
                results[new] = results.pop(old)
        self.card_rows = [(n, new if g == old else g) for n, g in self.card_rows]
        self.sides = self._build_sides()
        if self.course_card:
            self.apply_course_card(self.course_card)
        elif self.week_card:
            self._allocate_hole_strokes()
        return True

    def current_name(self, g: str) -> str:
        """`g`, or the name it was renamed to since."""
        return self.renamed.get(g, g)

    def play_scramble(self, groups: list[list[str]]) -> bool:
        """GSPro's log showed a scramble (it copies the picked ball onto teammates). That's the format
        whatever the schedule said: the league scores its own format in an app and leaves GSPro on
        stroke play, so a scramble in GSPro is deliberate. `groups` are the GSPro names the log tied
        together as teammates (or the setup screen's two players); a league round keeps its league
        teams. True if anything changed."""
        teams = None
        if not self.is_league and groups:
            teams = {" & ".join(g): list(g) for g in groups}
            for g in self.roster:
                if not any(g in grp for grp in groups):
                    teams[g] = [g]
            self.teams_known = True
        if self.format == "scramble" and (teams is None or teams == self.teams):
            return False
        if teams:
            self.teams = teams
        self.format, self.format_warning = "scramble", None
        self.sides = self._build_sides()
        if self.course_card:
            self.apply_course_card(self.course_card)
        elif self.week_card:
            self._allocate_hole_strokes()
        return True

    def play_alternate(self, groups: list[list[str]]) -> bool:
        """GSPro's own alternate shot mode, picked on the setup screen: its partners share one ball and
        one score, whoever's hitting. A practice round's teams are `groups` (the setup screen's two
        players, or its team colours: pairs, and anyone left alone plays their own ball); a league
        round keeps its league teams. True if anything changed."""
        if not self.is_league:
            named = [n for g in groups for n in g]
            if not any(len(g) == 2 for g in groups) or any(len(g) > 2 for g in groups) \
                    or any(n not in self.roster for n in named) or len(set(named)) != len(named):
                return False
            teams = {" & ".join(g) if len(g) > 1 else g[0]: list(g) for g in groups}
            teams.update({g: [g] for g in self.roster if g not in named})
            if self.format == "alternate" and teams == self.teams:
                return False
            self.teams = teams
            self.teams_known = True
        elif self.format == "alternate" or not all(len(gs) == 2 for gs in self.teams.values()):
            return False
        self.no_scramble = True
        self.format, self.format_warning = "alternate", None
        self.sides = self._build_sides()
        if self.course_card:
            self.apply_course_card(self.course_card)
        elif self.week_card:
            self._allocate_hole_strokes()
        return True

    def reorder_slots(self, slots: list[str | None]) -> bool:
        """GSPro's slots when Play was pressed, the same players in another order than this round was
        built with (swapped on the setup screen after the opener was written): GSPro's log goes by the
        slots, so take them, and name a practice team in their order. True if the order changed."""
        if not self.slot_names or list(slots) == list(self.slot_names) \
                or sorted(n for n in slots if n) != sorted(n for n in self.slot_names if n) \
                or len({n for n in slots if n}) != len([n for n in slots if n]):
            return False
        self.slot_names, self.setup_slots = list(slots), list(slots)
        if not self.is_league and self.teams_known:
            rank = {n: i for i, n in enumerate(slots) if n}
            ordered = [sorted(gs, key=lambda g: rank.get(g, len(rank))) for gs in self.teams.values()]
            self.teams = {" & ".join(gs) if len(gs) > 1 else gs[0]: gs for gs in ordered}
            self.sides = self._build_sides()
            if self.course_card:
                self.apply_course_card(self.course_card)
            elif self.week_card:
                self._allocate_hole_strokes()
        return True

    def _build_sides(self) -> list[Side]:
        sides = []
        if self.format in TEAM_BALL:
            for team, gspro in self.teams.items():
                here = [self.roster.get(g) or g for g in gspro]
                # A practice round has only who's in GSPro: Josh alone in a practice scramble isn't
                # "Josh and Corey" (the booth had Corey playing all night). A GSPro name that is the
                # team's own (one shared ball, no player matched) still stands for the whole team, and so
                # does alternate shot: one profile is both partners taking turns.
                practice_here = (not self.is_league and self.format != "alternate"
                                 and any(self.roster.get(g) for g in gspro))
                players = here if practice_here else (self.league.team_players.get(team) or here)
                whole = set(self.league.team_players.get(team) or players)
                label = team if set(players) == whole else " & ".join(players)
                sides.append(Side(key=team, label=label, players=players, gspro=gspro, team=team))
        else:
            for g, player in self.roster.items():
                name = player or g
                team = self.league.player_team.get(player) if player else None
                sides.append(Side(key=name, label=name, players=[name], gspro=[g], team=team))
        self._assign_strokes(sides)
        return sides

    def _allowances(self) -> list[float]:
        return scoring.allowances(self.format, self.league.data.get("handicap_allowances"))

    def _assign_strokes(self, sides: list[Side]) -> None:
        """Handicap strokes the way Squabbit gives them (shotcast_scoring.round.strokes, the rule the
        server scores with too): by the week's Squabbit card where there is one, else the index scaled
        to the holes played, then the format's allowance. A side with a handicap missing keeps what it has.
        Practice rounds get no strokes - they're gross-only, and the opener says as much, so leaving
        them None keeps the "receiving N handicap strokes" line from contradicting that. A team in a
        flight scored gross gets none either: its net is its gross."""
        if not self.is_league:
            return
        holes = [self.start_hole + seq - 1 for seq in range(1, self.holes + 1)]
        allow = self._allowances()
        for side in sides:
            if side.team and self.league.gross(side.team):
                side.strokes = 0
                continue
            given = scoring.strokes(self.format, [self.league.handicap(p) for p in side.players], holes, allow,
                                    self.week_card)
            if given is not None:
                side.strokes = given

    def gross_side(self, side: Side) -> bool:
        """A league side whose team's flight is scored gross: no handicap strokes, judged on its gross."""
        return self.is_league and bool(side.team) and self.league.gross(side.team)

    def score_word(self, team: str | None) -> str:
        """How a league team's score is said: "gross" in a flight scored gross, else "net"."""
        return "gross" if self.is_league and team and self.league.gross(team) else "net"

    @property
    def all_gross(self) -> bool:
        """Every side of this league round is scored gross: the card's race is gross too."""
        return bool(self.sides) and all(self.gross_side(s) for s in self.sides)

    def _apply_week_card(self) -> None:
        """Squabbit's par and stroke index for the week's tee win over GSPro's card: Squabbit scores
        the league, and a GSPro card's index can differ."""
        for seq in range(1, self.holes + 1):
            hole = str(self.start_hole + seq - 1)
            if self.week_card["par"].get(hole):
                self.par[seq] = int(self.week_card["par"][hole])
            if self.week_card["index"].get(hole):
                self.index[seq] = int(self.week_card["index"][hole])

    def _apply_index_candidates(self) -> None:
        """The first of the week's stroke index candidates that ranks the round's own holes (each a
        positive rank, none twice: the server's results._ranks) is its index, as the server strokes the
        round; none does, and the course card's stands (what the PC sends, which the server takes then).
        What a candidate set for other holes (the start hole since moved) goes, where no card replaced it."""
        was, self._index_set = getattr(self, "_index_set", None) or {}, {}
        for seq, rank in was.items():
            if self.index.get(seq) == rank and not self.course_card:
                del self.index[seq]
        if not self.start_hole or not self.holes:
            return
        holes = [self.start_hole + seq - 1 for seq in range(1, self.holes + 1)]   # (as the course card's go on)
        for cand in self.index_candidates or []:
            ranks = [cand.get(h, 0) for h in holes]
            if all(r > 0 for r in ranks) and len(set(ranks)) == len(ranks):
                self._index_set = dict(zip(range(1, self.holes + 1), ranks))
                self.index.update(self._index_set)
                return

    def solo(self, side: Side | None) -> bool:
        """A one-person team in a scramble or alternate shot (a lone player against a team, or alone in
        GSPro's team mode): nobody to share a ball with, so it's an ordinary individual round."""
        return (self.format in ("scramble", "alternate") and side is not None
                and len(side.players) == 1 and len(side.gspro) == 1)

    def side_format(self, side: Side | None) -> str | None:
        """The format this side actually played: none (individual) for a one-person team."""
        return None if self.solo(side) else self.format

    def player_format(self, player: str | None) -> str | None:
        return self.side_format(self.side_for(player)) if self.format in ("scramble", "alternate") else self.format

    def anonymous_players(self) -> list[str]:
        """Players who share a ball nobody can attribute: their names mustn't go on a shot."""
        if self.format not in TEAM_BALL:
            return []
        return [p for side in self.sides if len(side.gspro) == 1 and len(side.players) > 1 for p in side.players]

    def side_for(self, player: str | None) -> Side | None:
        for side in self.sides:
            if player and (player in side.players or player in side.gspro or player == side.key):
                return side
        return None

    def note_slot_read(self, g: str, idx: int) -> None:
        """A screen read named GSPro player `g` on a shot GSPro's log gave slot `idx`."""
        reads = self.slot_reads.setdefault(g, {})
        reads[idx] = reads.get(idx, 0) + 1

    def _slot_reads_say(self, g: str | None) -> int | None:
        reads = self.slot_reads.get(g) if g else None
        if not reads:
            return None
        idx, n = max(reads.items(), key=lambda kv: kv[1])
        return idx if n >= 2 and n >= 3 * (sum(reads.values()) - n) else None

    def slot_read(self, g: str) -> int | None:
        """The GSPro slot GSPro's round file places `g` in (file_slots), else the one the screen reads
        do: two or more reads there, and at least three times as many as anywhere else (one misread
        doesn't move anyone). None when another player's reads (or the file) claim the same slot too:
        one of them is misread, and the reads can't say which."""
        if (idx := self.file_slots.get(g)) is not None:
            return idx
        idx = self._slot_reads_say(g)
        if idx is None or idx in self.file_slots.values() \
                or any(n != g and n not in self.file_slots and self._slot_reads_say(n) == idx for n in self.slot_reads):
            return None
        return idx

    def learn_slots(self) -> list[str] | None:
        """Move each player the screen reads have placed into their slot of a guessed order. The new
        order when it changed, else None."""
        if not self.slot_guess or not self.slot_names:
            return None
        placed = {g: i for g in self.slot_names if g and (i := self.slot_read(g)) is not None}
        order = list(self.slot_names)
        for g, i in placed.items():
            order += [None] * (i + 1 - len(order))
            j = order.index(g)
            order[i], order[j] = g, order[i]
        while len(order) > len(self.slot_names) and order[-1] is None:
            order.pop()
        if order == self.slot_names:
            return None
        self.slot_names = order
        return order

    def roster_position(self, name: str | None) -> int | None:
        """This name's 0-based GSPro slot index (GSPro names its players by setup slot). Uses the
        captured slot order when present so an unresolved or guest slot doesn't shift later players'
        indices; falls back to roster insertion order otherwise. None when the name isn't found. (The
        caller excludes alternate shot, and only trusts this in multiplayer when slot_names is set.)"""
        if not name:
            return None
        order = self.slot_names if self.slot_names else list(self.roster)
        for i, g in enumerate(order):
            if g and (name == g or name == self.league.match_player(g)):   # g may be None (empty slot)
                return i
        return None

    def hole_number(self, seq: int) -> int | None:
        """The course's hole number, once the starting hole is known (front or back nine)."""
        return None if self.start_hole_assumed else self.start_hole + seq - 1

    def apply_course_card(self, card) -> None:
        """Seed par and stroke index per round-hole from the course's static card. Uses the
        current start hole (the assumed one until the scorecard confirms it), so it's re-applied
        if the start hole is later corrected."""
        self.course_card = card
        for seq in range(1, self.holes + 1):
            hole = self.start_hole + seq - 1
            if hole in card.par:
                self.par[seq] = card.par[hole]
            if hole in card.index:
                self.index[seq] = card.index[hole]
        self._trim_to_holes()
        self._allocate_hole_strokes()

    def _trim_to_holes(self) -> None:
        # A card first applied for 18 holes from hole 1, then cut to a 3-hole round from 16, left
        # seqs 4-18 behind, which were stored as par for "holes 19-33".
        for seq in [q for q in self.par if not 1 <= q <= self.holes]:
            del self.par[seq]
        for seq in [q for q in self.index if not 1 <= q <= self.holes]:
            del self.index[seq]

    def set_holes(self, holes: int, confirmed: bool | None = None) -> None:
        """Correct the round's length (the configured count is a guess until GSPro says otherwise).
        `confirmed` marks the new count as read rather than guessed (None keeps the current mark)."""
        self.holes = holes
        if confirmed is not None:
            self.holes_confirmed = confirmed
        self._trim_to_holes()
        if self.course_card:
            self.apply_course_card(self.course_card)
        elif self.week_card:
            self._allocate_hole_strokes()

    def holes_phrase(self, seqs: list[int]) -> str:
        """"hole 12", "holes 11, 14 and 15", or by position when the starting hole isn't known."""
        if self.start_hole_assumed:
            return _join([self.hole_name(s) for s in seqs])
        numbers = [str(self.hole_number(s)) for s in seqs]
        return ("hole " if len(numbers) == 1 else "holes ") + _join(numbers)

    def hole_name(self, seq: int) -> str:
        number = self.hole_number(seq)
        return f"hole {number}" if number else f"the {_ordinal(seq)} hole of the round"

    # ---- the scorecard --------------------------------------------------------------------

    def apply_scorecard(self, card: Scorecard) -> bool:
        """Takes the scorecard's numbers as the truth. Returns whether it held any of our players."""
        rows, matched = {}, {}
        names = list(card.scores)
        for g, player in self.roster.items():
            wanted = {_norm(g)} | {_norm(a) for a in (self.league.names_for(player) if player else [])}
            match = next((n for n in names if _norm(n) in wanted), None)
            if match is None:
                match = next((n for n in names if name_key(n) == name_key(g)), None)
            if match is None:
                close = difflib.get_close_matches(name_key(g), [name_key(n) for n in names], n=1, cutoff=0.8)
                match = next((n for n in names if close and name_key(n) == close[0]), None)
            if match:
                rows[g] = card.scores[match]
                matched[g] = match
        if not rows:
            return False
        self.card_rows = [(n, next((g for g, m in matched.items() if m == n), None)) for n in names]
        played = sorted({h for row in rows.values() for h in row})
        if self.start_hole_assumed and played:
            self.start_hole, self.start_hole_assumed = played[0], False
            log.info("Round started on hole %s (from the scorecard)", self.start_hole)
            if self.course_card:  # re-map the static card to the now-known holes
                self.apply_course_card(self.course_card)
            elif self.week_card:
                self._allocate_hole_strokes()
        for g, row in rows.items():
            for hole, strokes in row.items():
                seq = hole - self.start_hole + 1
                if 1 <= seq <= self.holes:
                    self.card_scores.setdefault(g, {})[seq] = strokes
                    logged = self.log_scores.get(g, {}).get(seq)
                    if logged is not None and logged != strokes:
                        log.warning("Round %s: the scorecard read %s on hole %s for %s, GSPro's log says %s; "
                                    "keeping the log's", self.id, strokes, hole, g, logged)
        # The static course card is authoritative; the on-screen card only fills gaps.
        for seq in range(1, self.holes + 1):
            hole = self.hole_number(seq)
            if hole in card.par:
                self.par.setdefault(seq, card.par[hole])
            if hole in card.index:
                self.index.setdefault(seq, card.index[hole])
        self.scorecard_seen = True
        self._allocate_hole_strokes()
        return True

    def _allocate_hole_strokes(self) -> None:
        """Strokes go to the hardest holes of the round first (lowest stroke index); a plus handicap
        gives them back from the easiest. With a Squabbit week card, its par and index (and the strokes,
        which can depend on the par of the holes played) are re-applied first, for the current start hole."""
        if self.week_card:
            self._apply_week_card()
            self._assign_strokes(self.sides)
        if getattr(self, "index_candidates", None):   # (a test's stand-in round may have none)
            self._apply_index_candidates()
        for side in self.sides:
            if side.strokes is None:
                continue
            side.hole_strokes = scoring.hole_strokes(side.strokes, range(1, self.holes + 1), self.index)

    def set_log_scores(self, gspro: str, scores: dict[int, int], before: dict[int, int] | None = None) -> None:
        """The holes GSPro's log has this player finished, by hole of the round: the whole set, so a hole
        reopened (a holed putt taken back as a mulligan) drops out again. `before`: those before their
        slot was theirs (slot_since) the log has under the slot they had then."""
        scores = {seq: v for seq, v in scores.items() if 1 <= seq <= self.holes}
        had = self.log_scores.get(gspro, {})
        if (since := self.slot_since.get(gspro, 1)) > 1:   # their slot's earlier holes were someone else's
            scores = {**{seq: v for seq, v in had.items() if seq < since},
                      **{seq: v for seq, v in (before or {}).items() if seq < since},
                      **{seq: v for seq, v in scores.items() if seq >= since}}
        if scores == had:
            return
        for seq in sorted(set(had) | set(scores)):
            if seq not in scores:   # a card read of it is stale too, the partner's row in a shared ball
                side = self.side_for(gspro) if self.format in TEAM_BALL else None
                for g in (side.gspro if side else [gspro]):
                    self.card_scores.get(g, {}).pop(seq, None)
            if had.get(seq) != scores.get(seq):
                log.info("Round %s: %s %s on %s (GSPro's log)", self.id, gspro,
                         f"scored {scores[seq]}" if seq in scores else "reopened", self.hole_name(seq))
        self.log_scores[gspro] = scores

    def reopen(self, gspro: str, seq: int, card: bool = True) -> None:
        """A hole GSPro's log no longer has this player finished, with the rest of their holes as they
        were (their slot isn't known to copy them afresh): as set_log_scores reopens one, card read too
        (though losing their slot has already dropped the log's). Not `card`: the log's score was
        another player's, and their own card read stands."""
        if self.log_scores.get(gspro, {}).pop(seq, None) is not None:
            log.info("Round %s: %s %s on %s (GSPro's log)", self.id, gspro,
                     "reopened" if card else "had another player's score", self.hole_name(seq))
        if not card:
            return
        side = self.side_for(gspro) if self.format in TEAM_BALL else None
        for g in (side.gspro if side else [gspro]):
            self.card_scores.get(g, {}).pop(seq, None)

    def score_of(self, gspro: str, seq: int) -> int | None:
        """One GSPro player's score on a hole of the round: GSPro's log, else the on-screen card."""
        logged = self.log_scores.get(gspro, {}).get(seq)
        return logged if logged is not None else self.card_scores.get(gspro, {}).get(seq)

    def _score_source(self) -> str:
        return "log" if self.log_scores else "scorecard" if self.scorecard_seen else "shots"

    def card_score(self, side: Side, seq: int) -> int | None:
        # The log first across the whole side: in a scramble only the partner whose line followed the
        # ball dropping has a logged score, and the other's card read mustn't undercut it.
        for source in (self.log_scores, self.card_scores):
            values = [source[g][seq] for g in side.gspro if seq in source.get(g, {})]
            if values:
                return min(values) if self.format in TEAM_BALL else values[0]
        return None

    def was_picked_up(self, names: list[str], seq: int) -> bool:
        return any((n, seq) in self.picked_up for n in names)

    def running_to_par(self, player: str | None, records: list = ()) -> int | None:
        """A player's round score to par through the holes they've finished, from our own scores (GSPro's
        log, else the card): None when a hole before the current one has no score or par to count."""
        gspro = [g for g, p in self.roster.items() if g == player or p == player]
        side = self.side_for(player)
        if not player or not (gspro or side):
            return None
        total = 0
        for seq in range(1, self.holes + 1):
            if self.format in TEAM_BALL and side:
                score = self.card_score(side, seq)
            else:
                score = next((v for g in gspro or side.gspro if (v := self.score_of(g, seq)) is not None), None)
            if score is None:
                if seq < self.seq:
                    return None
                continue
            par = self.par.get(seq) or next((r.par for r in records
                                             if r.round_id == self.id and r.hole_seq == seq and r.par), None)
            if not par:
                return None
            total += score - par
        return total

    def par_type_to_par(self, side: Side, through: int, records: list = (),
                        extra: tuple[int, int, int] | None = None) -> dict[int, tuple[int, int]] | None:
        """A side's score to par split by the hole's par (3, 4, 5) over holes 1..`through`, as
        {par: (to_par, holes)}. The par comes from the shots' own HUD read first (the course card can
        mismatch the holes played). `extra` = (seq, strokes, par) supplies a hole not yet on the card
        (a pre-built wrap branch). None when a hole in range has no score or par."""
        tally: dict[int, tuple[int, int]] = {}
        for seq in range(1, through + 1):
            if extra is not None and seq == extra[0]:
                score, par = extra[1], extra[2]
            else:
                score = self.card_score(side, seq)
                par = next((r.par for r in records if r.round_id == self.id and r.hole_seq == seq and r.par),
                           None) or self.par.get(seq)
            if score is None or not par:
                return None
            to_par, holes = tally.get(par, (0, 0))
            tally[par] = (to_par + score - par, holes + 1)
        return tally

    def complete(self) -> bool:
        return all(self.card_score(side, seq) is not None for side in self.sides for seq in range(1, self.holes + 1)
                   if self.plays(side, seq))

    # ---- stats ----------------------------------------------------------------------------

    def side_stats(self, side: Side, records: list, final_override: int | None = None) -> SideStats:
        mine = [r for r in records if r.round_id == self.id and not r.mulligan
                and (r.player in side.players or r.player in side.gspro)]
        stats = SideStats(source=self._score_source())
        scramble = self.side_format(side) == "scramble"
        fir, fir_tries, gir, gir_tries = 0, 0, 0, 0
        scr, scr_tries, sand, sand_tries = 0, 0, 0, 0
        for seq in range(1, (self.stats_through or self.holes) + 1):
            recs = sorted((r for r in mine if r.hole_seq == seq), key=lambda r: r.shot.timestamp or 0)
            par = self.par.get(seq) or next((r.par for r in recs if r.par), None)
            numbers = sorted({r.shot_number for r in recs if r.shot_number})
            green = [r for r in recs if r.lie_before == "green"]
            score = self.card_score(side, seq)
            picked = self.was_picked_up([*side.gspro, *side.players], seq)
            if score is None and self.plays(side, seq):   # a hole they left mid-way: unscored
                score = _score_from_shots(recs, numbers, green)
            # The closer is pre-built before the final putt drops, branched by the score this side
            # might finish the last hole on; `final_override` supplies that hypothetical last-hole
            # score so the branch's whole-round totals are right for it.
            if final_override is not None and seq == self.holes:
                score = final_override
            if score is not None:
                stats.scores[seq] = score
                stats.gross += score
                stats.holes_scored += 1
                if par:
                    stats.par += par
                    stats.pars[seq] = par
            # Penalties and the longest drive come from full shots already on the card, so count them
            # even for the overridden last hole (the closer is pre-built with the ball on the green and
            # those shots already struck); otherwise a pre-built closer under-reports both.
            if recs:
                stats.penalties += sum(b - a - 1 for a, b in zip(numbers, numbers[1:]) if b - a > 1)
                if any("in_water" in r.tags for r in recs):
                    stats.water_holes.append(seq)
                for r in recs:
                    if is_drive(r.shot.club, r.shot.is_putt, r.shot_number, r.lie_before,
                                to_yards(r.to_pin_before or (r.hud.to_pin if r.hud else None))):
                        drive = _drive_yards(r)
                        if drive and (stats.longest_drive is None or drive > stats.longest_drive):
                            stats.longest_drive = drive
            if not recs or not par:
                continue
            if final_override is not None and seq == self.holes:
                # The closer is pre-built with the ball already on the last green, so that hole's tee
                # shot and green are known; only the putts are still to come, and the branch's score says
                # how many. Leaving the hole out made a closer call one fairway "all night" when the
                # last drive was the second.
                if par >= 4 and (hit := _fairway_hit(recs, scramble)) is not None:
                    fir_tries += 1
                    fir += hit
                if (reached := _green_reached_at(recs)) is not None and score is not None:
                    hole_gir = reached <= par - 1
                    gir_tries, gir = gir_tries + 1, gir + hole_gir
                    if not hole_gir:
                        scr_tries, scr = scr_tries + 1, scr + (score <= par)
                    if (putts := score - reached + 1) > 0:
                        stats.putts += putts
                        stats.putt_holes += 1
                        stats.one_putts += putts == 1
                        stats.three_putts += putts >= 3
                if (saved := _sand_save(recs, score)) is not None:
                    sand_tries, sand = sand_tries + 1, sand + saved
                continue
            if par >= 4 and (hit := _fairway_hit(recs, scramble)) is not None:
                fir_tries += 1
                fir += hit
            # GIR. The authoritative "settled on the green" signal is a shot PLAYED from the green (a
            # putt; lie_before == green), not a shot's own landing lie (that reads the touchdown spot).
            first_green = min((r.shot_number for r in green if r.shot_number), default=None)
            hole_gir = None   # unknown when the reads can't place it
            if first_green:
                hole_gir = first_green <= par - 1
                gir_tries += 1
                gir += hole_gir
            elif green:
                pass  # a putt was played but its shot number didn't OCR; can't place the GIR, so skip it
            elif score is not None and score <= par - 2 and all(r.lie_before for r in recs):
                hole_gir = True
                gir_tries, gir = gir_tries + 1, gir + 1  # holed from off the green
            elif score is not None and all(r.lie_before for r in recs):
                # No putt was played, so the putt signal can't see it. A conceded STIFF (an approach
                # that settled on the green in regulation, then the short putt conceded) is still a GIR,
                # so check the regulation shot's settled finish lie: a non-putt that stopped on the
                # green by the regulation stroke (<= par - 2) hit it; otherwise it's a miss (up-and-down
                # from off the green, or the green reached late). The lie decides, not the club: a putter
                # from the fringe that finished on the green reached it too. No stroke was played from the
                # green, so one that stayed there is the last: a stroke after it (in a scramble, any
                # partner's) was played from off the green, and the ball wasn't on it after all (a misread).
                reached = any(_finished_on_green(r) for i, r in enumerate(recs)
                              if r.shot_number and r.shot_number <= par - 2 and r.picked is not False
                              and all(x.shot_number == r.shot_number for x in recs[i + 1:]))
                hole_gir = reached
                gir_tries += 1
                gir += reached
            # Scrambling as the PGA Tour counts it: every green missed in regulation is a chance, saved
            # by par or better, whatever the next stroke was (a putt from the fringe included). When the
            # reads couldn't place the GIR, a non-putt played from off the green at or past the
            # regulation stroke (par - 1) still says the green was missed.
            recoveries = [r for r in recs if not r.shot.is_putt and r.lie_before not in (None, "green")
                          and r.shot_number and r.shot_number >= par - 1]
            if score is not None and (hole_gir is False or (hole_gir is None and recoveries)):
                scr_tries += 1
                scr += score <= par
            # Sand saves. In a scramble every partner plays from the team's ball, so the lie a stroke was
            # played from is the team's, whichever ball was then picked.
            if (saved := _sand_save(recs, score)) is not None:
                sand_tries += 1
                sand += saved
            # Putts as the PGA Tour counts them: every stroke played from the green, whatever the club
            # (a wedge chipped off the green is a putt), and none from off it (a putt from the fringe
            # isn't). A putter stroke whose lie wasn't read is given the benefit of the doubt. Strokes the
            # card has past the last one recorded are the conceded tap-in, counted once the ball was on
            # the green (a putt was struck, or the last shot finished there).
            putt_recs = [r for r in recs if r.lie_before == "green" or (r.shot.is_putt and r.lie_before is None)]
            last = max((r for r in recs if r.shot_number), key=lambda r: r.shot_number, default=None)
            on_green = bool(putt_recs) or any(r.shot.is_putt for r in recs) or (last is not None and _finished_on_green(last))
            conceded = score - numbers[-1] if score is not None and numbers and score > numbers[-1] \
                and not picked else 0
            putts = len(putt_recs) + (conceded if on_green else 0)
            # Holed from off the green (a chip-in, an ace): the card ends on a tracked full shot.
            holed_off = not putt_recs and bool(numbers) and score == numbers[-1] and all(r.lie_before for r in recs)
            if scramble:
                # Both partners putt from the team's ball, so each putt has two records: count the
                # strokes, not the records. The conceded tap-in counts once the team's ball was on the
                # green (a stroke from it, or the last stroke's picked ball finished there).
                strokes = {r.shot_number for r in putt_recs if r.shot_number}
                on_green = bool(strokes) or any(_finished_on_green(r) for r in recs
                                                if numbers and r.shot_number == numbers[-1] and r.picked is not False)
                putts = 0 if picked else len(strokes) + (conceded if on_green else 0)
                holed_off = holed_off and not picked
            if putts > 0 or holed_off:
                stats.putts += putts
                stats.putt_holes += 1
                stats.one_putts += putts == 1
                stats.three_putts += putts >= 3
        stats.fir, stats.gir = (fir, fir_tries), (gir, gir_tries)
        stats.scramble, stats.sand = (scr, scr_tries), (sand, sand_tries)
        return stats

    def player_stats(self, player: str, records: list) -> SideStats:
        """Per-individual-player version of side_stats: FIR/GIR/scrambling/sand saves from one player's
        OWN shots, for per-player season stats. The hole score comes from the player's own scorecard row
        (card_scores is keyed by GSPro name) - the authoritative source side_stats uses, which counts
        conceded tap-ins and holes that ended with no putt that the shot records alone miss; it falls
        back to the last stroke seen only when there is no card row. GIR, scrambling and sand are read
        from one's own ball but are only meaningful in an individual-ball format (in a scramble the
        partners share the selected ball, so the green/score aren't a single player's), so the caller
        gates all three to those formats; FIR (one's own tee shot) is genuine per-player in any format.
        The hole loop mirrors side_stats."""
        mine = [r for r in records if r.round_id == self.id and not r.mulligan and r.player == player]
        stats = SideStats(source=self._score_source())
        scramble = self.player_format(player) == "scramble"
        # card_scores is keyed by the raw GSPro name; ShotRecord.player is the ROSTER name (match_player),
        # or the raw GSPro text on a match miss. Map through self.roster {gspro: roster} to this player's
        # GSPro name(s), so the card row is actually found (g == player covers the match-miss fallback).
        gspro = [g for g, p in self.roster.items() if g == player or p == player]
        fir, fir_tries, gir, gir_tries = 0, 0, 0, 0
        scr, scr_tries, sand, sand_tries = 0, 0, 0, 0
        for seq in range(1, (self.stats_through or self.holes) + 1):
            recs = sorted((r for r in mine if r.hole_seq == seq), key=lambda r: r.shot.timestamp or 0)
            par = self.par.get(seq) or next((r.par for r in recs if r.par), None)
            numbers = sorted({r.shot_number for r in recs if r.shot_number})
            green = [r for r in recs if r.lie_before == "green"]
            score = next((v for g in gspro if (v := self.score_of(g, seq)) is not None), None)
            if self.format in TEAM_BALL and (side := self.side_for(player)):
                score = self.card_score(side, seq)   # a shared ball: everyone's score is the team's
            picked = self.was_picked_up([*gspro, player], seq)
            if score is None and all(self.playing(g, seq) for g in gspro):   # a hole they left mid-way: unscored
                score = _score_from_shots(recs, numbers, green)
            if score is not None:
                stats.scores[seq] = score
                stats.gross += score
                stats.holes_scored += 1
                if par:
                    stats.par += par
                    stats.pars[seq] = par
            if not recs or not par:
                continue
            tee = [r for r in recs if r.shot_number == 1 and _rest_lie(r)]
            if par >= 4 and tee:
                fir_tries += 1
                fir += any(_rest_lie(r) == "fairway" for r in tee)
            elif par >= 4 and self.player_format(player) not in TEAM_BALL \
                    and (hit := _own_tee_ball_fairway(recs)) is not None:
                fir_tries += 1
                fir += hit
            first_green = min((r.shot_number for r in green if r.shot_number), default=None)
            hole_gir = None   # unknown when the reads can't place it
            if first_green:
                hole_gir = first_green <= par - 1
                gir_tries += 1
                gir += hole_gir
            elif green:
                pass  # a putt was played but its shot number didn't OCR; can't place the GIR, so skip it
            elif score is not None and score <= par - 2 and all(r.lie_before for r in recs):
                hole_gir = True
                gir_tries, gir = gir_tries + 1, gir + 1  # holed from off the green
            elif score is not None and all(r.lie_before for r in recs):
                # No green-putt record because the approach finished inside the gimme and the tap-in was
                # conceded. One stroke short of the card = a single conceded putt, so the last recorded
                # shot is the one that reached the green: a GIR if it was at or before regulation.
                # (Or its corrected lie has it on the green: no stroke was played from the green, so
                # only the last one can have stayed there, when every stroke's number says which that is.)
                hole_gir = bool(numbers) and numbers[-1] <= par - 2 and (score == numbers[-1] + 1 or (
                    all(r.shot_number for r in recs)
                    and any(_finished_on_green(r) for r in recs if r.shot_number == numbers[-1])))
                gir_tries += 1
                gir += hole_gir
            # Scrambling as the PGA Tour counts it (see side_stats): every missed green is a chance.
            recoveries = [r for r in recs if not r.shot.is_putt and r.lie_before not in (None, "green")
                          and r.shot_number and r.shot_number >= par - 1]
            if score is not None and (hole_gir is False or (hole_gir is None and recoveries)):
                scr_tries += 1
                scr += score <= par
            # Sand saves (skipped for scramble, where the pooled two balls can't say which the team played).
            if not scramble and (saved := _sand_save(recs, score)) is not None:
                sand_tries += 1
                sand += saved
            # Putts per hole, from this player's own green shots. Skipped in a scramble, where both
            # partners putt the one selected ball, so the count isn't a single player's (matches
            # side_stats; the hole-score season stats are gated to individual-ball formats anyway).
            # Putts as the PGA Tour counts them: every stroke played from the green, whatever the club
            # (a wedge chipped off the green is a putt), and none from off it (a putt from the fringe
            # isn't). A putter stroke whose lie wasn't read is given the benefit of the doubt. Strokes the
            # card has past the last one recorded are the conceded tap-in, counted once the ball was on
            # the green (a putt was struck, or the last shot finished there).
            putt_recs = [r for r in recs if r.lie_before == "green" or (r.shot.is_putt and r.lie_before is None)]
            last = max((r for r in recs if r.shot_number), key=lambda r: r.shot_number, default=None)
            on_green = bool(putt_recs) or any(r.shot.is_putt for r in recs) or (last is not None and _finished_on_green(last))
            conceded = score - numbers[-1] if score is not None and numbers and score > numbers[-1] \
                and not picked else 0
            putts = len(putt_recs) + (conceded if on_green else 0)
            # Holed from off the green (a chip-in, an ace): the card ends on a tracked full shot.
            holed_off = not putt_recs and bool(numbers) and score == numbers[-1] and all(r.lie_before for r in recs)
            if (putts or holed_off) and not scramble:
                stats.putts += putts
                stats.putt_holes += 1
                stats.one_putts += putts == 1
                stats.three_putts += putts >= 3
        stats.fir, stats.gir = (fir, fir_tries), (gir, gir_tries)
        stats.scramble, stats.sand = (scr, scr_tries), (sand, sand_tries)
        return stats

    # ---- facts for the booth --------------------------------------------------------------

    def describe_side(self, side: Side) -> str:
        if self.format in TEAM_BALL:
            return f"{side.label} ({' and '.join(side.players)}, one ball)"
        return side.label + (f" ({side.team})" if side.team and side.team != side.label else "")

    def teams_guessed(self) -> bool:
        """A practice scramble of several players whose teams GSPro hasn't shown yet: its sides are the
        league teams, a guess."""
        return not self.is_league and self.format == "scramble" and not self.teams_known and len(self.roster) > 1

    def format_facts(self) -> list[str]:
        if not self.format:
            return []
        about = FORMATS[self.format].replace(" net ", " gross ") if self.all_gross else FORMATS[self.format]
        if not self.all_gross and (gross := [s.label for s in self.sides if self.gross_side(s)]):
            net = [s.label for s in self.sides if not self.gross_side(s)]
            about = (FORMATS[self.format].replace(" net ", " ") + f" {_join(gross)} count{'s' if len(gross) == 1 else ''} "
                     f"gross scores (no handicap strokes); {_join(net)} count{'s' if len(net) == 1 else ''} net scores.")
        facts = [f"This round's format: {FORMAT_NAMES[self.format]}. {about}"]
        if self.anonymous_players():
            if self.format == "alternate":
                facts[0] += " " + ALTERNATE_UNNAMED
            facts.append("Never credit a shot to one player by name; talk about the team, or say \"they\".")
        return facts

    def opening_facts(self, season: dict[str, dict], first_up: str | None, hole: str | None) -> list[str]:
        facts = []
        if self.is_tournament and not self.is_league:
            facts.append("This is a tournament round on the Simulator Golf Tour, not a league match: no league points, "
                         "standings, handicap strokes or closest-to-the-pin in this round. Say it's a tournament "
                         "round once, in passing; never call it practice. League history is still fair game for color.")
        elif not self.is_league:
            facts.append("This is a practice round, not a league match: no points, standings, handicap strokes "
                         "or closest-to-the-pin in this round, just the golf. Say it's practice once, in passing, "
                         "not repeatedly. League history and past results are still fair game for color.")
        if self.course:
            facts.append(f"Course: {self.course}.")
        if hole:
            facts.append(f"First hole: {hole}.")
        if self.holes_confirmed:
            facts.append(f"Holes in this round: {self.holes}.")
        else:
            facts.append("How many holes this round is isn't known yet: don't say a number of holes (no "
                         "\"eighteen holes\" or \"nine holes\").")
        if self.schedule.get("week"):
            total = self.league.data.get("total_weeks")
            week = f"League week {self.schedule['week']}" + (f" of {total}" if total else "")
            if self.schedule.get("holes"):
                week += f": {self.schedule['holes']}"
            if self.schedule.get("tees"):
                week += f", {self.schedule['tees']} tees"
            if self.schedule.get("end_date"):
                week += f", to be played by {self.schedule['end_date']}"
            facts.append(week + ".")
        if self.ctp_holes:
            facts.append("Closest-to-the-pin holes this week: " + " and ".join(str(h) for h in self.ctp_holes) + ".")
        facts += self.format_facts()
        if self.is_league and self.all_gross:
            facts.append("This round is in a flight scored gross: no handicap strokes, a round is judged on the "
                         "gross score. Don't mention handicaps or net scores.")
        elif gross := [s.label for s in self.sides if self.is_league and self.gross_side(s)]:
            net = [s.label for s in self.sides if not self.gross_side(s)]
            facts.append(f"This is a handicap league, but its flights are scored differently: {_join(net)} "
                         f"{'is' if len(net) == 1 else 'are'} judged on the net score (gross minus handicap strokes), "
                         f"so a big gross number can still be a good round; {_join(gross)} "
                         f"play{'s' if len(gross) == 1 else ''} in a flight scored gross: no handicap strokes, judged "
                         "on the gross score.")
        elif self.is_league:
            facts.append("This is a handicap league: a round is judged on the net score (gross minus handicap "
                         "strokes), so a big gross number can still be a good round.")
        guessed = self.teams_guessed()
        if guessed:
            facts.append("This scramble's teams aren't known yet: GSPro pairs the players after everyone's first "
                         "tee shot, and they needn't be league partners. Don't say who's partnered with whom, or "
                         "that anyone is playing alone or flying solo; any league team below is league history only.")
        for side in self.sides:
            if guessed:
                facts += [f"Playing: {p}." for p in side.players]
                facts += _season_facts(side.label, season.get(side.key), self.holes, self.is_league, self.is_tournament)
                continue
            line = f"Playing: {self.describe_side(side)}"
            if side.strokes is not None and not self.gross_side(side):
                line += f", receiving {side.strokes} handicap strokes over these {self.holes} holes"
            facts.append(line + ".")
            facts += _season_facts(side.label, season.get(side.key), self.holes, self.is_league, self.is_tournament,
                                   self.gross_side(side))
        if first_up:
            facts.append(f"First on the tee: {first_up}.")
        return facts

    def closing_facts(self, records: list, season: dict[str, dict],
                      final_overrides: dict[str, int] | None = None,
                      week_ctp: dict[int, tuple[str, str, float]] | None = None) -> list[str]:
        """`week_ctp`: the week's best earlier tee shot per closest-to-the-pin hole (who, distance text,
        yards), so tonight's best can be put against it; None when the week can't be counted."""
        facts = self.format_facts()
        if self.course:
            facts.append(f"Course: {self.course}.")
        if self.stats_through and self.stats_through < self.holes:
            facts.append(f"The round was ended early, after {self.stats_through} of {self.holes} holes. "
                         f"Everything here covers only those {self.stats_through}, and there is no finished "
                         f"{self.holes}-hole score: sign off on the holes that were played and don't call it "
                         "a completed round.")
        ov = final_overrides or {}
        all_stats = {side.key: self.side_stats(side, records, ov.get(side.key)) for side in self.sides}
        if any(s.source == "shots" for s in all_stats.values()):
            facts.append("Scores were counted from the shots seen; the scorecard wasn't read.")
        for side in self.sides:
            facts += self._side_facts(side, all_stats[side.key], season.get(side.key))
        facts += self._team_facts(all_stats)
        for seq, results in sorted(self.ctp_results.items()):
            who, distance = min(results.items(), key=lambda kv: to_yards(kv[1]) or 999)
            fact = f"Closest to the pin today on {self.hole_name(seq)}: {who}, {ctp_feet(distance)} from the hole"
            mine = to_yards(distance)
            if week_ctp is None or mine is None:
                facts.append(fact + " (it's up against the rest of the league's tee shots this week).")
                continue
            prior = week_ctp.get(self.hole_number(seq))
            if prior is None:
                facts.append(fact + ". That's the closest on this hole this week so far.")
            elif mine < prior[2]:
                facts.append(fact + f". That's the closest on this hole this week so far, inside {prior[0]}'s "
                             f"{prior[1]} from an earlier round.")
            else:
                facts.append(fact + f". {prior[0]}'s {prior[1]} from an earlier round this week is still closer.")
        chips = [r for r in records if r.round_id == self.id and not r.mulligan and r.lie_before == "green"
                 and not r.shot.is_putt and wrong_green_yards(r.lie_before, r.to_pin_before) is None
                 and (not self.stats_through or r.hole_seq <= self.stats_through)]
        for r in sorted(chips, key=lambda r: (r.hole_seq, r.shot.timestamp or 0)):
            club = f"the {name}" if (name := club_name(r.shot.club)) else "a club other than the putter"
            facts.append(f"A moment worth a callback: {r.player or 'a player'} chipped off the green with "
                         f"{club} instead of putting on {self.hole_name(r.hole_seq)}.")
        return facts

    def net_to_par(self, side: Side, stats: SideStats) -> int | None:
        if side.strokes is None or stats.holes_scored < self.holes or not stats.par:
            return None
        return stats.gross - side.strokes - stats.par

    def net_to_par_played(self, side: Side, stats: SideStats) -> int | None:
        """Net to par over just the holes scored (a round quit early): only the handicap strokes that
        fall on those holes count. None without strokes or a par for every scored hole."""
        if side.strokes is None or not stats.scores or (side.strokes and not side.hole_strokes):
            return None
        pars = [self.par.get(seq) for seq in stats.scores]
        if not all(pars):
            return None
        return sum(stats.scores.values()) - sum(side.hole_strokes.get(seq, 0) for seq in stats.scores) - sum(pars)

    def first_nine(self, stats: SideStats, hole_strokes: dict[int, int] | None = None) \
            -> tuple[int, int | None] | None:
        """(gross to par, net to par) over the first nine holes played, in round order. The season
        ranks rounds per nine; a round quit at eleven holes would otherwise be prorated to a score
        nobody shot (four over through eleven stored as 3.3), so an early exit contributes the nine
        it actually finished instead. None when fewer than nine holes were scored, or a par is
        missing from them. Net is None without `hole_strokes` (see `hole_strokes_for`)."""
        seqs = sorted(stats.scores)[:COUNTS_AS_ROUND_HOLES]
        if len(seqs) < COUNTS_AS_ROUND_HOLES:
            return None
        pars = [self.par.get(seq) for seq in seqs]
        if not all(pars):
            return None
        gross = sum(stats.scores[seq] for seq in seqs) - sum(pars)
        if hole_strokes is None:
            return gross, None
        return gross, gross - sum(hole_strokes.get(seq, 0) for seq in seqs)

    @staticmethod
    def hole_strokes_for(side: Side) -> dict[int, int] | None:
        """A side's per-hole handicap strokes, or None when no net score can be worked out: no
        handicap at all, or strokes owed with no per-hole allocation. Same rule as net_to_par_played."""
        if side.strokes is None or (side.strokes and not side.hole_strokes):
            return None
        return side.hole_strokes or {}

    def team_net(self, team: str) -> tuple[int, int] | None:
        """A league team's net to par so far, the way Squabbit's leaderboard scores it: (net to par,
        holes counted). Scramble and alternate: the team's ball. Best ball: the better net each hole.
        Aggregate: both nets. A format's max hole score caps a blow-up hole. Counts the holes every one
        of the team's sides has scored. None without strokes, or with a partner missing from the round
        (the leaderboard's team score needs both)."""
        holes = self.team_holes(team)
        return (sum(holes.values()), len(holes)) if holes else None

    def team_holes(self, team: str) -> dict[int, int] | None:
        """team_net hole by hole: each counted hole's team net to par, keyed by the round's hole
        sequence (1..holes). None when team_net would be."""
        # (an individual league's stroke play: each one-player team is its player's own net)
        fmt = self.format or ("aggregate" if self.league.individual else None)
        if fmt is None or not self.is_league:
            return None
        seqs = range(1, self.holes + 1)
        sides = [scoring.SideCard(s.players, {q: self.card_score(s, q) for q in seqs}, s.strokes, s.hole_strokes)
                 for s in self.sides if (s.team or s.key) == team]
        return scoring.team_holes(fmt, sides, self.par, seqs, self.week_card,
                                  self.league.team_players.get(team))

    def team_gross(self, team: str) -> tuple[int, int, list[tuple[Side, int]]] | None:
        """A best-ball team's running GROSS score to par: (team to par, holes counted, each partner's own
        to par over those holes). Counts holes every partner in the round has finished, so it sits
        alongside GSPro's per-player HUD score, which is the individual's. None outside best ball or
        without at least two partners in the round."""
        if self.format != "best_ball":
            return None
        sides = [s for s in self.sides if s.team == team]
        if len(sides) < 2:
            return None
        seqs = [q for q in range(1, self.holes + 1)
                if self.par.get(q) and all(self.card_score(s, q) is not None for s in sides)]
        if not seqs:
            return 0, 0, [(s, 0) for s in sides]
        team_total = sum(min(self.card_score(s, q) for s in sides) - self.par[q] for q in seqs)
        own = [(s, sum(self.card_score(s, q) - self.par[q] for q in seqs)) for s in sides]
        return team_total, len(seqs), own

    COMEBACK_SHOTS = 3   # a new leader who was this far back earlier in the round has come back

    def _competitors(self) -> list[tuple[str, list[Side]]]:
        """Who's racing on the card: each team in a league best ball or team sum, else each side."""
        if self.format in ("best_ball", "aggregate"):
            groups: dict[str, list[Side]] = {}
            for s in self.sides:
                groups.setdefault(s.team or s.key, []).append(s)
            if any(len(g) > 1 for g in groups.values()):
                return [(self.league.team_name(k) if g[0].team else g[0].label, g) for k, g in groups.items()]
        return [(s.label, [s]) for s in self.sides]

    def lead_change_facts(self, through: int, extra: tuple[str, int, int] | None = None) -> list[str]:
        """A change at the top of the card with hole `through` (a new outright leader, a tie for the lead,
        a tie broken), and a comeback when the new leader was COMEBACK_SHOTS or more back earlier on.
        Totals strokes, not to par (par cancels out between sides), net when every side's handicap
        strokes are known in a league round. `extra` = (side key, seq, strokes): a pre-built wrap
        branch's score for a hole the card doesn't have yet. Nothing unless every competitor has a score
        on every hole through `through`."""
        if through < 2 or (run := self._running_totals(through, extra)) is None:
            return []
        names, totals, net = run

        def leaders(i: int) -> list[int]:
            low = min(t[i] for t in totals)
            return [c for c, t in enumerate(totals) if t[i] == low]

        before, now = leaders(through - 2), leaders(through - 1)
        if set(before) == set(now):
            return []
        card = f"on the card ({self._card_word(net)})" if self.is_league else "on the card"
        was = (f"{names[before[0]]} led alone" if len(before) == 1
               else f"{_join([names[c] for c in before])} were tied for the lead")
        if len(now) == 1:
            lead = now[0]
            margin = min(t[through - 1] for c, t in enumerate(totals) if c != lead) - totals[lead][through - 1]
            fact = (f"Lead change {card} with this hole: {names[lead]} now leads outright, by {margin} "
                    f"shot{'s' if margin != 1 else ''}, after {through} holes. Before this hole {was}.")
            back = max(totals[lead][i] - min(t[i] for t in totals) for i in range(through - 1))
            facts = [fact]
            if back >= self.COMEBACK_SHOTS:
                facts.append(f"Comeback: {names[lead]} was {back} shots off the lead earlier in this round.")
            return facts
        return [f"Tied for the lead {card} after {through} holes: {_join([names[c] for c in now])}. "
                f"Before this hole {was}."]

    def standing_fact(self, through: int, extra: tuple[str, int, int] | None = None) -> str | None:
        """Who leads on the card after hole `through`, and by how much (the same count as lead changes).
        `extra`: a pre-built wrap branch's score, as for lead_change_facts."""
        if through < 1 or (run := self._running_totals(through, extra)) is None:
            return None
        names, totals, net = run
        now = [t[through - 1] for t in totals]
        low = min(now)
        leads = [names[c] for c, v in enumerate(now) if v == low]
        card = f" ({self._card_word(net)})" if self.is_league else ""
        n = f"{through} hole{'s' if through != 1 else ''}"
        # Who's behind, and by how many, named: given only the leader, a line had the leader "one behind".
        back = "".join(f"; {names[c]} is {v - low} back" for c, v in sorted(enumerate(now), key=lambda x: x[1])
                       if v != low)
        if len(leads) > 1:
            return f"On the card{card} after {n}: {_join(leads)} are tied for the lead{back}."
        margin = min(v for v in now if v != low) - low
        return f"On the card{card} after {n}: {leads[0]} leads by {margin} shot{'s' if margin != 1 else ''}{back}."

    def _card_word(self, net: bool) -> str:
        """How the card's league totals are scored: net, gross, or each side as its flight is."""
        if not net or self.all_gross:
            return "gross"
        return "net or gross, as each team's flight is scored" if any(map(self.gross_side, self.sides)) else "net"

    def _running_totals(self, through: int, extra: tuple[str, int, int] | None = None):
        """(competitor names, each one's running total after holes 1..through, net or not), or None
        with fewer than two competitors or a score missing."""
        comps = self._competitors()
        if len(comps) < 2:
            return None
        sides = [s for _, g in comps for s in g]
        net = self.is_league and all(s.strokes is not None and (s.strokes == 0 or s.hole_strokes) for s in sides)

        def hole(s: Side, q: int) -> int | None:
            v = extra[2] if extra and extra[0] == s.key and extra[1] == q else self.card_score(s, q)
            if v is None:
                return None
            got = s.hole_strokes.get(q, 0)
            # The league's blow-up cap, as team_net and the leaderboard score it.
            if self.week_card and self.par.get(q) and (cap := handicap.hole_cap(self.week_card, self.par[q], got)) is not None:
                v = min(v, cap)
            return v - (got if net else 0)

        totals: list[list[int]] = []   # per competitor: running total after each hole 1..through
        for _, g in comps:
            run, out = 0, []
            for q in range(1, through + 1):
                vals = [hole(s, q) for s in g]
                if None in vals:
                    return None
                run += min(vals) if self.format == "best_ball" and len(g) > 1 else sum(vals)
                out.append(run)
            totals.append(out)
        return [n for n, _ in comps], totals, net

    def _practice_form_fact(self, side: Side, s: SideStats) -> str | None:
        """A practice round has no net scoring, but a solo player's handicap still says whether they
        played well: their gross against what the index predicts for the holes played."""
        if self.is_league or len(side.players) != 1 or s.holes_scored < self.holes or not s.par:
            return None
        index = self.league.handicap(side.players[0])
        if index is None:
            return None
        expected = index * self.holes / 18
        diff = (s.gross - s.par) - expected
        verdict = ("well better than" if diff <= -2 else "a little better than" if diff < -0.5
                   else "right around" if diff <= 0.5 else "a little worse than" if diff < 2 else "well worse than")
        return (f"{side.label} plays off a {index:g} handicap index, which predicts about "
                f"{to_par(round(expected))} over {self.holes} holes; {to_par(s.gross - s.par)} is {verdict} that, "
                f"a gauge of form. There's no net score or match in this round, so don't announce one.")

    def _to_par_path(self, s: SideStats) -> str | None:
        """Where the score stood against par after each hole, as runs ("even par after hole 1; 1 under
        par after holes 2 to 7; ..."), so the closer can't claim a lead or a red number held all round
        when it didn't. None unless holes 1..n were all scored on known pars (the card's, or the
        shots' where the card has none, as side_stats resolved them)."""
        seqs = sorted(s.scores)
        if len(seqs) < 2 or seqs != list(range(1, len(seqs) + 1)) or any(q not in s.pars for q in seqs):
            return None
        runs: list[tuple[int, list[int]]] = []
        total = 0
        for q in seqs:
            total += s.scores[q] - s.pars[q]
            if runs and runs[-1][0] == total:
                runs[-1][1].append(q)
            else:
                runs.append((total, [q]))
        return "; ".join(f"{to_par(v)} after {self._holes_span(qs)}" for v, qs in runs)

    def _holes_span(self, seqs: list[int]) -> str:
        """holes_phrase, with a run of three or more as a range ("holes 2 to 7")."""
        if len(seqs) < 3:
            return self.holes_phrase(seqs)
        if self.start_hole_assumed:
            return f"the {_ordinal(seqs[0])} to {_ordinal(seqs[-1])} holes of the round"
        return f"holes {self.hole_number(seqs[0])} to {self.hole_number(seqs[-1])}"

    def _side_facts(self, side: Side, s: SideStats, season: dict | None) -> list[str]:
        who = side.label
        if not s.holes_scored:
            return [f"{who}: no scores recorded."]
        facts = []
        line = f"{who}: gross {s.gross} over {s.holes_scored} holes"
        if s.par:
            line += f" ({to_par(s.gross - s.par)}, par {s.par})"
        net = None if self.gross_side(side) else self.net_to_par(side, s)
        if net is not None:
            line += (f"; with {side.strokes} handicap strokes that's a net {s.gross - side.strokes}, "
                     f"net {to_par(net)}")
        facts.append(line + ".")
        if net is None and (form := self._practice_form_fact(side, s)):
            facts.append(form)
        elif net is None:
            # A league player may have no handicap yet: judge against par rather than announcing a
            # missing handicap.
            facts.append(f"{who}'s score is gross only: judge it against par, and don't mention handicaps "
                         f"or net scores.")
        if net is not None:
            verdict = ("better than their handicap" if net < 0 else "right on their handicap" if net == 0
                       else "worse than their handicap")
            facts.append(f"Against the handicap, {who} played {verdict}.")
        counts: dict[str, list[int]] = {}
        for seq, strokes in s.scores.items():
            if par := self.par.get(seq):
                counts.setdefault(result_name(strokes - par), []).append(seq)
        if counts:
            order = ["albatross", "eagle", "birdie", "par", "bogey", "double bogey", "triple bogey or worse"]
            parts = []
            for name in order:
                if name in counts:
                    holes = counts[name]
                    label = name if len(holes) == 1 else name.replace("bogey", "bogeys").replace("birdie", "birdies") \
                        .replace("eagle", "eagles").replace("par", "pars")
                    where = None if name == "par" else self.holes_phrase(holes)
                    parts.append(f"{len(holes)} {label}" + (f" ({where})" if where else ""))
            facts.append(f"{possessive(who)} card: " + ", ".join(parts) + ".")
        if path := self._to_par_path(s):
            facts.append(f"{possessive(who)} score against par as the round went: {path}.")
        hit, tries = s.fir
        if tries:
            facts.append(f"{who} hit {hit} of {tries} fairways off the tee on the par 4s and 5s.")
        hit, tries = s.gir
        if tries:
            facts.append(f"{who} hit {hit} of {tries} greens in regulation.")
        hit, tries = s.scramble
        if tries:
            facts.append(f"{who} got up and down {hit} of {tries} times after missing the green.")
        hit, tries = s.sand
        if tries:
            facts.append(f"{who} got up and down from a greenside bunker {hit} of {tries} times.")
        if s.putt_holes >= max(3, self.holes // 2):
            line = f"{who} took {s.putts} putts over {s.putt_holes} holes"
            extras = [f"{s.three_putts} three-putts" if s.three_putts > 1 else "one three-putt" if s.three_putts else "no three-putts"]
            if s.one_putts:
                extras.append(f"{s.one_putts} one-putts" if s.one_putts > 1 else "one one-putt")
            facts.append(line + ", with " + " and ".join(extras) + ".")
        if s.penalties:
            facts.append(f"{who} took {s.penalties} penalty stroke{'s' if s.penalties > 1 else ''}.")
        if s.water_holes:
            facts.append(f"{who} found the water on {self.holes_phrase(s.water_holes)}.")
        picked = sorted(seq for seq in s.scores if self.was_picked_up([*side.gspro, *side.players], seq))
        if picked:
            facts.append(f"{who} picked up on {self.holes_phrase(picked)}, scored at the maximum the game allows.")
        if s.longest_drive:
            facts.append(f"{possessive(who)} longest drive went {s.longest_drive:.0f} yards.")
        scale = self.holes / 9   # season numbers are per nine holes; put them on this round's length
        if self.holes < COUNTS_AS_ROUND_HOLES:
            return facts   # a short game (a one-hole 19th) isn't a round to measure against the season
        if season and season.get("net_rounds") and net is not None and self.is_league:
            avg, best = season.get("avg_net_to_par"), season.get("best_net_to_par")
            if best is not None and net < best * scale:
                facts.append(f"That's {possessive(who)} best net league round of the season so far.")
            elif avg is not None:
                facts.append(f"{possessive(who)} average in {season['net_rounds']} earlier league rounds"
                             f"{_scaled_note(self.holes)}: net {to_par(round(avg * scale))}.")
        elif (season and season.get("gross_rounds") and not self.is_league and s.par
              and s.holes_scored >= self.holes and all(seq in self.par for seq in s.scores)):
            gross, avg, best = s.gross - s.par, season.get("avg_gross_to_par"), season.get("best_gross_to_par")
            kind = "non-league" if self.is_tournament else "practice"
            if best is not None and gross < best * scale:
                facts.append(f"That's {possessive(who)} best {kind} round of the season so far, against par.")
            elif avg is not None:
                facts.append(f"{possessive(who)} average in {season['gross_rounds']} earlier {kind} rounds"
                             f"{_scaled_note(self.holes)}: {to_par(round(avg * scale))}.")
        return facts

    def _team_facts(self, all_stats: dict[str, SideStats]) -> list[str]:
        if self.format in TEAM_BALL or self.format is None:
            return []
        facts = []
        by_team: dict[str, list[Side]] = {}
        for side in self.sides:
            if side.team:
                by_team.setdefault(side.team, []).append(side)
        for team, sides in by_team.items():
            if len(sides) < 2 or any(s.strokes is None for s in sides):
                continue
            kind = "gross" if self.gross_side(sides[0]) else "net"
            stats = [all_stats[s.key] for s in sides]
            if any(st.holes_scored < self.holes for st in stats):
                continue
            par = stats[0].par
            # Squabbit's count (with any max hole score) when the scorecard has every hole.
            tn = self.team_net(team)
            official = tn[0] if tn and tn[1] == self.holes else None
            if self.format == "aggregate":
                net = 2 * par + official if official is not None else sum(st.gross - s.strokes for s, st in zip(sides, stats))
                facts.append(f"Team {team} (team sum): combined {kind} {net}, {kind} {to_par(net - 2 * par)} "
                             f"against a combined par of {2 * par}.")
            elif self.format == "best_ball":
                if official is not None:
                    net = par + official
                else:
                    net = 0
                    for seq in range(1, self.holes + 1):
                        net += min(st.scores[seq] - s.hole_strokes.get(seq, 0) for s, st in zip(sides, stats))
                facts.append(f"Team {team} (best ball): {kind} {net}, {kind} {to_par(net - par)}.")
        return facts


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def possessive(name: str) -> str:
    return name + ("'" if name.endswith("s") else "'s")


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _scaled_note(holes: int) -> str:
    return "" if holes == 9 else f" (scaled to {holes} holes)"


def _best_note(best: float, label: str = "") -> str:
    """A season best is one real round, not a rate: it is never scaled to this round's length, or a
    five-under nine gets announced as "ten under". Always stated on the per-nine basis it is stored on."""
    return f"best{label}: {to_par(round(best))} over nine holes"


def _season_facts(who: str, season: dict | None, holes: int = 9, league: bool = True,
                  tournament: bool = False, gross: bool = False) -> list[str]:
    """The opener's season line for a side, from season_rounds sliced to this round's kind: league
    rounds (judged net) for a league round, non-league rounds (judged gross) otherwise. `gross`: a
    league side scored gross, whose net average isn't its measure."""
    kind = "league" if league else "non-league" if tournament else "practice"
    if not season or not season.get("rounds"):
        return [f"{who} has no earlier {kind} rounds recorded this season."]
    facts = [f"{possessive(who)} earlier {kind} rounds this season: {season['rounds']}."]
    scale = holes / 9   # season numbers are per nine holes
    if league and not gross and season.get("avg_net_to_par") is not None:
        n = season.get("net_rounds") or season["rounds"]
        facts.append(f"{possessive(who)} average net score in {'them' if n == season['rounds'] else f'the {n} with a handicap'}"
                     f"{_scaled_note(holes)}: {to_par(round(season['avg_net_to_par'] * scale))}; "
                     f"{_best_note(season['best_net_to_par'], ' net')}.")
    elif not league and season.get("avg_gross_to_par") is not None:
        n = season.get("gross_rounds") or season["rounds"]
        facts.append(f"{possessive(who)} average gross score to par in {'them' if n == season['rounds'] else f'the {n} with every par known'}"
                     f"{_scaled_note(holes)}: "
                     f"{to_par(round(season['avg_gross_to_par'] * scale))}; "
                     f"{_best_note(season['best_gross_to_par'])}.")
    return facts


def _fairway_hit(recs: list, scramble: bool) -> bool | None:
    """Whether a side's tee shot found the fairway, None when no read says. In a scramble the team
    plays its second stroke from the ball it picked, so that stroke's lie is where the picked tee ball
    rested (even when the screen moved to the partner before reading it). That beats the tee reads: a
    partner's drive in the fairway doesn't count when the team played the other one from the rough.
    Without it, the picked drive's rest counts, else the tee reads only when they agree."""
    tee = [lie for r in recs if r.shot_number == 1 and (lie := _rest_lie(r))]
    if scramble:
        picked = [r.lie_before for r in recs if r.shot_number == 2 and r.lie_before not in (None, "tee")]
        if picked:
            return "fairway" in picked
        chosen = [lie for r in recs if r.shot_number == 1 and r.picked is True and (lie := _rest_lie(r))]
        if chosen:
            return "fairway" in chosen
        tee = [lie for r in recs if r.shot_number == 1 and r.picked is not False and (lie := _rest_lie(r))]
        if tee and len({lie == "fairway" for lie in tee}) > 1:
            return None
    if tee:
        return "fairway" in tee
    return _own_tee_ball_fairway(recs) if not scramble else None


def _own_tee_ball_fairway(recs: list) -> bool | None:
    """One player's tee shot when its resting lie went unread (the screen moved to the next player
    first, or the ball went out of bounds): the second stroke's lie is where it rested, and a penalty
    off the tee (the next stroke numbered 3 or more) is a missed fairway, as the PGA Tour counts it."""
    if len({r.player for r in recs}) != 1:
        return None   # partners' balls: which tee shot the next stroke follows isn't known
    later = sorted(r.shot_number for r in recs if r.shot_number and r.shot_number > 1)
    if not later or not any(r.shot_number == 1 for r in recs):
        return None
    if later[0] > 2:
        return False
    nxt = [r.lie_before for r in recs if r.shot_number == 2 and r.lie_before not in (None, "tee")]
    return "fairway" in nxt if nxt else None


def _drive_yards(rec) -> float | None:
    """How far a drive went: as the store has it (GSPro's round file over the tiles; its total, else
    carry), else, before that's synced, the total tile as read, else the carry."""
    if getattr(rec, "synced", False):
        return rec.drive_yards if rec.drive_yards is not None else _monitor_carry(rec)
    value = re.search(r"\d+(?:\.\d+)?", rec.hud.tiles.get("total length", "") if rec.hud else "")
    if value:
        metric = (rec.hud.to_pin or "").endswith("metres")
        return float(value.group(0)) * (1.0936 if metric else 1)
    return _carry_yards(rec)


def _score_from_shots(recs: list, numbers: list, green: list) -> int | None:
    """A hole's score with no card or log number for it, from the strokes seen. The last one's outcome
    (from GSPro's log) settles it: holed, or a conceded tap-in after it, which GSPro counts but nobody
    hits. Without one, the last putt seen is taken as holed."""
    if not numbers:
        return None
    last = max((r for r in recs if r.shot_number), key=lambda r: r.shot_number)
    outcome = getattr(last, "outcome", None)
    if outcome == "conceded":
        return numbers[-1] + 1
    if outcome == "holed" or green:
        return numbers[-1]
    return None


def _green_reached_at(recs: list) -> int | None:
    """The stroke first played from the green (a shot from off it that finished there, putter or not,
    makes the next one; in a scramble, only a ball the team played on), or None if the ball isn't known
    to have reached it."""
    on = [r.shot_number for r in recs if r.shot_number and r.lie_before == "green"]
    on += [r.shot_number + 1 for r in recs if r.shot_number and r.picked is not False
           and r.lie_before != "green" and _finished_on_green(r)]
    return min(on, default=None)


def _rest_lie(rec) -> str | None:
    """Where a shot came to rest for the round's stats: the store's lie (GSPro's round file corrects the
    screen's), else the HUD's read."""
    if getattr(rec, "synced", False):
        return rec.rest_lie
    return getattr(rec, "rest_lie", None) or (rec.hud.lie if rec.hud else None)


def _finished_on_green(rec) -> bool:
    """The shot stopped on the green: the HUD read it there, or GSPro conceded the next putt (the ball
    was inside the gimme circle), which the HUD can miss after a putter from the fringe."""
    return (_rest_lie(rec) or "").lower() == "green" or getattr(rec, "outcome", None) == "conceded"


def _sand_save(recs: list, score: int | None) -> bool | None:
    """A sand save as the PGA Tour counts it: once in a greenside bunker, up and down - holed in two
    strokes or fewer counting the bunker shot, whatever the score. Judged from the hole's first
    greenside bunker shot (one left in the bunker fails). None when there was no chance (or no score)."""
    if score is None:
        return None
    first = min((r.shot_number for r in recs if not r.shot.is_putt and r.shot_number
                 and _greenside_sand(r, recs)), default=None)
    return None if first is None else score <= first + 1


def _greenside_sand(rec, recs: list) -> bool:
    """A shot from a greenside bunker, not a fairway one: within about 40 yards of the pin (a 30-yard
    cut-off missed real greenside splashes), or, with the distance unread, the next shot on the hole
    was a putt (the ball got out onto the green)."""
    if rec.lie_before not in ("sand", "bunker"):
        return False
    if (tp := to_yards(rec.hud.to_pin)) is not None:
        return tp <= 40
    nxt = min((r for r in recs if r.shot_number and rec.shot_number and r.shot_number > rec.shot_number),
              key=lambda r: r.shot_number, default=None)
    return nxt is not None and (nxt.shot.is_putt or nxt.lie_before == "green")


def _carry_yards(rec) -> float | None:
    value = re.search(r"\d+(?:\.\d+)?", rec.hud.tiles.get("carry (game)", "") if rec.hud else "")
    metric = (rec.hud.to_pin or "").endswith("metres") if rec.hud else False
    if value:
        return float(value.group(0)) * (1.0936 if metric else 1)
    return _monitor_carry(rec)


def _monitor_carry(rec) -> float | None:
    """The launch monitor's carry, in yards."""
    if rec.shot.carry:
        return rec.shot.carry * (1 if (rec.shot.units or "yards").lower().startswith("y") else 1.0936)
    return None
