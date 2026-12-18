"""The canned-line matrix: every scenario a pack writes lines for, keyed on facts the booth knows when it
needs the line (shot type, outcome, putt length, what it's for, the hole, the round). One cell is one
scenario; each of its items is one line, or a short exchange, that fits it.

Plain data (no commentator imports), so the render step runs on a PC with only the TTS packages.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

PBP, COLOR = "pbp", "color"  # Nigel (play-by-play) and Duke (colour), the config's persona keys


@dataclass(frozen=True)
class Cell:
    id: str                    # "flight/tee/on_target"
    kind: str                  # the line type a user turns canned on or off
    brief: str                 # the scenario, as the writer is told it
    speakers: tuple[str, ...]  # who says line 1, 2, ...; an item may stop early, down to min_lines
    min_lines: int = 1
    max_words: int = 12
    slots: tuple[str, ...] = ("name",)  # placeholders the text form may use

    @property
    def file(self) -> str:
        return self.id.replace("/", "__")

    def digest(self) -> str:
        """Changes when what the cell asks for changes, so stale text is noticed."""
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:12]


# Render order: a stopped run has whole line types done, the plan lines (which air most) first.
KINDS = ("flight", "lie", "putt", "holed_reply", "preshot", "shot", "segment", "opener", "first_tee",
         "closer", "banter")

SHOT_TYPES = {
    "tee": "a tee shot on a par four or five; it wants the fairway",
    "approach": "an approach, or a par-three tee shot, from fifty yards or more; it wants the green",
    "short": "a chip or pitch from inside fifty yards, off the green; it wants to finish close to the hole",
}
FLIGHT = {
    "on_target": "dead straight at the target; never the words left or right",
    "short": "looking a touch short of the flag (usually still finding the green); never that it won't reach",
    "long": "looking a touch long, flying past the target",
    "left": "drifting left of the target",
    "right": "drifting right of the target",
    "left_trouble": "drifting left toward trouble; name the side and the danger generically, never a feature "
                    "(no water, trees, bunker)",
    "right_trouble": "drifting right toward trouble; name the side and the danger generically, never a feature "
                     "(no water, trees, bunker)",
    "water": "heading at the water; a hedged, dramatic tease (you may name the water)",
    "coming_back": "started off line, and the shape is bending it back toward the flag; no left or right, "
                   "nothing about length",
    "layup": "a lay-up heading for a safe spot short of the green; about the spot or the safe play, never "
             "the flag, pin or green",
}
SHORT_FLIGHTS = ("on_target", "short", "long", "left", "right", "left_trouble", "right_trouble")
# A par-four or five drive has no target length (flight_pick's lengthless plan), so it's never short, long or a
# layup, nor coming back (curving_back needs the pin as the target).
TEE_FLIGHTS = tuple(k for k in FLIGHT if k not in ("short", "long", "layup", "coming_back"))
LIES = {
    "green": "on the putting surface",
    "fairway": "on the short grass",
    "semi_rough": "just off the fairway, light and playable",
    "rough": "in the rough, playable but not ideal",
    "deep_rough": "buried in thick grass, real trouble",
    "pine_straw": "in the trees on pine straw, blocked or having to scramble",
    "leaves": "in a bed of fallen leaves, hard to find and hard to judge",
    # The booth's sand lie is a bunker, a waste area or desert alike, so the line can only know it's sand.
    "sand": "in the sand (a bunker, a waste area or desert, so say sand and never bunker, trap or rake)",
    "bare_ground": "on bare dirt, a tight lie with no grass under the ball",
    "rocks": "on stone or among rocks, an awkward lie that could damage the club",
    "cart_path": "on the cart path, relief or a flyer",
    "structure": "up against a man-made structure like wooden steps, a railing or a bridge",
    "water": "in the water, a penalty",
}
BANDS = {
    "tap": "a tap-in or very short putt, under four feet",
    "short": "a short putt, four to ten feet",
    "mid": "a mid-length putt, ten to twenty-five feet",
    "long": "a long putt, over twenty-five feet",
}
FOR = ("eagle", "birdie", "par", "bogey", "double_bogey", "blowup")
# A putt for triple bogey or worse: the hole's gone badly wrong, and the pack never names a score that high.
BLOWUP = "a hole gone badly wrong (triple bogey or worse; never name the score, of this putt or the next)"
PUTT_RESULTS = {
    "holed": "it drops",
    "short": "it stops short of the hole, a miss",
    "past": "it misses and runs past",
    "lip_out": "it catches the cup and spins out, a miss: react to how close it came, never how far it "
               "finished or what's left",
    "lip_in": "it catches the edge on the way and drops, only just",
    "gimme": "a long lag that stops inside the gimme circle, conceded as a tap-in: credit the lag, never "
             "claim it dropped",
}
PRESHOT_TEE = {"par3": "a par-three tee shot at the green", "par4": "a par-four tee shot",
               "par5": "a par-five tee shot"}
WHEN = {"opening": "the first hole of the round", "middle": "a hole in the middle of the round",
        "final": "the final hole of the round"}
PRESHOT_SPOTS = {
    "fairway": "an approach from the fairway",
    "rough": "an approach from the rough",
    "fairway_bunker": "an approach from a fairway bunker",
    "recovery": "a recovery from trouble (trees, deep rough, an awkward lie), just getting back in play",
    "layup": "a lay-up short of the green (a par-five second, or after trouble)",
    "chip": "a chip or pitch from just off the green",
    "greenside_bunker": "a splash from a greenside bunker",
}
STAKES = {"scoring": "a real birdie chance (or better) if it comes off",
          "regulation": "a routine one, playing for par",
          "save": "par needs this one close and the putt holed (the green in regulation is already gone): never "
                  "two putts, never a green in regulation, never that finding the green is enough",
          "scramble": "the hole has gone wrong, and this is about saving bogey or limiting the damage"}
# An approach one stroke short of par: a chip or greenside splash keeps "regulation" (a chip for par reads
# right), a recovery or lay-up can't save par, so only these spots have a "save".
SAVE_SPOTS = ("fairway", "rough", "fairway_bunker")
SHOT = {
    "tee/bomb": ("a huge drive finding the fairway (never claim it's their best, longest or a record)", (PBP, COLOR)),
    "tee/fairway": ("a solid drive into the fairway", (PBP, COLOR)),
    "tee/rough": ("a drive that misses the fairway into the rough", (PBP, COLOR)),
    "tee/bunker": ("a drive that finds a fairway bunker", (PBP, COLOR)),
    "tee/trees": ("a drive into the trees", (PBP, COLOR)),
    "tee/penalty": ("a drive into the water or out of bounds, a penalty", (PBP, COLOR)),
    "tee/mishit": ("a topped or thinned drive that goes nowhere", (PBP, COLOR)),
    "approach/stiff": ("an approach that finishes inside six feet", (PBP, COLOR)),
    "approach/green": ("an approach that finds the green, a putt to come", (PBP, COLOR)),
    "approach/just_off": ("an approach that just misses the green, on the fringe or in light rough", (PBP, COLOR)),
    "approach/bunker": ("an approach into a greenside bunker", (PBP, COLOR)),
    "approach/trouble": ("an approach well wide of the green, in real trouble", (PBP, COLOR)),
    "approach/water": ("an approach into the water", (PBP, COLOR)),
    "approach/mishit": ("a chunked or thinned approach that comes up well short", (PBP, COLOR)),
    "short/holed": ("a chip-in from off the green", (PBP, COLOR, PBP)),
    "short/stiff": ("a chip or pitch that finishes stone dead, a tap-in left", (PBP, COLOR)),
    "short/green": ("a chip or pitch that finds the green but leaves a real putt", (PBP, COLOR)),
    "short/poor": ("a duffed or bladed chip that misses the green or runs well past", (PBP, COLOR)),
    "putt/holed_long": ("a long putt that drops, a big moment", (PBP, COLOR, PBP)),
    "putt/holed_short": ("a short putt holed, job done", (PBP, COLOR)),
    "putt/lag_close": ("a long lag putt that finishes close, an easy one left", (PBP, COLOR)),
    "putt/missed_short": ("a short putt missed, one that should have gone in", (PBP, COLOR)),
    "putt/three_putt": ("a three-putt completed: the second putt missed too", (PBP, COLOR)),
    "putt/given_short": ("a short putt that slides by but stops inside the gimme circle, the tap-in conceded and "
                         "the hole over (never claim it dropped, never a putt still to come, never the score)",
                         (PBP, COLOR)),
    "putt/given_lag": ("a putt from distance that stops inside the gimme circle, conceded: a good lag or a near "
                       "miss, and the hole is over (never claim it dropped, never a putt still to come, never the "
                       "score)", (PBP, COLOR)),
    "big/ace": ("a hole-in-one", (PBP, COLOR, PBP, COLOR)),
    "big/holeout": ("a full shot holed from the fairway for eagle", (PBP, COLOR, PBP, COLOR)),
    # The live shot call's notable moments (the interest scorer's tags), so a fully canned booth has them too.
    "tee/curve_left": ("a drive that curves hard to the left in the air (never name the shape, hook or draw, or say where it finished)", (PBP, COLOR)),
    "tee/curve_right": ("a drive that curves hard to the right in the air (never name the shape, slice or fade, or say where it finished)", (PBP, COLOR)),
    "tee/longest_tonight": ("the player's longest carry with that club tonight (theirs, not the field's; never say where it finished)", (PBP, COLOR)),
    "tee/season_best": ("the player's longest drive of the season (never say where it finished)", (PBP, COLOR)),
    "tee/pure": ("a drive that sounds and feels like a clean, pure strike (never claim its line, curve or where it met the face)", (PBP, COLOR)),
    "tee/first_of_night": ("the player's first shot of the night (others may have hit already), nerves settled or not (never say where it finished)", (PBP, COLOR)),
    "approach/layup": ("a lay-up that finds a safe spot short of the green, the sensible play", (PBP, COLOR)),
    "approach/pure": ("an approach that sounds and feels like a clean, pure strike (never claim its line, curve, where it met the face or where it finished)", (PBP, COLOR)),
    "approach/big_miss_left": ("an approach that starts well left of its line (never say where it finished or name the shape)", (PBP, COLOR)),
    "approach/big_miss_right": ("an approach that starts well right of its line (never say where it finished or name the shape)", (PBP, COLOR)),
    "short/sand_out": ("a splash out of the sand that finds the green (a bunker, waste area or desert alike: say sand, never bunker, trap or rake)", (PBP, COLOR)),
    "short/sand_stuck": ("a shot from the sand that stays in the sand (a bunker, waste area or desert alike: say sand, never bunker, trap or rake)", (PBP, COLOR)),
    "short/given": ("a chip or pitch that finishes inside the gimme circle, conceded, so the hole is over (never "
                    "a putt to come, never claim it dropped, never the score)", (PBP, COLOR)),
    "approach/given": ("an approach that finishes inside the gimme circle, conceded, so the hole is over (never a "
                       "putt to come, never claim it dropped, never the score)", (PBP, COLOR)),
    "approach/holed": ("a full shot holed from distance (never name the score it makes)", (PBP, COLOR, PBP, COLOR)),
    "recovery/escape": ("a recovery from trouble that gets back into play, a good escape", (PBP, COLOR)),
    "recovery/failed": ("a recovery from trouble that stays in trouble", (PBP, COLOR)),
    "putt/lip_out": ("a putt that catches the cup and spins out, a miss", (PBP, COLOR)),
    "putt/charged_past": ("a putt hit far too hard that races well past the hole", (PBP, COLOR)),
    "putt/left_short": ("a putt left well short of the hole, never got there", (PBP, COLOR)),
    "putt/missed_mid": ("a makeable mid-length putt that slides by", (PBP, COLOR)),
    "event/mulligan": ("the player takes a mulligan and hits it again, nothing counted", (PBP, COLOR)),
    "event/penalty_drop": ("a penalty stroke and a drop after the last shot found trouble", (PBP, COLOR)),
    "event/club_throw": ("the player throws a club in frustration after a bad shot", (PBP, COLOR)),
}
RESULTS = {"eagle": "an eagle or better", "birdie": "a birdie", "par": "a par", "bogey": "a bogey",
           "double": "a double bogey or worse"}
NEXT = {"par3": "the next hole is a par three", "par4": "the next hole is a par four",
        "par5": "the next hole is a par five", "turn": "the next hole is the tenth, the turn to the back nine",
        "final": "the next hole is the last of the round"}
FORMATS = {"league": "a league match night with points on the line",
           "practice": "a practice round with nothing at stake",
           "casual": "a casual round among friends, not a league match"}
TIMES = {"morning": "the morning (any greeting is good morning)",
         "afternoon": "the afternoon (any greeting is good afternoon)",
         "evening": "the evening (any greeting is good evening)"}
ROUNDS = {"great": "a great round for the handicap", "good": "a good round, better than the handicap",
          "middling": "a middling round, about the handicap", "rough": "a rough round, well over the handicap",
          "disaster": "a disaster of a round"}
BANTER = {
    "waiting": "a lull while the group sets up or waits; no shot is being played",
    "simulator": "the simulator itself: indoor golf, the screen, the sim against the real thing",
    "golf_life": "golf in general: practice habits, the range, equipment, the nineteenth hole; no real pros",
    "ribbing": "the two commentators gently ribbing each other",
    "weather": "the weather is always perfect in the sim, unlike outside",
}
PARS = {"par3": "three", "par4": "four", "par5": "five"}


def _flight() -> list[Cell]:
    return [Cell(f"flight/{st}/{key}", "flight",
                 f"In the air: {shot}. The ball is {what}. Said while the ball is still in the air: present tense, "
                 "never where it lands, never the club.", (PBP,), max_words=10)
            for st, shot in SHOT_TYPES.items() for key, what in FLIGHT.items()
            if key in {"short": SHORT_FLIGHTS, "tee": TEE_FLIGHTS}.get(st, FLIGHT)]


def _lie() -> list[Cell]:
    return [Cell(f"lie/{st}/{key}", "lie",
                 f"The instant the ball stops after {shot}. It finished {what}: judge that against what the shot "
                 "wanted.", (PBP,)) for st, shot in SHOT_TYPES.items() for key, what in LIES.items()]


def _putts() -> list[Cell]:
    out = []
    for band, length in BANDS.items():
        for fr in FOR:
            score = fr.replace("_", " ")
            told = (f"It's {length}, on {BLOWUP}, and {{what}}." if fr == "blowup" else
                    f"It's {length}, for {score}, and {{what}}. A make may name the {score}; a miss may say what it "
                    "was for but never the score of the next putt.")
            out += [Cell(f"putt/{band}/{fr}/{key}", "putt",
                         "The instant a putt finishes. " + told.format(what=what), (PBP,), slots=("name", "feet"))
                    for key, what in PUTT_RESULTS.items() if key != "gimme" or band in ("mid", "long")]
            if fr == "blowup" and band in ("tap", "short"):
                continue   # (the analyst's reply is for a big make: a short one on a blow-up hole never is)
            out.append(Cell(f"holed_reply/{band}/{fr}", "holed_reply",
                            f"Right after the play-by-play calls {length} holed "
                            f"{f'on {BLOWUP}' if fr == 'blowup' else f'for {score}'}, the analyst jumps in "
                            "with his own reaction, never a repeat of the call.", (COLOR,), slots=("name", "feet")))
    return out


def _preshot() -> list[Cell]:
    lead = "Before the swing, a short scene-setting line: the moment and what's at stake, never the result."
    out = [Cell(f"preshot/tee/{par}/{when}", "preshot", f"{lead} It's {shot} on {hole}.", (PBP, COLOR),
                max_words=15) for par, shot in PRESHOT_TEE.items() for when, hole in WHEN.items()]
    out += [Cell(f"preshot/{spot}/{stake}", "preshot", f"{lead} It's {shot}: {what}.", (PBP, COLOR),
                 max_words=15) for spot, shot in PRESHOT_SPOTS.items() for stake, what in STAKES.items()
            if stake != "save" or spot in SAVE_SPOTS]
    out += [Cell(f"preshot/putt/{band}/{fr}", "preshot",
                 f"The player is over {length} on {BLOWUP}: the moment, never whether it drops." if fr == "blowup" else
                 f"The player is over {length} for {fr.replace('_', ' ')}: what it's for and the moment, never "
                 "whether it drops.", (PBP, COLOR), max_words=15, slots=("name", "feet"))
            for band, length in BANDS.items() for fr in FOR]
    out.append(Cell("preshot/tee/retee", "preshot",
                    f"{lead} It's a tee shot played again after a penalty: the first one found trouble (never say "
                    "what trouble, nor the stroke count or the score).", (PBP, COLOR), max_words=15))
    return out


def _shots() -> list[Cell]:
    return [Cell(f"shot/{key}", "shot",
                 f"Reacting once the result is known: {what}. The play-by-play calls it, and the analyst adds a "
                 "real take (an opinion, a needle, a read of the swing).", who, min_lines=3 if len(who) == 4 else 2,
                 max_words=20) for key, (what, who) in SHOT.items()]


def _segments() -> list[Cell]:
    return [Cell(f"segment/{res}/{nxt}", "segment",
                 f"Between holes. The hole just finished with {what} for the player or team, and {where}. Sum up "
                 "the hole, then bring in the next one.", (PBP, COLOR, PBP), min_lines=2, max_words=20)
            for res, what in RESULTS.items() for nxt, where in NEXT.items()]


def _openers() -> list[Cell]:
    return [Cell(f"opener/{fmt}/{t}", "opener",
                 f"The top of the broadcast, in {when}: {what}. Welcome everyone and set up the round with "
                 "personality, no predictions. Don't send us to the first tee (another line does that).",
                 (PBP, COLOR, PBP), min_lines=2, max_words=25, slots=("name", "course"))
            for fmt, what in FORMATS.items() for t, when in TIMES.items()]


def _first_tee() -> list[Cell]:
    return [Cell(f"first_tee/{par}", "first_tee",
                 f"Sending us to the opening hole, a par {word}, and the first player on the tee.", (PBP,),
                 max_words=18) for par, word in PARS.items()]


def _closers() -> list[Cell]:
    return [Cell(f"closer/{fmt}/{res}", "closer",
                 f"The round is over: {what}, in {FORMATS[fmt]}. Tell the story of the round in broad golf terms "
                 "(the driving, the iron play, the short game, the putting, the nerves; never a specific hole, "
                 "shot or number), each commentator commits to an opinion, and the last line signs off "
                 "memorably. No greeting.", (PBP, COLOR, PBP, COLOR), min_lines=3,
                 max_words=25, slots=("name", "course"))
            for fmt in ("league", "practice") for res, what in ROUNDS.items()]


def _banter() -> list[Cell]:
    return [Cell(f"banter/{key}", "banter", f"Filler talk between the two commentators: {what}.",
                 (PBP, COLOR, PBP), min_lines=2, max_words=22, slots=()) for key, what in BANTER.items()]


PER_CELL = 50
# Items for the cells a fully canned booth airs most: about four weeks of airs on the sim PC (Nov 16 - Dec 13
# season.db, mapped to cells and scaled by each kind's air rate), so a line doesn't come back within a month.
# Lay-ups were counted as approach trouble and short flights, so the new lay-up cell takes half of trouble's.
TARGETS = {
    "flight/approach/short": 1020, "flight/tee/on_target": 800, "shot/short/green": 550, "shot/tee/rough": 500,
    "shot/approach/green": 450, "shot/approach/trouble": 440, "shot/approach/layup": 440,
    "flight/approach/on_target": 430, "shot/tee/fairway": 360, "shot/approach/just_off": 310,
    "flight/short/on_target": 280, "shot/putt/holed_short": 250, "flight/short/short": 240, "shot/short/poor": 220,
    "flight/short/long": 190, "preshot/fairway/regulation": 150, "preshot/tee/par4/middle": 150,
    "segment/par/par4": 140, "shot/putt/lag_close": 140, "shot/approach/bunker": 130, "flight/approach/long": 120,
    "segment/bogey/par4": 110, "preshot/chip/scoring": 100, "shot/approach/mishit": 100, "lie/short/green": 90,
    "preshot/rough/regulation": 90, "shot/short/stiff": 90, "preshot/tee/par3/middle": 80,
    "segment/double/par4": 80, "preshot/chip/scramble": 80, "lie/approach/fairway": 70,
    "preshot/recovery/regulation": 70, "lie/approach/green": 70, "lie/tee/fairway": 60, "lie/approach/rough": 60,
    "preshot/putt/short/par": 60, "preshot/putt/mid/par": 60, "segment/par/par3": 60, "preshot/tee/par5/middle": 60,
    "segment/birdie/par4": 60, "segment/par/par5": 60, "shot/tee/bomb": 60, "preshot/putt/long/birdie": 60,
    # Added after the first render, from the same four weeks: conceded putts (246 under ten feet, 484 from ten
    # to thirty) at holed_short's air rate, and approaches one short of par split off the regulation cells.
    "shot/putt/given_short": 200, "shot/putt/given_lag": 250, "preshot/fairway/save": 60, "preshot/rough/save": 60,
    # Added after replaying more rounds (Nov 16 - Dec 17): 94 chips and 9 approaches finished in the gimme circle.
    "shot/short/given": 120,
}


def target(cell_id: str) -> int:
    """How many items the cell is written to."""
    return TARGETS.get(cell_id, PER_CELL)


def cells() -> list[Cell]:
    return (_flight() + _lie() + _putts() + _preshot() + _shots() + _segments() + _openers() + _first_tee()
            + _closers() + _banter())
