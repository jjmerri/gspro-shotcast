"""The pre-shot: the setup line, the plan for the shot's flight, and the reactions prepared for it.

Part of Engine (commentator/engine/core.py), which is these parts together."""
import asyncio
import json
import re
import sqlite3
import time
from typing import Any

from .common import PRESHOT_IDLE_WAIT_SECONDS, _names_other_scenery, _setup_key, log
from ..facts import (
    CHIP_YARDS, PUTT_COUNT_FACT, PUTT_FOR_FACT, _PUTT_WORDS, gimme_edge, history_facts, moment_facts, names_club,
    preshot_facts, putt_elevation_inches, to_yards, wrong_conceded_score, wrong_green_yards, wrong_holed_putt,
    wrong_putt_score,
)
from .. import canned
from ..flight_pick import FlightPlan, Hazard
from ..grounding import repeats, wrong_round_score
from ..hud import Hud
from ..interest import REPLY_PUTT_LEVEL, holed_putt_level, putt_to_par
from ..minimap import MinimapRead
from ..models import Line, PreShotEvent, if_dropped, when_aired
from ..prompts import (
    FLIGHT_OUTCOMES, RESULT_OUTCOMES, parse_lines, preshot_branch_prompt, preshot_branch_schema, preshot_hazard_prompt,
    preshot_hazard_schema, preshot_line_prompt, preshot_line_schema, reaction_outcomes,
)
from ..putt_read import PuttRead


# A putt's outcome asserted outright ("I say it slides by", "this one drops"): makes_call misses some
# calls and can't tell a make from a miss. Not "needs this to drop" or "slides left to right".
_SAYS_MAKE = re.compile(r"\b(?:it|this|that)(?: one)?(?: drops| goes in| is going in| will drop|[\u2019']ll drop"
                        r"| finds the (?:cup|hole))\b|\b(?:makes|holes|sinks) (?:it|this|that)\b"
                        r"|\bcalling (?:it|this|that)(?: one)? in\b|\bin the (?:hole|cup)\b", re.I)
_SAYS_MISS = re.compile(r"\b(?:slides?|sliding|slips?|slipping|stays?|staying|goes|going|runs?|running|burns?|"
                        r"burning|lips?|lipping) (?:by|past|out)\b|\bmiss(?:es|ing)?\b|\b(?:comes?|coming) up "
                        r"short\b|\bleaves? it short\b", re.I)
# Negated, or the stakes rather than a call ("if he makes this", "he can't afford to miss").
_NOT_A_CALL = re.compile(r"n[\u2019']t\b|\b(?:not|cannot|never|no way|if|unless|whether|needs?|has to|have to|"
                         r"must|afford)\b", re.I)
_CALL_WORDS = re.compile(r"\b(?:call(?:ed|s|ing)?|predict\w*|pick(?:ed)?|fancied|backed|(?:you|I|he|she) said|"
                         r"said (?:it|so)|told (?:you|us)|knew it)\b", re.I)


def _said_call(lines: list[Line], speaker: str, make: bool, english: bool = True) -> Line | None:
    """The line in which `speaker` made the planned putt call (a make, or a miss): one asserting that
    outcome and not the other, nor negated or conditional ("I think it won't drop", "if he makes
    this"). None if he never said it. Another language can't be read for it: his last line is taken
    as the call."""
    if not english:
        return next((l for l in reversed(lines) if l.speaker == speaker), None)
    said, opposite = (_SAYS_MAKE, _SAYS_MISS) if make else (_SAYS_MISS, _SAYS_MAKE)
    return next((l for l in lines if l.speaker == speaker and said.search(l.text) and not opposite.search(l.text)
                 and not _NOT_A_CALL.search(l.text)), None)


_LIVE = object()   # (_canned_hole_par: the banner up now)

class PreshotMixin:
    """The pre-shot: the setup line, the plan for the shot's flight, and the reactions prepared for it."""

    async def _preshot_model(self, hud: Hud, player: str | None, images: list[bytes],
                             minimap_task: "asyncio.Task[MinimapRead] | None" = None,
                             putt_task: "asyncio.Task[PuttRead] | None" = None) -> tuple[dict[str, str], str]:
        """Build the pre-shot facts and make the model calls, returning ({call: raw_json}, facts_text).
        Three concurrent calls, each playing to a model's strength so no one call is slow or truncates:
        the spoken setup line (fast text model, swing-critical), the hazard read (vision model, its own
        minimal prompt so it stays fast - Luna hallucinates hazards, so this stays on the vision model),
        and the 11 flight/result branches (fast text model). Kept separate so the watcher can start it at
        setup, before the full HUD read finishes."""
        g = self.gspro
        idx = self._gspro_idx(player)   # this player's GSPro index, or None when the log isn't attributable
        self._fix_stale_pick_hud(hud, idx)
        # The log's material is where the ball first LANDED, not where it came to rest (a drive that
        # kicked off the cart path into the rough logs "concrete"; across a season's log, a fairway
        # landing was played from the rough about 1 time in 12), so the HUD's resting lie wins and the
        # log only fills in a lie OCR missed. Never on the tee (the HUD's shot 1, or a tee lie), where
        # the log can still hold the previous hole's ball: its "green" made a par-3 tee shot a putt.
        on_tee = hud.shot_number == 1 or (hud.lie or "").lower() == "tee"
        if idx is not None and not on_tee and not hud.lie and g.shot_number(idx) > 1 and (lie := g.lie_of(idx)):
            hud.lie = lie
            if (src := getattr(hud, "_lie_source", None)) and src[0] == "none":
                log.info("Setup lie %s from GSPro's log (its landing material; the round file: %s)", lie, src[1])
                hud._lie_source = ("GSPro's log", src[1])
            if key := _setup_key(hud):   # for the impact too, whose own read may miss it again
                self._setup_log_lies[key] = lie
                while len(self._setup_log_lies) > 8:
                    del self._setup_log_lies[next(iter(self._setup_log_lies))]
        on_green = (hud.lie or "").lower() == "green"
        # A ball on another hole's green is no putt: it'll be chipped or hit back toward this hole.
        is_putt = on_green and not wrong_green_yards(hud.lie, hud.to_pin)
        if on_green and not is_putt:
            hud._wrong_green = True
            log.info("Wrong green: %r is on a green %s from this hole's pin", self._display(player), hud.to_pin)
        if self.round and not self.round.ended:
            hc = self._hc
            hc.setups += 1
            hc.hud_shot_missing += hud.shot_number is None
            hc.hud_to_pin_missing += not hud.to_pin
            hc.hud_lie_missing += not hud.lie
        if self._log_truth:
            log.info("GSPro-log truth: idx %s (%r) hole %s stroke %s pen %s lie %s to_pin %s | HUD shot %s lie %s to_pin %s",
                     idx, self._display(player), g.current_hole,
                     g.shot_number(idx) if idx is not None else None,
                     g.penalties(idx) if idx is not None else None, g.lie_of(idx),
                     f"{tp:.1f}" if (tp := g.to_pin_of(idx)) is not None else None,
                     hud.shot_number, hud.lie, hud.to_pin)
            # GSPro's measured distance to the pin, in place of the OCR read, for full shots (the HUD's
            # feet/inches reading stays for putts, where it's finer). Logged at ball-settle, so already
            # current for the shot being set up.
            if idx is not None and not on_green and (tp := g.to_pin_of(idx)) is not None:
                # Trust the log's measured distance, but if it disagrees wildly with what's on screen
                # for the player at address, keep the OCR reading: a big gap means the per-player slot
                # was mis-attributed (grabbing the partner's distance in a multiplayer round).
                ocr_pin = to_yards(hud.to_pin)
                if ocr_pin is None or abs(tp - ocr_pin) <= 20:
                    hud.to_pin = f"{tp:.1f} yards"
                else:
                    # On a tee the log can still hold the last hole's ball, and mid-hole the last spot
                    # (Evan's 302.1 yards after his 3-wood from there): expected, not a warning.
                    prev = self.state.player_shots(player or "unknown")
                    stale = on_tee or bool(prev) and (was := to_yards(prev[-1].to_pin_before)) is not None \
                        and abs(was - tp) <= 0.5
                    (log.debug if on_tee else log.info if stale else log.warning)(
                        "Log to_pin %.1f yd diverges from HUD %.1f yd for idx %s (%r); keeping HUD (%s)", tp,
                        ocr_pin, idx, self._display(player),
                        "the log still has the last spot" if stale else "likely a mis-attributed slot")
        minimap = await self._await_minimap(minimap_task, is_putt)
        if minimap and (entry := getattr(hud, "_chat_setup", None)) and (trouble := [
                f.removeprefix("Hole layout: ").rstrip(".") for f in minimap.facts(to_yards(hud.to_pin), hud.lie)
                if f.startswith("Hole layout: ")][:4]):
            entry[1] += "; trouble: " + "; ".join(trouble)   # what a viewer's warning may be about
        if minimap and minimap.stymied(to_yards(hud.to_pin)):
            hud._stymie = True   # a tree on the line always gets its setup line
            self._stymie_seq = self._shot_seq   # (and the live flight call, at impact, still knows it)
        if is_putt and putt_task is None and self.putt_reader:
            putt_task = self._start_putt_read()   # a putt the distance didn't give away (metres)
        putt = await self._await_putt(putt_task, is_putt)
        self._use_own_scores(hud, player)
        facts = (preshot_facts(hud, self.current_par, self.handed.get(player or ""))
                 + self._mulligan_facts(player, hud) + self._putt_count_facts(player, is_putt, hud)
                 + self._penalty_facts(player, hud.shot_number, hud) + self._truth_context_facts(is_putt, idx)
                 + history_facts(self._display(player), self.state.player_shots(player or "unknown"),
                                 chip=not is_putt and (to_yards(hud.to_pin) or 99) <= CHIP_YARDS)
                 + moment_facts(self._display(player), self._round_shots(player), putt=is_putt,
                                at_edge=idx is not None and gimme_edge(self.gspro.to_pin_of(idx), self.gspro.gimme_of(idx)))
                 + self._format_facts(hud.shot_number, setup=True, player=player) + self._ctp_facts(hud.shot_number, hud, player)
                 + self._profile_facts(player, is_putt, hud) + self._prediction_facts(player, is_putt, hud)
                 + self._stakes_facts(hud, player) + self._team_score_facts(player)
                 + self._finish_correction_facts(hud, player)
                 + self._round_form_facts(player, is_putt, hud) + self._recall_moment_facts(player, is_putt, hud)
                 + ([] if is_putt else self._length_norm_facts(player, hud.club, self._is_drive(hud),
                                                                       to_yards(hud.to_pin), lie=hud.lie))
                 + (self._bunker_facts(player) if (hud.lie or "").lower() in ("sand", "bunker")
                    and self.rng.random() < 0.5 else [])
                 + (self._hole_field_facts(player) + self._streak_facts(player) + self._signature_facts(player)
                    + self._hole_recall_facts(player)
                    if hud.shot_number == 1 else [])
                 + (minimap.facts(to_yards(hud.to_pin), hud.lie) if minimap else [])
                 + (["The tree on the line to the pin is the story of this shot: say how it blocks the way."]
                    if getattr(hud, "_stymie", False) else [])
                 + self._strategy_facts(minimap, hud)
                 + (putt.facts(self.cfg.putt_read, slope=putt_elevation_inches(hud) is None) if putt else []))
        who, team = self._who(player)
        second = self.speakers[1] if len(self.speakers) > 1 else None
        lag_feet = self.cfg.commentary.gimme_lag_feet
        lag = is_putt and lag_feet > 0 and (to_yards(hud.to_pin) or 0) * 3 >= lag_feet
        putt_feet = (to_yards(hud.to_pin) or 0) * 3 if is_putt else None
        to_par = putt_to_par(hud.shot_number, self.current_par) if is_putt else None
        # A big putt that drops (a long one, or any for eagle) gets the colour voice's reply too, so
        # the booth reacts together.
        reply = bool(is_putt and second and (holed_putt_level(putt_feet, to_par) or 0) >= REPLY_PUTT_LEVEL)
        line_user, facts_text = preshot_line_prompt(
            player=who, team=team, hole=self.state.current_hole, facts=facts,
            recent_lines=self.state.recent_lines, speaker=self.speakers[0], second=second, is_putt=is_putt,
        )
        # Names, not keys: the branch values are bare strings, and a quoted key ("pbp") gets echoed as the line.
        name = lambda key: self.cfg.personas[key].name if key in self.cfg.personas else key  # noqa: E731
        branch_user, _ = preshot_branch_prompt(
            player=who, team=team, hole=self.state.current_hole, facts=facts,
            recent_lines=self.state.recent_lines, speaker=name(self.speakers[0]),
            second=name(second) if second else None, is_putt=is_putt,
            named=minimap.named(to_yards(hud.to_pin)) if minimap else None, lag=lag,
            putt_feet=putt_feet, reply=reply, putt_to_par=to_par, off_flag=self._off_flag(player, hud.lie, hud.to_pin, hud.elevation_yards, self.gspro.pending_aim,
                                   getattr(hud, "_stymie", False)),
        )
        # Three concurrent calls: the spoken line (live_llm, text) and the branches (flight_llm, text)
        # always run; the hazard read (preshot_llm, vision) runs only for a full shot with an image to
        # read. A lean fact set (lie + pin) keeps the vision call fast. Order the dict so the swing-
        # critical line is first in the gather for the clearest failure logging.
        # Roll for the setup line before writing it: a line that won't air is a wasted call. The
        # branches are always written (impact needs them whether or not a setup line is spoken).
        hud._line_turn = self.rng.random() <= self._setup_line_rate(hud, is_putt)
        calls: dict[str, Any] = {}
        if hud._line_turn and self.cfg.commentary.preshot and not self.packs.on("preshot"):
            calls["line"] = self._complete("preshot-line", self.live_llm, line_user, [],
                                           preshot_line_schema(self.speakers))
        # A set the pack supplies (_canned_plan) isn't asked for; with neither left, no call at all.
        flights, reacts = not self.packs.on("flight"), not self.packs.on("reactions")
        if reacts and self.cfg.commentary.pre_reactions or (flights and not is_putt):   # (none to air: no call)
            calls["branches"] = self._complete("preshot-branches", self.flight_llm, branch_user, [],
                                               preshot_branch_schema(self.speakers, is_putt, lag, reply,
                                                                     flights=flights, reacts=reacts))
        else:
            calls["branches"] = self._done(json.dumps({"flight_lines": {}, "reaction_lines": {}}))
        if minimap is not None:
            calls["hazards"] = self._done(json.dumps({"hazards": [
                {"kind": h.kind, "side": h.side, "from_yards": h.from_yards, "to_yards": h.to_yards,
                 "edge": [list(e) for e in h.edge], "off_yards": h.off_yards,
                 "wide_yards": h.wide_yards}
                for h in minimap.hazards(to_yards(hud.to_pin))], "named": minimap.named(to_yards(hud.to_pin))}))
        elif images and not is_putt and not self.cfg.canned.model_free:
            haz_facts = [f for f in (f"Lie: {hud.lie}." if hud.lie else None,
                                     f"To the pin: {hud.to_pin}." if hud.to_pin else None) if f]
            haz_user, _ = preshot_hazard_prompt(player=who, hole=self.state.current_hole,
                                                facts=haz_facts, speaker=self.speakers[0])
            calls["hazards"] = self._complete("preshot-hazards", self.preshot_llm, haz_user, images,
                                              preshot_hazard_schema())
        # return_exceptions so one call's transport failure (a 500/timeout on the vision call, say)
        # can't abort the others - the merge below keeps whatever succeeded. The split has three
        # failure points; none may take the swing-critical line down with it.
        results = await asyncio.gather(*calls.values(), return_exceptions=True)
        return dict(zip(calls.keys(), results)), facts_text

    def _partner_to_play(self, player: str | None, stroke: int | None) -> str | None:
        """In a scramble, a partner who hasn't yet hit the stroke before `stroke` on this hole, when
        `player` has: the team's stroke `stroke` can't be set up before everyone's played the last."""
        r = self.round
        if not r or r.ended or r.format != "scramble" or not player or not stroke or stroke < 2:
            return None
        side = r.side_for(player)
        if side is None or len(side.players) < 2 or len(set(side.gspro)) < 2:
            return None   # (partners sharing one GSPro profile: their turns can't be told apart)
        played = {x.player for x in self.state.shots if x.round_id == r.id and x.hole_seq == r.seq
                  and not x.mulligan and x.shot_number == stroke - 1}
        if player not in played:
            return None   # this player's own count is off: no grounds to say anyone's still to play
        return next((p for p in side.players if p != player and p not in played), None)

    def _setup_line_rate(self, hud: Hud, is_putt: bool) -> float:
        """The chance this setup gets a spoken line. Weighted toward the moments worth setting up:
        every putt (a long lag and a close scoring look both deserve a word) and a short scoring
        approach; routine full shots keep the baseline rate."""
        rate = self.cfg.commentary.preshot_rate
        pin_yd = to_yards(hud.to_pin)
        if is_putt or (pin_yd is not None and pin_yd <= 40):
            rate = max(rate, 0.9)
        if self.packs.on("preshot"):
            # (a pack's setups say none of the moments below, but a mulligan, which it has a call for)
            return 1.0 if getattr(hud, "_mulligan", False) and not getattr(hud, "_misread", False) \
                and self.packs.on("shot") and self.packs.has("shot/event/mulligan") else rate
        if any(getattr(hud, flag, False) for flag in ("_mulligan", "_lie_correction", "_stymie", "_wrong_green")) \
                or (getattr(hud, "_penalty", None) or (0, 0, False))[2]:
            # A mulligan, a wrong call to set straight, a tree in the way, the wrong green or a penalty
            # not yet called (no splash) always gets its word.
            rate = 1.0
        return rate

    @staticmethod
    async def _done(value: str) -> str:
        return value

    async def _await_minimap(self, task: "asyncio.Task[MinimapRead] | None", is_putt: bool) -> MinimapRead | None:
        """The Jev minimap read, or None (a putt, a failure, or late: the caller falls back to the vision
        model's hazard read). Bounded by minimap.timeout_seconds so it can't hold up the setup line."""
        if task is None:
            return None
        if is_putt:
            task.cancel()
            return None
        try:
            read = await asyncio.wait_for(task, self.cfg.minimap.timeout_seconds)
        except asyncio.CancelledError:
            if task.cancelled() and not asyncio.current_task().cancelling():
                return None   # the read was stopped (off air), not this setup
            raise
        except asyncio.TimeoutError:
            log.warning("Minimap read timed out after %.1fs", self.cfg.minimap.timeout_seconds)
            return None
        except Exception as e:
            log.warning("Minimap read failed: %r", e)
            return None
        log.info("Minimap read in %.2fs: %s", read.seconds,
                 "; ".join(read.facts()) or "nothing confident")
        return read

    async def _await_putt(self, task: "asyncio.Task[PuttRead] | None", is_putt: bool) -> PuttRead | None:
        """The green-grid break read, or None (not a putt, a failure, or late). Bounded by
        putt_read.timeout_seconds so it can't hold up the setup line."""
        if task is None:
            return None
        if not is_putt:
            task.cancel()
            return None
        try:
            read = await asyncio.wait_for(task, self.cfg.putt_read.timeout_seconds)
        except asyncio.TimeoutError:
            log.warning("Putt read timed out after %.1fs", self.cfg.putt_read.timeout_seconds)
            return None
        except Exception as e:
            log.warning("Putt read failed: %r", e)
            return None
        log.info("Putt read (%d frames, %.2fs): %s; sideways %s, up %d down %d (%.2f)", read.frames, read.seconds,
                 "; ".join(read.facts(self.cfg.putt_read)) or "nothing confident",
                 [(d.right, d.left, round(d.dx, 1)) for d in read.sections], read.uphill, read.downhill, read.dy)
        return read

    async def handle_preshot(self, event: PreShotEvent) -> None:
        """Looks at the hole while the player sets up: maybe a setup line, always a flight plan.

        The plan (hazards plus one mid-flight line per outcome) is what lets impact pick a
        line with no model call, so it's built for every full shot even when nothing is said.
        """
        c = self.cfg.commentary
        player = self._player(event.hud.player_text, event.player_hint)
        call_at = (len(self.state.shots), self._shot_seq)   # a setup line's call: this player's next stroke
        images = [event.image] if event.image else []
        # The call was usually started at setup (overlapping the HUD read); await that. Replay and
        # tests post no task, so fall back to making it here.
        if event.model_task is not None:
            raws, facts_text = await event.model_task   # (its setup's lie source counted at dispatch)
        else:
            raws, facts_text = await self._preshot_model(event.hud, player, images)
            self._count_lie_source(event.hud)
        # Merge the calls' JSON. Each is independent: if one isn't valid JSON (a truncation or a refusal),
        # keep whatever the others returned - a missing line, hazards or branches degrades to silence /
        # no hazards / a live reaction for this shot, never a lost plan across the board.
        data: dict = {}
        for label, raw in raws.items():
            if not isinstance(raw, str):  # the call raised (gathered as an exception); keep the others
                log.warning("Pre-shot %s call failed: %r", label, raw)
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                log.warning("Pre-shot %s reply wasn't JSON: %r", label, raw[:200])
                continue
            if isinstance(obj, dict):  # a bare null/list/string parses fine but would blow up .update
                data.update(obj)
            else:
                log.warning("Pre-shot %s reply wasn't a JSON object: %r", label, raw[:120])
        if not data and not any(self.packs.on(k) for k in ("flight", "reactions", "preshot")):
            self.plan = None  # every call failed; don't let the previous shot's plan air for this one
            return
        is_putt = (event.hud.lie or "").lower() == "green" and not getattr(event.hud, "_wrong_green", False)
        # The flight branches come from the text-only branch call, which never saw the hole, so ground
        # them as unseen: a flight line may only name scenery/hazards present in the facts, not invent
        # them. Only the separate hazard call sees the image, and its output isn't line-grounded.
        plan = self._build_plan(data, player, event.hud.to_pin, facts_text, seen_image=False, is_putt=is_putt)
        if self.packs.on("flight") or self.packs.on("reactions"):
            await self._canned_plan(plan, event.hud, is_putt, player)
        plan.elevation_yards, plan.lie = event.hud.elevation_yards, event.hud.lie
        plan.predicted = getattr(event.hud, "_prediction", None) is not None   # (the branches were told of it)
        # A tee shot on a par 4 or 5 is rarely played at the pin: a 3-wood laid back on a 273-yard
        # par 4 got "needs a little more carry". Off the tee only the line is called.
        plan.lengthless = event.hud.shot_number == 1 and (self.current_par or 3) >= 4
        if self.packs.on("flight"):   # (a pack's re-tee is a drive too: its tee lines have no length call)
            plan.lengthless = canned.shot_type(event.hud.shot_number, self._canned_hole_par(), None,
                                               event.hud.lie) == "tee"
        self.plan, self._plan_made_at = plan, time.monotonic()

        # Solo fallback: branches are normally built when the ball first reaches the green. On a putt
        # with none built yet (e.g. a chip-in that skipped the green-reach, or a missed read), build
        # them now for holing this putt or a two-putt.
        r = self.round
        if is_putt and event.hud.shot_number and r and not r.ended and len(r.sides) == 1 and not (
            self._wrap_branches and self._wrap_branches.get("hole") == self.state.current_hole
        ):
            self._kick_wrap_branches(r.sides[0].key, [event.hud.shot_number, event.hud.shot_number + 1], [])

        # A busy booth defers a putt or short setup line until idle; it never talks over a live call.
        rate = self._setup_line_rate(event.hud, is_putt)
        pin_yd = to_yards(event.hud.to_pin)
        correction = getattr(event.hud, "_lie_correction", False)
        stymie = getattr(event.hud, "_stymie", False)
        # The opening tee shot skips the spoken setup line (the opener just set the round up, and a
        # line here would land late), but still pre-voices the flight and result branches below so the
        # first shot's calls are ready at impact like every other shot's.
        skip_setup_line = self._skip_opening_preshot
        self._skip_opening_preshot = False
        canned_setup: list | None = None

        def setup_lines() -> list:
            nonlocal canned_setup
            if self.packs.on("preshot"):
                got = self._canned_setup(event.hud, player, is_putt) or []
                canned_setup = got if got and all(clip is not None for _, clip in got) else None
                return [line for line, _ in got]
            lines = parse_lines(json.dumps({"lines": data.get("lines") or []}), self.speakers, c.max_words_per_line, self._persona_names)
            # No retry: a setup line that needs a second attempt has usually missed its moment.
            good, problems = self._grounded(lines, facts_text, mode="preshot", seen_image=False)  # the line call is text-only
            if not good:
                log.info("Setup line dropped: %s", "; ".join(problems) or "the model wrote none")
            elif (pen := getattr(event.hud, "_penalty", None)) is not None:
                # Told once the line saying it is actually on air (hooked before any voicing can drop
                # lines): one queued and then dropped, or never voiced, leaves it for the next setup.
                def told(key=pen[0], n=pen[1]) -> None:
                    self._narrated_pen[key] = max(self._narrated_pen.get(key, 0), n)
                said = next((l for l in good if re.search(r"penalt|out of bounds|\bOB\b|lost ball|\bdrop", l.text, re.I)),
                            good[-1])
                when_aired(said, told, unqueued_now=False)
            return good

        def aired(good: list) -> None:
            # The pre-shot's commentator call is graded only if the predicting commentator said it: a line
            # of theirs naming the planned make or miss has to go out. Graded once that line is heard,
            # withdrawn if it's dropped (a quick stroke cut it). Keyed by player and stamped with the hole
            # so a stale call (its putt produced no shot event) is discarded at grading rather than graded
            # against a later hole's putt.
            pred = getattr(event.hud, "_prediction", None)
            call = _said_call(good, *pred[:2], english=self.cfg.commentary.language == "en") if pred else None
            plan.call_line = call
            self.state.record_lines(good)
            self._write_transcript(good, "preshot", about=(player, *call_at), called=call)
            if call is not None:
                entry = self._pending_prediction[pred[2]] = (pred[0], pred[1], self.state.current_hole, call)

                def withdraw(who=pred[2], entry=entry) -> None:
                    if self._pending_prediction.get(who) is entry:
                        del self._pending_prediction[who]
                if_dropped(call, withdraw)

        spoken = not skip_setup_line and c.preshot
        turn = getattr(event.hud, "_line_turn", None)
        if turn is None:   # results supplied without _preshot_model (replay, tests): roll here
            turn = self.rng.random() <= rate
        waiting = self._partner_to_play(player, event.hud.shot_number)
        if spoken and waiting:
            # GSPro flashes the hitter's next ball before the partner's turn (Josh's deep-rough 26 yards
            # shown before Corey teed off): the team's next stroke isn't set up until the pick.
            log.info("Setup line skipped: %s still to play stroke %s", waiting, event.hud.shot_number - 1)
        elif spoken and not turn:
            log.info("Setup line skipped: not this shot's turn (rate %.0f%%)", rate * 100)
        elif spoken and (good := setup_lines()):
            if self.speech.is_idle():
                self.speech.say(good)   # (a pack's lines carry their clips: played as is, in one exchange)
                aired(good)
            elif is_putt or (pin_yd is not None and pin_yd <= 40) or not self.packs.on("preshot") and (
                    correction or stymie or (getattr(event.hud, "_penalty", None) or (0, 0, False))[2]):
                task = asyncio.create_task(self._air_setup_when_idle(good, self._shot_seq, PRESHOT_IDLE_WAIT_SECONDS, aired,
                                                                     prepared=canned_setup))
                task.add_done_callback(lambda t: t.cancelled() or t.exception())
            else:
                log.info("Setup line dropped: the booth was talking")

        # Then voice the mid-flight lines while the player sets up. Voicing takes over a second on
        # some CPUs, which would land a wedge call after the ball does. Likeliest outcomes first;
        # whatever isn't ready at impact is voiced then instead.
        order = ("on_target", "left", "right", "short", "long", "coming_back", "layup", "left_trouble", "right_trouble")
        voicing = time.monotonic()
        outcomes = sorted((o for o in plan.lines if o not in plan.audio),   # (a canned call has its clip)
                          key=lambda o: order.index(o) if o in order else len(order))
        concurrent = getattr(self.speech.tts, "concurrent", False)
        if not self._prevoicing():
            return   # cloud voice with tts.prevoice off: the call that airs is voiced at impact/result
        if concurrent:
            # Network TTS: voice every outcome at once so they're all ready in one synth's time,
            # not one-after-another (which would land a trouble call after the ball on a quick swing).
            # On cloud TTS the synth is a network call, not local CPU, so it doesn't starve the OCR
            # loop: pre-voice the result branches too, so the result call is instant instead of paying
            # a synth round-trip after the ball stops. The branches are short and cheap; the one that
            # never airs is a negligible waste.
            # Write each clip into the plan as its own synth finishes, not in one update() after the
            # whole gather: impact cancels this task (_cancel_preshot), and a single post-gather update
            # would throw away every already-finished clip on a quick swing. Per-clip keeps what's done.
            async def voice_into(target: dict, key: str, text: str, speaker: str) -> None:
                if (audio := await self.speech.prepare(Line(speaker, text))) is not None:
                    target[key] = audio
            await asyncio.gather(
                *(voice_into(plan.audio, o, plan.lines[o], self.speakers[0]) for o in outcomes),
                *(voice_into(plan.reaction_audio, o, plan.reactions[o], self._reaction_speaker(o))
                  for o in plan.reactions if o not in plan.reaction_audio),
            )
        else:
            # Local CPU (Kokoro): one at a time, likeliest first, so concurrent synths don't starve OCR.
            # Result lines stay on-demand here (they have slack after the ball stops) to keep a pile of
            # unused branch audio off the CPU at setup, where it was starving OCR reads.
            for outcome in outcomes:
                audio = await self.speech.prepare(Line(self.speakers[0], plan.lines[outcome]))
                if audio is not None:
                    plan.audio[outcome] = audio
        if plan.audio or plan.reaction_audio:
            log.info("Voiced %s/%s flight, %s/%s result lines in %.1fs, %.1fs after the setup was seen",
                     len(plan.audio), len(plan.lines), len(plan.reaction_audio), len(plan.reactions),
                     time.monotonic() - voicing, time.monotonic() - self._plan_made_at)

    def _build_plan(self, data: dict, player: str | None, to_pin: str | None, facts_text: str,
                    seen_image: bool, is_putt: bool = False) -> FlightPlan:
        hazards = []
        for h in data.get("hazards") or []:
            if isinstance(h, dict) and h.get("side") in ("left", "right", "short", "long"):
                edge = tuple((float(e[0]), float(e[1])) for e in h.get("edge") or ()
                             if isinstance(e, (list, tuple)) and len(e) == 2
                             and all(isinstance(v, (int, float)) for v in e))
                off, wide = h.get("off_yards"), h.get("wide_yards")
                hazards.append(Hazard(kind=str(h.get("kind", "trouble")), side=h["side"],
                                      from_yards=h.get("from_yards"), to_yards=h.get("to_yards"), edge=edge,
                                      off_yards=float(off) if isinstance(off, (int, float)) else None,
                                      wide_yards=float(wide) if isinstance(wide, (int, float)) else None))
        named = {side: kind for side, kind in (data.get("named") or {}).items()
                 if side in ("left", "right") and isinstance(kind, str)}
        plan = FlightPlan(player=player, to_pin=to_pin, hazards=hazards, is_putt=is_putt, named=named)
        for outcome, text in (data.get("flight_lines") or {}).items():
            if outcome not in FLIGHT_OUTCOMES or not text:
                continue
            line = parse_lines(json.dumps({"lines": [{"speaker": self.speakers[0], "text": text}]}),
                               self.speakers, self.cfg.commentary.max_words_per_line, self._persona_names)
            if line and not is_putt and (club := names_club(line[0].text)):
                log.info("Dropped the %s flight line (names a club, %r, before it's known): %r", outcome, club, line[0].text)
                continue
            if outcome == "water":
                # The water tease names the water, which the unseen-scenery grounding would reject.
                # It's only ever played when the GSPro log confirms the ball is wet, so the water is a
                # fact, not a guess; guard only against an invented number (as the reactions do).
                if line and not re.search(r"\d", line[0].text) and not self._on_air().slip(line[0].text):
                    plan.lines[outcome] = line[0].text
                continue
            if line and _names_other_scenery(line[0].text, plan.named.get(outcome.removesuffix("_trouble"))
                                             if outcome.endswith("_trouble") else None):
                continue
            good, _ = self._grounded(line, facts_text, mode="flight", seen_image=seen_image)
            if good:
                plan.lines[outcome] = good[0].text
        plan.reactions = self._build_reactions(data, is_putt, facts_text)
        log.info("Flight plan: hazards %s; lines for %s; reactions for %s",
                 [f"{h.kind} {h.side}" + (f" {h.from_yards}-{h.to_yards}yd" if h.from_yards else "") for h in hazards] or "none",
                 sorted(plan.lines), sorted(plan.reactions))
        return plan

    def _play_reaction(self, plan: FlightPlan, outcome: str, text: str, impact_seq: int | None = None) -> object:
        """Air a pre-written result line, with the colour reply after it on a long holed putt. Returns
        the main line's audio (None when it's voiced now)."""
        line = Line(speaker=self.speakers[0], text=text)
        line._from_plan = plan.canned   # (a pack's words: its pick credited on air)
        lines = [line]
        audio = plan.reaction_audio.get(outcome)
        reply = plan.reactions.get("holed_reply") if outcome in ("holed", "lip_in") else None
        if reply:
            lines.append(Line(speaker=self._reaction_speaker("holed_reply"), text=reply))
            lines[1]._from_plan = plan.canned
            reply_audio = plan.reaction_audio.get("holed_reply")
            # A sequence skips a clip with no audio, so voice both now unless both are ready.
            if audio is not None and reply_audio is not None:
                self.speech.say_prepared_sequence([(line, audio), (lines[1], reply_audio)])
            else:
                self.speech.say(lines, interrupt=True)
        elif audio is not None:
            self.speech.say_prepared(line, audio)
        else:
            self.speech.say([line], interrupt=True)
        self.state.record_lines(lines)
        self._write_transcript(lines, "reaction", impact_seq=impact_seq, after=True)
        return audio

    def _reaction_uncalled(self, plan: FlightPlan, outcome: str, text: str) -> str | None:
        """Why a pre-written result line holds the booth to a call it never made out loud (the setup
        line with it was dropped unheard), or None."""
        lines = [Line(speaker=self.speakers[0], text=text)]
        if outcome in ("holed", "lip_in") and (reply := plan.reactions.get("holed_reply")):
            lines.append(Line(speaker=self._reaction_speaker("holed_reply"), text=reply))
        # Written knowing the call was planned ("You called Derek's putt in"), so any word of a call
        # needs it heard; the general check below can take that for a quotation of a description. One
        # still playing isn't heard yet, and this reaction would cut it off.
        heard = plan.call_line is not None and getattr(plan.call_line, "_speech", None) in (None, "aired")
        if plan.predicted and not heard and any(_CALL_WORDS.search(l.text) for l in lines):
            return "leans on the putt call, which was never heard"
        return next((why for i, l in enumerate(lines) if (why := self._uncalled(l, False, lines[:i]))), None)

    def _reaction_speaker(self, outcome: str) -> str:
        """The voice of a pre-written result line: the play-by-play's, except the colour reply to a holed putt."""
        return self.speakers[1] if outcome == "holed_reply" and len(self.speakers) > 1 else self.speakers[0]

    def _build_reactions(self, data: dict, is_putt: bool, facts_text: str = "") -> dict[str, str]:
        """The pre-written result lines. Each is written for one known outcome and is played only
        when that outcome happens, so the usual result-grounding (which would reject "found the
        green" before the ball lands) doesn't apply; only invented numbers and reused phrasing do."""
        out: dict[str, str] = {}
        recent = [l.text for l in self.state.recent_lines]
        # (this putt's score, the comeback's): a holed reaction may only name the first, a miss or a
        # conceded lag only the second ("the comeback putt for par" when the comeback was for bogey).
        putt_for = m.groups() if is_putt and (m := PUTT_FOR_FACT.search(facts_text)) else None
        # Which N-putt holing it makes (and the conceded tap-in after a lag), when the facts count them.
        putts = (m.group(1) if is_putt and (m := PUTT_COUNT_FACT.search(facts_text)) else None)
        next_putts = _PUTT_WORDS[_PUTT_WORDS.index(putts) + 1] if putts in _PUTT_WORDS[:-1] else None
        for outcome, text in (data.get("reaction_lines") or {}).items():
            if outcome not in reaction_outcomes(is_putt, lag=True) + (("holed_reply",) if is_putt else ()) \
                    or not text:
                continue
            parsed = parse_lines(json.dumps({"lines": [{"speaker": self._reaction_speaker(outcome), "text": text}]}),
                                 self.speakers, self.cfg.commentary.max_words_per_line, self._persona_names)
            if not parsed:
                log.info("Dropped the pre-written %s reaction (unparseable): %r", outcome, text)
                continue
            body = parsed[0].text
            # The result claim ("found the green") is trusted - it only plays when that outcome
            # happens. Guard only against a quoted number (a guess at a distance we don't have yet)
            # and reused phrasing.
            # A number from the facts (the putt's length) is fine; any other is a guess at a
            # distance we don't have yet.
            known = set(re.findall(r"\d+(?:\.\d+)?", facts_text))
            said = re.findall(r"\d+(?:\.\d+|,\d{1,2}(?!\d))?", body)   # "7,5": a decimal comma
            if any(n.replace(",", ".") not in known for n in said):
                log.info("Dropped the pre-written %s reaction (quotes a number not in the facts): %r", outcome, body)
                continue
            if phrase := repeats(body, [self.system_examples]) or repeats(body, recent):
                log.info("Dropped the pre-written %s reaction (reuses %r): %r", outcome, phrase, body)
                continue
            if not is_putt and (club := names_club(body)):
                log.info("Dropped the pre-written %s reaction (names a club, %r, before it's known): %r", outcome, club, body)
                continue
            if putt_for and (named := wrong_putt_score(body, *putt_for, holed=outcome in ("holed", "lip_in", "holed_reply"))):
                log.info("Dropped the pre-written %s reaction (calls a putt for %s): %r", outcome, named, body)
                continue
            if outcome in ("holed", "lip_in", "holed_reply") \
                    and (named := wrong_holed_putt(body, putt_for[0] if putt_for else None, putts)):
                log.info("Dropped the pre-written %s reaction (holing it makes %s, not %s): %r", outcome,
                         " / ".join(x for x in (putt_for and putt_for[0], putts and f"a {putts}-putt") if x),
                         named, body)
                continue
            if outcome == "gimme" and (named := (putt_for and wrong_conceded_score(body, *putt_for))
                                       or wrong_holed_putt(body, putt_for[1] if putt_for else None, next_putts)):
                log.info("Dropped the pre-written gimme reaction (the hole is %s, not %s): %r",
                         " / ".join(x for x in (putt_for and putt_for[1], next_putts and f"a {next_putts}-putt") if x),
                         named, body)
                continue
            if called := self._on_air().slip(body):
                log.info("Dropped the pre-written %s reaction (calls %s %s): %r", outcome, called[1], called[0], body)
                continue
            if said := wrong_round_score(body, facts_text):
                log.info("Dropped the pre-written %s reaction (round score %r isn't in the facts): %r", outcome, said, body)
                continue
            out[outcome] = body
        return out

    # --- canned lines (canned.py): the plan's calls and the setup line from the pack ---

    def _canned_fill(self, player: str | None, feet: float | None = None) -> dict:
        return {"name": self._display(player) if player else None,
                "feet": (f"{n} foot" if (n := round(feet)) == 1 else f"{n} feet") if feet and feet >= 1 else None}

    def _canned_hole_par(self, label: str | None | object = _LIVE, r=None, also: tuple = (),
                         doubt: bool = False, hole: int | None = None) -> int | None:
        """The hole's par for a pack's calls: the banner's own (`label`, by default the one up now), else
        the course card's for its hole number, else unknown (never the last hole's, kept over a banner
        read without its par), and the pars `also` given (GSPro's own, or the card's for a known start hole;
        `doubt`: GSPro's, so a disagreement puts the hole in doubt; `hole`, GSPro's number for it, where
        the banner has none), and GSPro's round file's for the live round's hole.
        Unknown too where any two disagree: a card can mismatch the holes being played, and a banner's
        par can be misread, and either way a par could be called a bogey."""
        if not self.cfg.canned.kinds():
            return None   # (no pack in use: nothing to call with it, and no file to read for it)
        if label is _LIVE:
            label, r = self.state.current_hole, self.round
        n, card = re.match(r"Hole (\d+)", label or ""), getattr(r, "course_card", None)
        number = int(n.group(1)) if n else hole
        if number and r is not None and (getattr(r, "id", None), number) in self._par_doubts:
            return None   # (its pars seen at odds before: by a matched GSPro file)
        carded = card.par.get(number) if number and card and card.par else None
        if number and r is not None and r is self.round and self._file_live():
            # (GSPro's round file's own par for the hole, from any stroke of this round on it: a disagreement
            # puts the hole in doubt, whichever handler saw it, the wrap's included)
            try:
                ours = self._file_round_test(r)
                filed = {t.par for t in self._file_tracks if t.hole == number and t.par and ours(t)}
            except sqlite3.Error as e:
                log.warning("Couldn't check GSPro's round file pars are this round's: %s", e)
                filed = set()
            if filed:
                also, doubt = (*also, *filed), True
        m = re.search(r"par (\d)", label or "", re.IGNORECASE)
        banner = int(m.group(1)) if m else None
        pars = {p for p in (banner, carded, *also) if p}
        if len(pars) > 1 and doubt and number:   # (GSPro's file among them: the hole's in doubt from now on)
            log.info("Hole %s's pars are at odds (%s): no canned score calls on it", number, sorted(pars))
            self._par_doubts.add((getattr(r, "id", None), number))
        return pars.pop() if len(pars) == 1 else None

    async def _canned_plan(self, plan: FlightPlan, hud: Hud, is_putt: bool, player: str | None) -> None:
        """The flight and result calls from the pack, voice and all, in place of the written ones: read
        and decoded off the loop, two dozen clips being a lot to hold an impact up for."""
        spoken = self._canned_spoken()
        current_par = self._canned_hole_par()
        fill = self._canned_fill(player)
        feet = (to_yards(hud.to_pin) or 0) * 3
        putt_fill = self._canned_fill(player, feet)
        with_reply = len(self.speakers) > 1
        if not self.commentary_on:   # (off air: no calls, as the branch call would give none)
            fill = putt_fill = None

        def load() -> None:
            with self.packs.batch():
                self._canned_plan_load(plan, hud, is_putt, current_par, fill, putt_fill, spoken, with_reply)

        await asyncio.to_thread(load)

    def _canned_plan_load(self, plan: FlightPlan, hud: Hud, is_putt: bool, par: int | None, fill: dict | None,
                          putt_fill: dict | None, spoken, with_reply: bool) -> None:
        yards = to_yards(hud.to_pin)
        flights, reactions = self.packs.on("flight"), self.packs.on("reactions")
        if flights:
            plan.lines.clear()
            plan.audio.clear()
        if reactions:
            plan.reactions.clear()
            plan.reaction_audio.clear()
        if fill is None:
            return
        # (none loaded, nor voiced, for calls the booth won't play)
        flights = flights and self.cfg.commentary.in_flight
        reactions = reactions and self.cfg.commentary.pre_reactions
        if reactions:   # (its result calls are this stroke's and par's: a corrected count isn't theirs)
            plan.canned, plan.canned_stroke, plan.canned_par = True, hud.shot_number, par
        if not is_putt:
            st = canned.shot_type(hud.shot_number, par, yards, hud.lie)
            if st is None:   # (a tee shot on a hole of unread par: drive or approach, no telling)
                return
            if reactions:
                plan.canned_shot = st
            plan.canned_flights = flights
            for outcome in FLIGHT_OUTCOMES if flights else ():
                if got := self.packs.pick("flight", f"flight/{st}/{outcome}", fill, spoken):
                    self._canned_put(plan.lines, plan.audio, outcome, got)
            for outcome in RESULT_OUTCOMES if reactions else ():
                if got := self.packs.pick("reactions", f"lie/{st}/{outcome.replace(' ', '_')}", fill, spoken):
                    self._canned_put(plan.reactions, plan.reaction_audio, outcome, got)
            return
        feet = (yards or 0) * 3
        band, made = canned.putt_band(feet), canned.putt_for(putt_to_par(hud.shot_number, par))
        if not (reactions and band and made):
            return
        lag = self.cfg.commentary.gimme_lag_feet > 0 and feet >= self.cfg.commentary.gimme_lag_feet
        for outcome in reaction_outcomes(True, lag=lag):
            if got := self.packs.pick("reactions", f"putt/{band}/{made}/{outcome}", putt_fill, spoken):
                self._canned_put(plan.reactions, plan.reaction_audio, outcome, got)
        if (holed_putt_level(feet, putt_to_par(hud.shot_number, par)) or 0) >= REPLY_PUTT_LEVEL \
                and with_reply \
                and (got := self.packs.pick("reactions", f"holed_reply/{band}/{made}", putt_fill, spoken)):
            self._canned_put(plan.reactions, plan.reaction_audio, "holed_reply", got)

    @staticmethod
    def _canned_put(texts: dict, clips: dict, key: str, got: list) -> None:
        texts[key] = got[0][0].text
        if got[0][1] is not None:   # (the booth's own voice: pre-voiced below like a written call)
            clips[key] = got[0][1]

    def _canned_setup(self, hud: Hud, player: str | None, is_putt: bool) -> list | None:
        """A setup line (or exchange) from the pack: [(line, clip)], or None for none."""
        yards, par, stroke = to_yards(hud.to_pin), self._canned_hole_par(), hud.shot_number
        if getattr(hud, "_mulligan", False) and not getattr(hud, "_misread", False) and self.packs.on("shot") \
                and (got := self._canned_pick("shot", "shot/event/mulligan", self._canned_fill(player))):
            return got   # (the mulligan is called here, so the re-hit's own call won't be)
        if is_putt:
            feet = (yards or 0) * 3
            band, made = canned.putt_band(feet), canned.putt_for(putt_to_par(stroke, par))
            cell = f"preshot/putt/{band}/{made}" if band and made else None
            fill = self._canned_fill(player, feet)
        else:
            fill = self._canned_fill(player)
            if stroke == 1 and par in (3, 4, 5):
                r = self.round
                when = ("opening" if r and r.seq == 1
                        else "final" if r and r.holes_confirmed and r.seq == r.holes else "middle")
                cell = f"preshot/tee/par{par}/{when}"
            elif stroke and stroke > 1 and canned.lie(hud.lie) == "tee":
                cell = "preshot/tee/retee"   # (a re-tee after a penalty)
            elif not stroke or not par or yards is None:   # (chip, approach or lay-up: no telling)
                cell = None
            else:
                # A lie read is needed (none gets no line).
                lie = canned.lie(hud.lie)
                spot = (None if lie == "sand" and yards is None   # (which bunker, there's no telling)
                        else "greenside_bunker" if lie == "sand" and yards <= 50
                        else "fairway_bunker" if lie == "sand"
                        else "chip" if lie in canned.PLAYABLE + canned.TROUBLE and yards is not None
                        and yards <= CHIP_YARDS
                        else "recovery" if lie in canned.TROUBLE
                        else "layup" if lie in ("fairway", "semi rough", "rough") and yards is not None and yards > 260
                        else "fairway" if lie == "fairway" else "rough" if lie in ("rough", "semi rough")
                        else None)
                # One short of par, par needs it close and a one-putt: a chip for par is still "regulation",
                # an approach a "save", and a recovery or lay-up can only save bogey.
                stake = ("scoring" if stroke < par - 2 or (stroke == par - 2 and (yards or 999) <= 150)
                         else "regulation" if stroke == par - 2
                         else ("regulation" if spot in ("chip", "greenside_bunker")
                               else "save" if spot in ("fairway", "rough", "fairway_bunker") else "scramble")
                         if stroke == par - 1 else "scramble")
                cell = f"preshot/{spot}/{stake}" if spot else None
        return self._canned_pick("preshot", cell, fill) if cell else None

    def _canned_wrap(self, finished_hole: str | None, next_hole: str | None, after_speech: bool = False,
                     shot_seq: int | None = None) -> bool:
        """The between-holes wrap from the pack, for the side that scored best on the hole just
        finished. False (quiet) when the scorecard hasn't the score yet or the pack has no item.
        `after_speech`: aired once what's on air finishes (bounded), off the caller's hands, and only
        if no shot or hole has come since."""
        r = self.round
        if not r or r.ended or r.seq <= 1:
            return False
        # The par and the score must both be the hole the card has as just finished (seq - 1): the
        # banner's hole must be it (one from before a missed hole change is another's), and its par the
        # banner's or the card's (r.par can hold one carried over from the hole before).
        seq = r.seq - 1
        shown = re.match(r"Hole (\d+)", finished_hole or "")
        if not shown or r.hole_number(seq) != int(shown.group(1)):
            return False
        if (par := self._canned_hole_par(finished_hole, r)) is None:
            return False
        self._apply_log_corrections()
        scored = [(s - par, i, side) for i, side in enumerate(r.sides)
                  if (s := r.card_score(side, seq)) is not None]
        if not scored:
            return False
        to_par, _, side = min(scored, key=lambda x: x[:2])
        # (the last hole, or the turn, only on a known hole count: a guessed nine can run on to eighteen)
        cells = canned.segment_cells(to_par, self._canned_hole_par(next_hole, r), r.seq,
                                     r.holes if r.holes_confirmed else 0)
        name = self._display(side.players[0]) if len(side.players) == 1 else side.label
        got = self._canned_pick("segment", cells, {"name": name})
        if not got:
            log.info("Wrap: no canned wrap for %s", cells or finished_hole)
            return False
        lines = [line for line, _ in got]
        if after_speech:
            self._bg(self._air_canned_wrap(lines, cells, r, r.seq, self._shot_seq if shot_seq is None else shot_seq,
                                           next_hole, self._hole_changes))
            return True
        self._air_lines("segment", lines)
        log.info("Wrap: canned (%s): %r", " | ".join(cells), [line.text for line in lines])
        return True

    async def _air_canned_wrap(self, lines: list, cells: list[str], r, seq: int, shot_seq: int,
                               next_hole: str | None = None, changes: int | None = None) -> None:
        # (the hole's last reaction let finish, so the wrap doesn't cut it off mid-sentence)
        await self._drain_speech(self.cfg.commentary.wrap_wait_seconds + 10)
        await self._wait_out_held_banter()
        number = lambda label: (m := re.match(r"Hole (\d+)", label or "")) and m.group(1)
        if self.round is not r or r.ended or getattr(r, "closing", False) or r.seq != seq \
                or self._shot_seq != shot_seq or changes is not None and self._hole_changes != changes \
                or number(self.state.current_hole) != number(next_hole):   # (a hole correction under way)   # (closing: quit, its end still being written)
            log.info("Wrap: canned (%s) dropped: play moved on before it aired", " | ".join(cells))
            return
        self._air_lines("segment", lines)
        log.info("Wrap: canned (%s): %r", " | ".join(cells), [line.text for line in lines])
