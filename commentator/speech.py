import asyncio
import importlib
import itertools
import logging
import threading
import time
from dataclasses import dataclass, field

from . import perf_log
from .config import Config
from .models import Line, queue_line, settle_line
from .tts import TTS, Audio, StreamedAudio
from .usage import tts_cost

log = logging.getLogger(__name__)

WORDS_PER_SECOND = 2.7
# The audio device powers down when idle; the first clip after a gap loses its opening moments
# while it wakes (the opener, minutes into silence, was starting mid-word). Lead silence after a
# gap absorbs the wake-up instead of the speech.
_IDLE_GAP_SECONDS = 5.0
_WAKE_LEAD_SECONDS = 0.6
_last_play_end = 0.0
_last_lead = 0.0   # the wake-up silence before the clip now playing (not speech)
# Requests per line, all told (hedges and replacements for errored ones): caps a fast-failing error
# (bad key, outage) at a handful of calls.
_MAX_REQUESTS = 5
# A streamed clip that goes this long without another block after it started is cut off there.
_STREAM_GAP_SECONDS = 3.0
# A live line that takes longer than this from being queued to starting to play is logged.
_SLOW_LINE_SECONDS = 1.5


def warm_audio() -> None:
    """Import the sound library (PortAudio starting up: up to a second), in a thread at startup rather
    than on the event loop at the first line played."""
    try:
        importlib.import_module("sounddevice")
    except Exception:
        pass   # no sound here: playing a line says so


async def play(audio: Audio) -> None:
    import numpy as np
    import sounddevice as sd

    global _last_play_end, _last_lead
    lead = _WAKE_LEAD_SECONDS if time.monotonic() - _last_play_end > _IDLE_GAP_SECONDS else 0.0
    _last_lead = lead
    if isinstance(audio, StreamedAudio):
        await _play_stream(audio, lead)
        _last_play_end = time.monotonic()
        return
    samples = audio.samples
    if lead:
        pad = np.zeros(int(audio.sample_rate * lead), dtype=samples.dtype)
        samples = np.concatenate([pad, samples])

    @perf_log.timed("audio")
    def _play() -> None:
        sd.play(samples, audio.sample_rate)
        sd.wait()

    await asyncio.to_thread(_play)
    _last_play_end = time.monotonic()


async def _play_stream(audio: StreamedAudio, lead: float) -> None:
    """Play a clip as it downloads, in small blocks so an interrupt cuts it off within ~50 ms.
    Playback waits for `audio.prebuffer` seconds of audio (or the whole clip, if shorter): the stream
    arrives in uneven bursts, and starting on its first block (often a few ms of sound) runs the
    sound card dry within a few tenths of a second on most lines."""
    import numpy as np
    import sounddevice as sd

    stop = threading.Event()
    block = max(1, audio.sample_rate // 20)
    need = int(audio.prebuffer * audio.sample_rate)
    underruns = 0

    @perf_log.timed("audio")
    def _run() -> None:
        nonlocal underruns
        blocks = audio.blocks(stop)
        held: list = []
        for chunk in blocks:
            held.append(chunk)
            if sum(len(c) for c in held) >= need:
                break
        if stop.is_set() or not held:
            return
        with sd.OutputStream(samplerate=audio.sample_rate, channels=1, dtype="float32") as out:
            if lead:
                out.write(np.zeros((int(audio.sample_rate * lead), 1), dtype="float32"))
            first = True
            for chunk in itertools.chain(held, blocks):
                for i in range(0, len(chunk), block):
                    if stop.is_set():
                        out.abort()
                        return
                    piece = chunk[i:i + block]
                    # write() reports whether the card ran dry since the last write (a gap in the voice).
                    if out.write(piece.reshape(-1, 1)) and not first:
                        underruns += 1
                    first = False
                    audio.played += len(piece)

    try:
        await asyncio.to_thread(_run)
    finally:
        stop.set()
        if underruns:
            log.info("Streamed clip ran dry %s time(s) while playing (%.1fs of %.1fs played)",
                     underruns, audio.played / audio.sample_rate, audio.seconds)


def _audio_seconds(audio: Audio | None) -> float:
    """Playback length of a synthesized clip, for the cost estimate (TTS is billed by audio time)."""
    if audio is None:
        return 0.0
    if isinstance(audio, StreamedAudio):
        return audio.seconds
    try:
        return len(audio.samples) / audio.sample_rate
    except Exception:
        return 0.0


def stop_playback() -> None:
    try:
        import sounddevice as sd

        sd.stop()
    except Exception:
        pass


def _aired_seconds(audio: Audio | None) -> float:
    """How much of a clip reached the speakers: a streamed clip cut off mid-line counts only the
    part played (it may have downloaded all of it)."""
    if isinstance(audio, StreamedAudio):
        return audio.played / audio.sample_rate
    return _audio_seconds(audio)


HEARD_FRACTION = 0.7


def _heard_enough(line: Line, audio: Audio | None, elapsed: float) -> bool:
    """Whether a line cut off mid-way still got most of its words out."""
    estimate = len(line.text.split()) / WORDS_PER_SECOND
    if isinstance(audio, StreamedAudio):
        played = _aired_seconds(audio)   # (speech only: the wake-up silence isn't counted)
        length = audio.seconds if audio.finished.is_set() and audio.ok else max(audio.seconds, estimate)
    elif audio is not None:
        length = _audio_seconds(audio)
        played = min(max(0.0, elapsed - _last_lead), length)
    else:
        played, length = elapsed, estimate
    return length > 0 and played >= HEARD_FRACTION * length


@dataclass
class _Queued:
    """A live line waiting its turn. On a network voice its synth starts as soon as it's queued, so a
    stalled line doesn't hold up voicing the ones behind it; playback still goes in queue order."""

    gen: int
    line: Line
    deadline: float | None  # time.monotonic() by which it must be playing, or None
    exchange: int  # lines from one say() call: lose one and the replies after it go too
    task: asyncio.Task | None = None
    queued: float = field(default_factory=time.monotonic)


def _discard(item: _Queued) -> None:
    """Stop a dropped line's voicing: cancel its synth, or if that already returned a clip that is
    still streaming, stop the download."""
    task = item.task
    if task is None:
        return
    if not task.done():
        task.cancel()
    elif not task.cancelled() and task.exception() is None:
        _, audio = task.result()
        if isinstance(audio, StreamedAudio):
            audio.cancel()


class SpeechQueue:
    """Synthesizes the next line while the current one plays, so the booth doesn't pause between speakers."""

    def __init__(self, cfg: Config, tts: TTS, player=play, stopper=stop_playback) -> None:
        self.cfg = cfg
        self.tts = tts
        # Respells names for the voice (League.spoken); the engine sets it from the league file.
        self.spoken = lambda text: text
        self._play = player
        self._stop = stopper
        # A line past its deadline is dropped, never played late.
        self._text_q: asyncio.Queue[_Queued] = asyncio.Queue()
        # (generation, line, audio, deadline, when a live line was queued or None for a prepared one,
        # its say() exchange or None for a prepared one)
        self._audio_q: asyncio.Queue[tuple[int, Line, Audio | None, float | None, float | None, int | None]] = \
            asyncio.Queue(maxsize=1)
        # The synth the loop is waiting on; interrupt() cancels it (queued ones are cancelled as they're
        # drained) so a stalled request can't hold up the line that superseded it.
        self._synth_task: asyncio.Task | None = None
        self._exchange = 0
        self._lost_exchange: int | None = None
        self._dropped_exchanges = range(0)   # see drop_since
        self._synth_exchange: int | None = None
        # Commentary off: nothing is voiced or played.
        self.muted = False
        # Lines accepted but not yet finished playing, including the ones mid-synthesis or mid-playback.
        self._pending = 0
        # Bumped by interrupt(); lines from an older generation are skipped wherever they are.
        self._generation = 0
        self._playing: asyncio.Task | None = None
        # The pause before a line (tts.turn_gap_seconds / line_gap_seconds), cancelled by interrupt().
        self._gap: asyncio.Task | None = None
        # When the last line finished airing and who said it; a line after a longer silence gets no gap.
        self._last_end: float | None = None
        self._last_speaker: str | None = None
        # The generation of the prepared sequence (wrap/closer) currently feeding the audio queue, or
        # None when none is. The synth loop and the feeder both park on the maxsize-1 audio queue and
        # would otherwise alternate, splicing a concurrent say() (a late reaction) into the middle of
        # the exchange; while a sequence owns this the synth loop drops its output instead of
        # competing. It's the owning generation, not a bool, so a plain interrupt (which bumps the
        # generation but not this) is still cleared by the feeder, and an overlapping sequence keeps
        # ownership until it finishes.
        self._sequencing: int | None = None
        # The generation an aside (news, trivia, scores) is airing in: a new shot doesn't drop the rest
        # of it, and the engine holds a routine shot's calls until it's done (it's long, and paid for).
        self._banter_gen: int | None = None
        self._banter_lines: set[int] = set()   # id()s of its lines still to air
        self._banter_hold = False              # no shot cuts it off, not even a big moment (the engine's call)
        # Per-session audio tally, for the cost estimate. "synth" counts every clip actually run
        # through TTS (including pre-voiced branches that never air); "spoken" counts only the clips
        # that reached the speakers. The gap is the pre-voicing waste. Non-blocking dict increments.
        self.audio_stats = {
            "synth_clips": 0, "synth_chars": 0, "synth_seconds": 0.0,
            "spoken_clips": 0, "spoken_chars": 0, "spoken_seconds": 0.0,
            "pack_clips": 0, "pack_seconds": 0.0,   # (a canned pack's recordings: aired, never synthesized)
        }
        # Characters sent to the voice since the round started; None between rounds.
        self._round_chars: int | None = None
        # Where per-request TTS rows and per-line air rows go (the engine's UsageLog), for the cost and
        # latency summary (`commentator cost`). None: not recorded.
        self.usage = None
        # Told of each line once it's played: (line, when it started (time.time()), seconds it ran).
        # The line also keeps them (`_aired`), for one logged after it's played.
        self.on_aired = None

    def _record(self, row: dict) -> None:
        if self.usage is None:
            return
        try:
            self.usage.write(row)
        except Exception as e:
            log.debug("Usage row not written: %s", e)

    @property
    def provider(self) -> str:
        """The voice provider lines are going to now (with fallbacks, the one picked for this round)."""
        return getattr(self.tts, "provider", None) or self.cfg.tts.provider

    def start_round(self, holes: int, players: int) -> None:
        """A round is starting: with voice fallbacks, pick the provider for it (docs/booth.md)."""
        self._round_chars = 0
        if hasattr(self.tts, "start_round"):
            self.tts.start_round(holes, players)

    def end_round(self, holes: int, players: int) -> None:
        """Log the round's voiced characters, for the next rounds' estimates (tts.chars_per_player_hole)."""
        chars, self._round_chars = self._round_chars, None
        if chars and holes > 0 and players > 0:
            self._record({"kind": "tts_round", "holes": holes, "players": players, "chars": chars})
            if budget := getattr(self.tts, "budget", None):
                budget.per_hole.append(chars / (holes * players))

    def _record_tts(self, purpose: str, attempt: int, chars: int, outcome: str, started: float,
                    first: float | None, audio_s: float, provider: str | None = None, *,
                    billed_chars: int | None = None, cost_usd: float | None = None) -> None:
        provider = provider or self.provider
        if billed_chars is not None:
            chars = billed_chars
        if budget := getattr(self.tts, "budget", None):
            budget.add(provider, chars)
        if self._round_chars is not None:
            self._round_chars += chars
        model = self.cfg.tts.openai_model if provider == "openai" else provider
        price_model = "google" if provider == "shotcast" else model
        self._record({
            "kind": "tts", "provider": provider, "model": model, "purpose": purpose,
            "attempt": attempt, "chars": chars, "outcome": outcome,
            "first_audio_s": round(first, 3) if first is not None else None,
            "total_s": round(time.monotonic() - started, 3), "audio_s": round(audio_s, 2),
            "est_cost_usd": cost_usd if cost_usd is not None else round(tts_cost(price_model, chars, audio_s), 6),
            **({"cost_usd": cost_usd} if cost_usd is not None else {}),
        })

    @property
    def _streaming(self) -> bool:
        return bool(self.cfg.tts.stream and getattr(self.tts, "remote", False) and hasattr(self.tts, "stream"))

    @property
    def prevoicing(self) -> bool:
        """Whether lines that might not air (setup branches, wrap/closer branches, asides) should be
        voiced ahead. Always on a local voice (free); on a cloud voice only with tts.prevoice."""
        return self.cfg.tts.prevoice or not getattr(self.tts, "remote", False)

    def _count_synth(self, text: str, audio: Audio | None) -> None:
        if audio is None:  # console/local-silent providers cost nothing to "synthesize"
            return
        self.audio_stats["synth_clips"] += 1
        self.audio_stats["synth_chars"] += len(text)
        self.audio_stats["synth_seconds"] += _audio_seconds(audio)

    def _count_spoken(self, text: str, audio: Audio | None) -> None:
        if audio is None:
            return
        if getattr(audio, "_pack", False):
            self.audio_stats["pack_clips"] += 1
            self.audio_stats["pack_seconds"] += _aired_seconds(audio)
            return
        self.audio_stats["spoken_clips"] += 1
        self.audio_stats["spoken_chars"] += len(text)
        self.audio_stats["spoken_seconds"] += _aired_seconds(audio)

    def _aired(self, line: Line, began: float, seconds: float) -> None:
        line._aired = (began, seconds)
        if self.on_aired is not None:
            try:
                self.on_aired(line, began, seconds)
            except Exception as e:
                log.debug("Line's air time not noted: %s", e)

    def say(self, lines: list[Line], interrupt: bool = False, deadline: float | None = None,
            banter: bool = False, hold: bool = False) -> None:
        """Queue lines to voice and play. `deadline` (a time.monotonic()) is when they stop being worth
        saying; each line is also dropped if its voice isn't ready within live_deadline_seconds."""
        if self.muted:
            self._unheard(lines)
            return
        if interrupt:
            self.interrupt()
            if banter:
                self._banter_gen, self._banter_lines = self._generation, {id(line) for line in lines}
                self._banter_hold = hold
        else:
            # Commentary on a shot from two shots ago is worse than none.
            backlog = self._text_q.qsize() + self._audio_q.qsize()
            if backlog >= self.cfg.commentary.max_speech_backlog:
                log.info("Speech backlog %s; dropping %s queued lines", backlog, self._text_q.qsize())
                self._drain(self._text_q)
        self._exchange += 1
        eager = getattr(self.tts, "concurrent", False)  # a local CPU voice goes one line at a time
        for line in lines:
            item = _Queued(self._generation, line, deadline, self._exchange)
            if (clip := getattr(line, "_clip", None)) is not None:
                # Already voiced (a canned pack's clip): it takes its turn in the queue, no synth.
                item.task = asyncio.get_running_loop().create_future()
                item.task.set_result((True, clip))
            elif eager:
                self._start_synth(item)
            queue_line(line)
            self._text_q.put_nowait(item)
            self._pending += 1

    @staticmethod
    def _unheard(lines) -> None:
        """Lines dropped before they played (settle_line)."""
        for line in lines:
            settle_line(line, False, log)

    def _start_synth(self, item: _Queued) -> None:
        # A live line waits at most live_deadline_seconds for its voice (or until its own deadline).
        until = time.monotonic() + self.cfg.tts.live_deadline_seconds
        if item.deadline is not None:
            until = min(until, item.deadline)
        item.task = asyncio.create_task(self._synthesize(item.line, until, live=True))

    def _voice_for(self, line: Line):
        """(voice, instructions) for a line. With voice fallbacks the voice is a resolver the TTS calls
        with the provider each request goes to, so a line always gets that provider's voice."""
        language = self.cfg.commentary.language
        if getattr(self.tts, "resolves_voices", False):
            return (lambda provider: self.cfg.tts.voice_for(provider, line.speaker, language)), None
        return self.cfg.tts.voice_for(self.cfg.tts.provider, line.speaker, language)

    def _served(self) -> dict:
        """With voice fallbacks, the kwarg the TTS reports the provider that took a request in."""
        return {"served": {}} if getattr(self.tts, "resolves_voices", False) or self.provider == "shotcast" else {}

    def _tts_kw(self, line: Line) -> dict:
        """A big moment's line (marked by the engine) in an excited speaking style, where the voice has one."""
        if getattr(line, "_excited", False) and getattr(self.tts, "expressive", False):
            return {"excited": True}
        return {}

    @perf_log.timed("voice")
    async def _synthesize(self, line: Line, until: float | None = None, live: bool = False) -> tuple[bool, Audio | None]:
        """Voice a line, returning (ok, audio). A cloud voice's requests either answer in a second or
        two or stall for 30 s+, so a request still unanswered after hedge_after_seconds gets a second
        one alongside it (the first isn't killed; a slow one that would have worked still can) and
        whichever answers first wins. It keeps hedging, at most two requests in flight, until `until`
        (a time.monotonic()), which defaults to prepare_deadline_seconds for a line voiced ahead."""
        if (clip := getattr(line, "_clip", None)) is not None:
            return True, clip   # (a canned pack's recording: no voice asked)
        voice, instructions = self._voice_for(line)
        kw = self._tts_kw(line)
        text = self.spoken(line.text)
        if not getattr(self.tts, "remote", False):
            try:
                audio = await self.tts.synthesize(text, voice, instructions)
            except Exception as e:
                log.warning("TTS failed (%s: %s): %s", type(e).__name__, e, line.text)
                return False, None
            self._count_synth(line.text, audio)
            return True, audio

        cfg = self.cfg.tts
        started = time.monotonic()
        if until is None:
            until = started + cfg.prepare_deadline_seconds
        if self._streaming:
            return await self._synthesize_streamed(line, text, voice, instructions, until, live)
        inflight: list[tuple[asyncio.Task, float]] = []  # (request, when it was sent), oldest first
        sent = 0
        purpose = "live" if live else "ahead"

        async def request(n: int) -> Audio | None:
            at, outcome, audio, served = time.monotonic(), "unanswered", None, self._served()
            try:
                audio = await self.tts.synthesize(text, voice, instructions, **kw, **served)
                if served:
                    audio.provider = served["served"].get("provider")
                outcome = "ok"
                return audio
            except asyncio.CancelledError:
                raise
            except Exception:
                outcome = "error"
                raise
            finally:
                self._record_tts(purpose, n, len(text), outcome, at,
                                 time.monotonic() - at if outcome == "ok" else None, _audio_seconds(audio),
                                 served.get("served", {}).get("provider"))

        def send() -> None:
            nonlocal sent
            sent += 1
            inflight.append((asyncio.create_task(request(sent)), time.monotonic()))

        try:
            while True:
                now = time.monotonic()
                if now >= until - 0.05:
                    break
                if not inflight:
                    if sent >= _MAX_REQUESTS:
                        break
                    send()  # the first request, or a replacement for one that errored
                can_hedge = sent < _MAX_REQUESTS
                tick = min(inflight[-1][1] + cfg.hedge_after_seconds, until) if can_hedge else until
                done, _ = await asyncio.wait([t for t, _ in inflight], timeout=max(tick - time.monotonic(), 0),
                                             return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    inflight = [(t, at) for t, at in inflight if t is not task]
                    if (err := task.exception()) is None:
                        audio = task.result()
                        if sent > 1:
                            log.info("TTS answered in %.1fs after %s requests: %s",
                                     time.monotonic() - started, sent, line.text)
                        self._count_synth(line.text, audio)
                        return True, audio
                    log.warning("TTS request failed (%s: %s): %s", type(err).__name__, err, line.text)
                if done or not can_hedge or time.monotonic() >= until - 0.05:
                    continue
                if len(inflight) >= 2:  # keep two in flight: drop the oldest, long since stalled
                    old, _ = inflight.pop(0)
                    old.cancel()
                log.info("TTS slow (%.1fs); hedging with another request: %s", time.monotonic() - started, line.text)
                send()
        finally:
            for task, _ in inflight:
                task.cancel()
        log.warning("TTS gave up after %.1fs (%s requests): %s", time.monotonic() - started, sent, line.text)
        return False, None

    async def _synthesize_streamed(self, line: Line, text: str, voice, instructions: str | None,
                                   until: float, live: bool) -> tuple[bool, Audio | None]:
        """Stream a line. A request with no audio within first_audio_timeout_seconds (or one that
        errors) gets `retries` more sent alongside it; the first to start is kept and the rest are
        cancelled. A live line returns as soon as its audio starts (it plays while it downloads); a
        line voiced ahead waits for the whole clip. Gives up at `until`."""
        cfg = self.cfg.tts
        started = time.monotonic()
        attempts: list[StreamedAudio] = []
        last_sent = started
        purpose = "live" if live else "ahead"
        kw = self._tts_kw(line)

        def send() -> None:
            nonlocal last_sent
            clip = StreamedAudio(self.tts.stream_sample_rate)
            clip.prebuffer = cfg.stream_prebuffer_seconds
            clip.task = asyncio.create_task(
                self._stream_into(clip, text, voice, instructions, len(attempts) + 1, purpose, kw))
            attempts.append(clip)
            last_sent = time.monotonic()

        winner: StreamedAudio | None = None
        kept = False
        send()
        try:
            while True:
                winner = next((a for a in attempts if a.started.is_set()), None)
                now = time.monotonic()
                if winner is not None or now >= until:
                    break
                waiting = [a for a in attempts if not a.finished.is_set()]
                if len(attempts) <= cfg.retries and (
                        not waiting or now - last_sent >= cfg.first_audio_timeout_seconds):
                    log.info("TTS %s after %.1fs; retrying: %s", "no audio" if waiting else "failed",
                             now - started, line.text)
                    send()
                    continue
                if not waiting:
                    break   # every request failed and the retries are spent
                await asyncio.sleep(0.02)
            if winner is None:
                log.warning("TTS gave up after %.1fs (%s requests): %s", time.monotonic() - started,
                            len(attempts), line.text)
                return False, None
            if len(attempts) > 1:
                log.info("TTS started in %.1fs on request %s of %s: %s", time.monotonic() - started,
                         attempts.index(winner) + 1, len(attempts), line.text)
            for a in attempts:
                if a is not winner:
                    a.cancel()
            if live:
                kept = True
                return True, winner
            try:
                await asyncio.wait_for(winner.finished.wait(), max(until - time.monotonic(), 0.0))
            except TimeoutError:
                log.warning("TTS clip still downloading at its deadline (%.1fs): %s",
                            time.monotonic() - started, line.text)
                return False, None
            if not winner.ok:
                log.warning("TTS stream broke off while voicing ahead: %s", line.text)
                return False, None
            audio = Audio(samples=winner.samples, sample_rate=winner.sample_rate)
            if (provider := getattr(winner, "provider", None)) is not None:
                audio.provider = provider   # the play loop won't air it in a voice since replaced
            return True, audio
        finally:
            for a in attempts:
                if not (kept and a is winner):
                    a.cancel()

    async def _stream_into(self, clip: StreamedAudio, text: str, voice, instructions: str | None,
                           attempt: int, purpose: str, kw: dict | None = None) -> None:
        """Download one streamed request into `clip`, recording it as a usage row when it ends."""
        started = time.monotonic()
        first: float | None = None
        outcome = "error"
        served = self._served()
        stream = self.tts.stream(text, voice, instructions, **(kw or {}), **served)
        try:
            while True:
                try:
                    async with asyncio.timeout(None if first is None else _STREAM_GAP_SECONDS):
                        block = await anext(stream)
                except StopAsyncIteration:
                    outcome = "ok"
                    break
                except TimeoutError:
                    outcome = "broke_off"
                    log.warning("TTS stream stalled mid-clip after %.1fs of audio: %s", clip.seconds, text)
                    break
                if first is None:
                    first = time.monotonic() - started
                    if served:
                        clip.provider = served["served"].get("provider")
                clip.push(block)
        except asyncio.CancelledError:
            outcome = "cut" if first is not None else "unanswered"
            raise
        except Exception as e:
            log.warning("TTS request failed (%s: %s): %s", type(e).__name__, e, text)
        finally:
            clip.finish(outcome == "ok")
            await stream.aclose()
            if clip.parts:
                self.audio_stats["synth_clips"] += 1
                self.audio_stats["synth_chars"] += len(text)
                self.audio_stats["synth_seconds"] += clip.seconds
            self._record_tts(purpose, attempt, len(text), outcome, started, first, clip.seconds,
                             **served.get("served", {}))

    async def prepare_exchange(self, lines: list[Line]) -> tuple[list[Line], list[Audio | None]]:
        """Voice a multi-line exchange ahead of time (a wrap, the closer): in parallel on a network
        voice, in order on a local one. It's cut at the first line that couldn't be voiced, since a
        reply to a line nobody hears makes no sense; empty when the first line failed."""
        if self.muted:
            return [], []
        if getattr(self.tts, "concurrent", False):
            results = await asyncio.gather(*(self._synthesize(l) for l in lines))
        else:
            results = [await self._synthesize(l) for l in lines]
        kept: list[Audio | None] = []
        for line, (ok, audio) in zip(lines, results):
            if not ok:
                log.info("TTS gave up preparing %r; cut the exchange to %s of %s lines", line.text, len(kept), len(lines))
                break
            kept.append(audio)
        return lines[:len(kept)], kept

    async def prepare(self, line: Line) -> Audio | None:
        """Voices a line now to play later (mid-flight calls are voiced before the swing)."""
        if self.muted:
            return None
        ok, audio = await self._synthesize(line)
        if not ok:
            log.info("TTS gave up preparing: %s", line.text)
        return audio

    def say_prepared(self, line: Line, audio: Audio | None, deadline: float | None = None) -> None:
        """Cuts off whatever is playing and plays already-voiced audio straight away, unless it
        can't start by `deadline` (a time.monotonic())."""
        if self.muted:
            self._unheard([line])
            return
        self.interrupt()
        queue_line(line)
        self._audio_q.put_nowait((self._generation, line, audio, deadline, None, None))
        self._pending += 1

    def say_prepared_sequence(self, items: list[tuple[Line, Audio | None]], banter: bool = False,
                              hold: bool = False) -> None:
        """Play several already-voiced lines in order. Cuts off whatever's playing once, then feeds
        the clips to the play loop one at a time (the audio queue holds only one, so a background task
        awaits each put, like the synth loop does). A later interrupt supersedes the rest of the
        sequence. Looping say_prepared instead would interrupt between every line and drop all but the
        last, so the whole exchange has to go through here."""
        if self.muted:
            self._unheard([line for line, _ in items])
        if not items or self.muted:
            return
        self.interrupt()
        gen = self._generation
        self._sequencing = gen
        if banter:
            self._banter_gen, self._banter_lines = gen, {id(line) for line, _ in items}
            self._banter_hold = hold
        for line, _ in items:
            queue_line(line)
        self._pending += len(items)

        sent = 0

        async def feed() -> None:
            nonlocal sent
            try:
                for line, audio in items:
                    if gen != self._generation:   # a newer interrupt superseded this sequence
                        return
                    await self._audio_q.put((gen, line, audio, None, None, None))
                    sent += 1
            finally:
                # Release the synth loop, but only if we still own it (a newer sequence that took over
                # owns the token now and will clear it itself). A plain interrupt bumps the generation
                # without touching the token, so this still clears and the booth doesn't go silent.
                if self._sequencing == gen:
                    self._sequencing = None

        def fed(t: asyncio.Task) -> None:
            # The rest never reach the play loop (superseded, or shut down: even before feed() ran).
            if rest := [line for line, _ in items[sent:]]:
                self._pending -= len(rest)
                self._unheard(rest)
            if self._sequencing == gen:
                self._sequencing = None
            t.cancelled() or t.exception()

        task = asyncio.create_task(feed())
        task.add_done_callback(fed)

    def interrupt(self) -> None:
        """Cut off what's playing and discard everything queued or mid-synthesis."""
        self._generation += 1
        dropped = self._text_q.qsize() + self._audio_q.qsize()
        self._drain(self._text_q)
        self._drain(self._audio_q)
        cut = bool(self._playing and not self._playing.done())
        if dropped or cut:
            log.info("Interrupted: %s cut off, %s queued lines dropped", "a line" if cut else "nothing", dropped)
        if self._playing and not self._playing.done():
            self._stop()
            self._playing.cancel()
        if self._gap and not self._gap.done():
            self._gap.cancel()
        self._last_end = None   # what cuts in starts at once, not after a conversational pause
        if self._synth_task and not self._synth_task.done():
            self._synth_task.cancel()

    def banter_airing(self) -> bool:
        """An aside is still on air (or queued to finish), and nothing has cut it off."""
        return self._banter_gen == self._generation and bool(self._banter_lines)

    def banter_held(self) -> bool:
        """The aside on air is one the engine lets no shot cut off."""
        return self._banter_hold and self.banter_airing()

    async def wait_banter(self, limit: float) -> bool:
        """Wait (up to `limit`) for the aside to finish. False if something else cut it off and took
        the air (a hole wrap, a big moment), so what waited is now old news."""
        deadline = time.monotonic() + limit
        while self.banter_airing() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        return self._banter_gen == self._generation

    def drop_queued(self) -> None:
        """Drop every line not yet on air (queued, mid-synthesis, or the rest of a prepared exchange)
        and let the one playing finish: a new shot was hit, so the last one's calls are old news. An
        aside on air is kept whole."""
        if self.banter_airing():
            log.info("New shot: the aside on air plays on")
            return
        dropped = self._text_q.qsize() + self._audio_q.qsize()
        self._generation += 1
        self._drain(self._text_q)
        self._drain(self._audio_q)
        if self._synth_task and not self._synth_task.done():
            self._synth_task.cancel()
            dropped += 1
        if self._gap and not self._gap.done():
            self._gap.cancel()
        if dropped:
            log.info("New shot: dropped %s lines still waiting to air", dropped)

    def exchange_mark(self) -> int:
        """The last say() call so far: drop_since(mark) later drops what was queued after it."""
        return self._exchange

    def drop_since(self, mark: int) -> None:
        """Drop the lines queued by say() after `mark` (from exchange_mark) that aren't on air yet,
        keeping anything queued before it and anything queued later. The round was quit on a new
        hole's tee: its intro would talk up a hole nobody plays, but the last hole's wrap still airs."""
        if mark >= self._exchange:
            return
        self._dropped_exchanges = range(mark + 1, self._exchange + 1)
        if self._synth_task and not self._synth_task.done() and self._synth_exchange in self._dropped_exchanges:
            self._synth_task.cancel()
        log.info("Dropping lines queued since exchange %s (%s calls)", mark, len(self._dropped_exchanges))

    def _drain(self, q: asyncio.Queue) -> None:
        while not q.empty():
            item = q.get_nowait()
            if isinstance(item, _Queued):
                _discard(item)
                self._unheard([item.line])
            elif isinstance(item, tuple):
                if isinstance(item[2], StreamedAudio):
                    item[2].cancel()
                self._unheard([item[1]])
            self._pending -= 1

    def is_idle(self) -> bool:
        return self._pending == 0

    @property
    def generation(self) -> int:
        """Goes up each time the booth is cut off (an interrupt, going off air or muted, a new swing)."""
        return self._generation

    async def run(self) -> None:
        await asyncio.gather(self._synth_loop(), self._play_loop())

    async def _synth_loop(self) -> None:
        """Hands voiced lines to the play loop in queue order, waiting on each line's synth in turn."""
        while True:
            item = await self._text_q.get()
            if item.gen != self._generation or item.exchange == self._lost_exchange \
                    or item.exchange in self._dropped_exchanges:
                _discard(item)
                self._banter_lines.discard(id(item.line))
                self._unheard([item.line])
                self._pending -= 1
                continue
            if item.task is None:
                self._start_synth(item)
            self._synth_task, self._synth_exchange = item.task, item.exchange
            try:
                ok, audio = await item.task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    self._unheard([item.line])   # (shut down: it'll never play)
                    self._pending -= 1
                    raise
                ok, audio = False, None  # interrupt() superseded it mid-synthesis
            finally:
                self._synth_task = self._synth_exchange = None
            if item.exchange in self._dropped_exchanges:   # drop_since() while it was being voiced
                if isinstance(audio, StreamedAudio):
                    audio.cancel()
                self._banter_lines.discard(id(item.line))
                self._unheard([item.line])
                self._pending -= 1
                continue
            late = ok and item.deadline is not None and time.monotonic() > item.deadline
            if not ok or late:
                if isinstance(audio, StreamedAudio):
                    audio.cancel()
                if item.gen == self._generation:
                    if late:
                        log.info("Dropped a line voiced %.1fs past its deadline: %s",
                                 time.monotonic() - item.deadline, item.line.text)
                    else:
                        log.info("Dropped a line its voice wasn't ready for in time: %s", item.line.text)
                    self._record({"kind": "line", "outcome": "dropped", "reason": "late" if late else "no_voice",
                                  "chars": len(item.line.text)})
                    self._lost_exchange = item.exchange  # its replies go too
                self._banter_lines.discard(id(item.line))
                self._unheard([item.line])
                self._pending -= 1
                continue
            try:
                # A canned line (the closer, say) comes in at once, so it waits out a prepared exchange.
                while item.gen == self._generation and self._sequencing is not None \
                        and getattr(item.line, "_canned", False):
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:   # (shut down)
                self._unheard([item.line])
                self._pending -= 1
                raise
            if item.gen != self._generation or self._sequencing is not None:
                # Interrupted while synthesizing, or a prepared wrap/closer is airing and this ordinary
                # line would splice into the middle of it; drop it rather than compete for the queue.
                if isinstance(audio, StreamedAudio):
                    audio.cancel()
                self._banter_lines.discard(id(item.line))
                self._unheard([item.line])
                self._pending -= 1
                continue
            try:
                await self._audio_q.put((item.gen, item.line, audio, item.deadline, item.queued, item.exchange))
            except asyncio.CancelledError:   # (shut down before the play loop took it)
                if isinstance(audio, StreamedAudio):
                    audio.cancel()
                self._unheard([item.line])
                self._pending -= 1
                raise

    async def _pause_before(self, line: Line) -> None:
        """Leaves a beat between consecutive lines, longer when the other commentator takes over, so
        an exchange doesn't sound rapid-fire (streamed clips have almost no trailing silence). Only
        tops up the silence since the last line ended; a line after a longer silence starts at once."""
        if self._last_end is None:
            return
        tts = self.cfg.tts
        gap = tts.turn_gap_seconds if line.speaker != self._last_speaker else tts.line_gap_seconds
        remaining = gap - (time.monotonic() - self._last_end)
        if remaining <= 0:
            return
        self._gap = asyncio.create_task(asyncio.sleep(remaining))
        try:
            await self._gap
        except asyncio.CancelledError:
            # interrupt() cut the pause short; only a shutdown of this loop should propagate.
            if asyncio.current_task().cancelling():
                raise
        finally:
            self._gap = None

    async def _play_loop(self) -> None:
        while True:
            gen, line, audio, deadline, queued, exchange = await self._audio_q.get()
            if self.cfg.tts.provider == "console":
                audio = None   # (--console prints every line: a pack's recorded clips too)
            streamed = isinstance(audio, StreamedAudio)
            try:
                if gen != self._generation or exchange in self._dropped_exchanges:
                    continue
                await self._pause_before(line)
                if gen != self._generation or exchange in self._dropped_exchanges:
                    continue
                if deadline is not None and time.monotonic() > deadline:
                    log.info("Dropped a line that missed its moment by %.1fs: %s",
                             time.monotonic() - deadline, line.text)
                    self._record({"kind": "line", "outcome": "dropped", "reason": "missed",
                                  "chars": len(line.text)})
                    continue
                if (voiced_by := getattr(audio, "provider", None)) and voiced_by != self.provider:
                    # Voiced ahead before the voice provider changed: the other voice would cut in.
                    log.info("Dropped a line voiced by %s now that the voice is %s: %s",
                             voiced_by, self.provider, line.text)
                    self._record({"kind": "line", "outcome": "dropped", "reason": "voice",
                                  "chars": len(line.text)})
                    continue
                name = self.cfg.personas[line.speaker].name if line.speaker in self.cfg.personas else line.speaker
                print(f"  [{name}] {line.text}", flush=True)
                log.info("Speaking [%s]: %s", name, line.text)
                wait = time.monotonic() - queued if queued is not None else None
                if wait is not None and wait > _SLOW_LINE_SECONDS:
                    log.info("Line started %.1fs after it was queued: %s", wait, line.text)
                began = time.time()
                if audio is not None:
                    if not streamed:   # a streamed clip is counted once it has finished playing
                        self._count_spoken(line.text, audio)
                    self._playing = asyncio.create_task(self._play(audio))
                elif self.cfg.tts.console_simulate_duration:
                    self._playing = asyncio.create_task(asyncio.sleep(len(line.text.split()) / WORDS_PER_SECOND))
                else:
                    self._aired(line, began, 0.0)   # console only: printed is said
                    settle_line(line, True, log)
                    continue
                cut = False
                try:
                    await self._playing
                except asyncio.CancelledError:
                    # interrupt() cancelled the line; only a shutdown of this loop should propagate.
                    if asyncio.current_task().cancelling():
                        raise
                    cut = True
                except Exception:
                    log.exception("Audio playback failed")
                    cut = True
                played = time.time() - began   # (before the air time's logged: that write isn't playback)
                self._aired(line, began, played)
                # Heard: the caller's hooks for "this was actually said". A line cut off counts only if
                # most of it went out (the call in "I'm calling it in" is gone with its last words).
                # A stream that broke off mid-line (finish(False)) returns normally, but wasn't all said.
                cut = cut or (streamed and not audio.ok)
                settle_line(line, not cut or _heard_enough(line, audio, played), log)
                if gen == self._generation:
                    self._last_end, self._last_speaker = time.monotonic(), line.speaker
                if streamed:
                    self._count_spoken(line.text, audio)
                if audio is not None:
                    self._record({"kind": "line", "outcome": "aired",
                                  "source": "pack" if getattr(audio, "_pack", False)
                                  else "live" if queued is not None else "prepared",
                                  "streamed": streamed, "chars": len(line.text),
                                  "wait_s": round(wait, 3) if wait is not None else None,
                                  "audio_s": round(_aired_seconds(audio), 2)})
            finally:
                if streamed:
                    audio.cancel()   # an interrupted clip stops downloading
                self._banter_lines.discard(id(line))
                self._unheard([line])   # (no-op once settled as heard)
                self._pending -= 1
