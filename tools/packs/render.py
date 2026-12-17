"""Voice a pack's lines with Chatterbox, checking every clip: Whisper must hear the script, and the audio must
not be empty, clipped, stalled or rushed. A failed take is re-rolled with a new seed, up to --attempts.

    python render.py WORK [--workers 2] [--whisper-device cuda]   # render (resumes where it stopped)
    python render.py WORK status                                  # progress, without loading any model

WORK holds text/<cell>.json (from write_text), voices.json and the reference clips it names, e.g.

    {"pbp":   {"ref": "refs/nigel.wav", "exaggeration": 0.4},
     "color": {"ref": "refs/duke.wav",  "exaggeration": 0.7},
     "cfg_weight": 0.5, "temperature": 0.8}

Each line becomes audio/<cell>/<hash of speaker and words>.wav plus a .json marker (status ok or failed, the take's
transcript and scores). A line whose marker matches its text and voice settings is skipped, so a stopped run
resumes; a line whose text or voice changed is rendered again. Every file is written whole or not at all, so
closing the window or Ctrl+C at any moment is safe. To stop gracefully, create WORK/STOP: running lines
finish, nothing new starts, and the run removes STOP as it exits. --retry-failed gives failed lines another set of attempts.

Speech tokens come from fast_t3.py's decode loop rather than chatterbox's own: the same sampling, giving the same
take for the same seed, just quicker, so ENGINE (and every finished line) stands.

Needs only the TTS environment (torch, chatterbox-tts, transformers, librosa, soundfile), plus qa.py, matrix.py and
fast_t3.py beside this file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from matrix import KINDS, cells  # noqa: E402
from qa import AUDIO_QA, audio_problem, cell_problem, line_problem, says, tidy, trim  # noqa: E402

ENGINE = "chatterbox-1"


@dataclass(frozen=True)
class Job:
    key: str        # "<cell file>/<hash of speaker and words>", the clip's path under audio/ without the suffix
    kind: str
    item: int       # position in the cell, for render order only: the key doesn't move if items do
    line: int
    speaker: str
    text: str       # the voiced form: what is said


def settings(work: Path) -> dict[str, str]:
    """Per speaker, a hash of everything that shapes its audio; a change re-renders that speaker's lines."""
    v = json.loads((work / "voices.json").read_text(encoding="utf-8"))
    out = {}
    for spk in ("pbp", "color"):
        ref = hashlib.sha256((work / v[spk]["ref"]).read_bytes()).hexdigest()[:16]
        blob = json.dumps([ENGINE, ref, v[spk], v.get("cfg_weight"), v.get("temperature")], sort_keys=True)
        out[spk] = hashlib.sha256(blob.encode()).hexdigest()[:16]
    return out


def texts(work: Path) -> dict[str, dict]:
    return {f.stem: json.loads(f.read_text(encoding="utf-8")) for f in sorted((work / "text").glob("*.json"))}


def stale(text: dict[str, dict]) -> list[str]:
    """Text files for a cell the matrix no longer has, or written for an older version of it: not voiced or
    packed until the writer redoes them."""
    now = {c.file: c.digest() for c in cells()}
    return sorted(stem for stem, d in text.items() if now.get(stem) is None or d.get("digest") != now[stem])


def jobs(work: Path, text: dict[str, dict] | None = None) -> list[Job]:
    """Every line in the pack, in render order: the line types users need first, then a few items of every
    cell before more of any one, so a part-finished pack already has variety everywhere. `text` is a
    snapshot from texts(), for a caller that must see the same revision of each file throughout."""
    text = texts(work) if text is None else text
    old = set(stale(text))
    meta = {c.file: c for c in cells()}
    out = []
    for stem, d in text.items():
        if stem in old:
            continue
        c = meta[stem]
        for i, item in enumerate(d["items"]):
            # A rule tightened since the text was written drops the whole exchange here too, not only in the
            # writer, so a render or build resumed without rewriting never voices or packs it.
            if any(line_problem(x["text"], x["voiced"], c.slots, c.max_words) or cell_problem(c.id, x["text"], x["voiced"])
                   for x in item):
                continue
            for j, line in enumerate(item):
                # A clip is its speaker and words: editing or dropping another line or item never orphans it.
                h = hashlib.sha256(f'{line["speaker"]}|{tidy(line["voiced"])}'.encode()).hexdigest()[:12]
                out.append(Job(f"{stem}/{h}", d["kind"], i, j, line["speaker"], tidy(line["voiced"])))
    rank = {k: n for n, k in enumerate(KINDS)}
    return sorted(out, key=lambda j: (rank.get(j.kind, len(rank)), j.item, j.key.split("/")[0], j.line))


def marker(work: Path, job: Job) -> dict | None:
    try:
        return json.loads((work / "audio" / f"{job.key}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def current(work: Path, job: Job, sets: dict[str, str]) -> dict | None:
    """The line's marker if it is for this text and voice and its audio is there, else None."""
    m = marker(work, job)
    if not m or m.get("text") != job.text or m.get("settings") != sets[job.speaker]:
        return None
    if not (work / "audio" / f"{job.key}.wav").exists():
        # A line whose every take raised has no audio by design; any other missing WAV means render it again.
        return m if m.get("status") == "failed" and (m.get("best") or {}).get("problem", "").startswith("error") \
            else None
    # Re-judge the saved take under today's transcript rules: tightening them re-renders only the passes they
    # now fail, and relaxing them accepts a take that failed only on the words, without a re-render.
    best = m.get("best") or {}
    heard_ok = says(job.text, best.get("heard", ""))[0]
    problem = best.get("problem") or ""
    if m.get("status") == "ok" and not heard_ok:
        return None
    if m.get("status") == "failed" and heard_ok and problem.startswith("heard "):
        m = {**m, "status": "ok"}
    elif m.get("status") == "failed" and heard_ok and problem and not problem.startswith(("heard ", "error")):
        # failed on the audio checks alone: passes if they now accept the saved take (unreadable: render it again)
        import soundfile as sf
        try:
            audio, sr = sf.read(work / "audio" / f"{job.key}.wav", dtype="float32")
        except (OSError, RuntimeError):
            return None
        if audio_problem(audio, sr, job.text) is None:
            return {**m, "status": "ok"}
    if m.get("status") == "ok" and m.get("audio_qa") != AUDIO_QA:   # judged by an older version of the audio checks
        import soundfile as sf
        audio, sr = sf.read(work / "audio" / f"{job.key}.wav", dtype="float32")
        if audio_problem(audio, sr, job.text):
            return None
    return m


def pending(work: Path, todo: list[Job], sets: dict[str, str], retry_failed: bool = False) -> list[Job]:
    def done(job: Job) -> bool:
        m = current(work, job, sets)
        return bool(m) and (m.get("status") == "ok" or (m.get("status") == "failed" and not retry_failed))
    # One render per clip: a line two items share must not be voiced again over the first one's good take.
    first: dict[str, Job] = {}
    for j in todo:
        first.setdefault(j.key, j)
    return [j for j in first.values() if not done(j)]


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ---- worker process: one Chatterbox and one Whisper each ----

_W: dict = {}


def _init(work: str, whisper_device: str) -> None:
    import torch
    from chatterbox.tts import ChatterboxTTS
    from fast_t3 import FastT3
    from transformers import pipeline

    w = Path(work)
    voices = json.loads((w / "voices.json").read_text(encoding="utf-8"))
    tts = ChatterboxTTS.from_pretrained(device="cuda" if torch.cuda.is_available() else "cpu")
    FastT3(tts.t3).install()
    conds = {}
    for spk in ("pbp", "color"):
        tts.prepare_conditionals(str(w / voices[spk]["ref"]), exaggeration=voices[spk]["exaggeration"])
        conds[spk] = tts.conds
    asr = pipeline("automatic-speech-recognition", model="openai/whisper-small.en", device=whisper_device,
                   torch_dtype=torch.float16 if whisper_device.startswith("cuda") else torch.float32)
    _W.update(work=w, voices=voices, tts=tts, conds=conds, asr=asr, torch=torch)


def _take(job: Job, attempt: int):
    import librosa
    import numpy as np

    torch, tts, v = _W["torch"], _W["tts"], _W["voices"]
    seed = int(hashlib.sha256(f"{job.key}|{job.text}|{attempt}".encode()).hexdigest()[:8], 16)
    torch.manual_seed(seed)
    tts.conds = _W["conds"][job.speaker]
    wav = tts.generate(job.text, exaggeration=v[job.speaker]["exaggeration"], cfg_weight=v.get("cfg_weight", 0.5),
                       temperature=v.get("temperature", 0.8))
    audio = trim(wav.squeeze(0).cpu().numpy().astype(np.float32), tts.sr)
    problem = audio_problem(audio, tts.sr, job.text)
    heard = ""
    ok, errs, sim = False, -1, 0.0
    if problem is None or not problem.startswith(("empty", "clipped")):
        a16 = librosa.resample(audio, orig_sr=tts.sr, target_sr=16000)
        heard = _W["asr"]({"raw": a16, "sampling_rate": 16000})["text"].strip()
        ok, errs, sim = says(job.text, heard)
        if not ok and problem is None:
            problem = f"heard {errs} word errors"
    return audio, tts.sr, {"seed": seed, "problem": problem, "heard": heard, "word_errors": errs,
                           "similarity": sim}


def _render(job: Job, sets: str, attempts: int) -> tuple[str, str, int]:
    import io

    import soundfile as sf

    w = _W["work"]
    if (w / "STOP").exists():
        return job.key, "skipped", 0
    # A retry carries on from the seeds already tried rather than replaying them.
    old = marker(w, job)
    first = old.get("next_attempt", 0) if old and old.get("text") == job.text and old.get("settings") == sets else 0
    best = None
    tries = []
    for attempt in range(first, first + attempts):
        try:
            audio, sr, info = _take(job, attempt)
        except Exception as e:  # noqa: BLE001 - one bad take; the next seed may well render
            oom = getattr(_W.get("torch"), "OutOfMemoryError", MemoryError)
            if isinstance(e, (MemoryError, oom)) or "CUDA" in str(e) or "allocate" in str(e).lower():
                raise   # the machine, not the line: stop the run rather than fail every line after it
            tries.append({"attempt": attempt, "problem": f"error: {type(e).__name__}: {str(e)[:200]}"})
            continue
        tries.append(info)
        if best is None or (info["problem"] is None, info["similarity"]) > (best[2]["problem"] is None,
                                                                            best[2]["similarity"]):
            best = (audio, sr, info)
        if info["problem"] is None:
            break
    if best is None:   # every take raised: a failed line with no audio, retried with new seeds by --retry-failed
        (w / "audio" / f"{job.key}.json").unlink(missing_ok=True)
        (w / "audio" / f"{job.key}.wav").unlink(missing_ok=True)
        mark = {"text": job.text, "speaker": job.speaker, "settings": sets, "audio_qa": AUDIO_QA,
                "status": "failed", "attempts": len(tries), "next_attempt": first + len(tries), "best": tries[-1],
                "tries": tries}
        write_atomic(w / "audio" / f"{job.key}.json", json.dumps(mark, indent=1).encode())
        return job.key, "failed", len(tries)
    audio, sr, info = best
    buf = io.BytesIO()
    sf.write(buf, audio, sr, format="WAV", subtype="PCM_16")
    # Drop the old marker first: stopped between the two writes, the line must read as pending, not ok.
    (w / "audio" / f"{job.key}.json").unlink(missing_ok=True)
    write_atomic(w / "audio" / f"{job.key}.wav", buf.getvalue())
    status = "ok" if info["problem"] is None else "failed"
    mark = {"text": job.text, "speaker": job.speaker, "settings": sets, "audio_qa": AUDIO_QA, "status": status,
            "attempts": len(tries),
            "next_attempt": first + len(tries),
            "seconds": round(len(audio) / sr, 2), "best": info, "tries": tries}
    write_atomic(w / "audio" / f"{job.key}.json", json.dumps(mark, indent=1).encode())
    return job.key, status, len(tries)


# ---- driver ----

def status(work: Path) -> dict:
    todo = jobs(work)
    sets = settings(work)
    by: dict[str, Counter] = {}
    for j in todo:
        m = current(work, j, sets)
        by.setdefault(j.kind, Counter())[m["status"] if m else "pending"] += 1
    total = Counter()
    for c in by.values():
        total.update(c)
    return {"total": dict(total), **{k: dict(c) for k, c in by.items()}}


def run(work: Path, workers: int, whisper_device: str, attempts: int, retry_failed: bool) -> None:
    import multiprocessing as mp
    from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait

    if attempts < 1 or workers < 1:
        raise SystemExit("--attempts and --workers must be at least 1")
    sets = settings(work)
    text = texts(work)
    todo = pending(work, jobs(work, text), sets, retry_failed)
    log = open(work / "render.log", "a", encoding="utf-8")

    def say(msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        log.write(line + "\n")
        log.flush()

    if old := stale(text):
        say(f"skipping {len(old)} stale text files (rewrite them first): {', '.join(old)}")
    say(f"{len(todo)} lines to render with {workers} workers")
    if not todo:
        return
    stop = work / "STOP"
    ctx = mp.get_context("spawn")
    done = Counter()
    t0 = time.time()
    # Unlike Pool, this raises BrokenProcessPool if a worker dies or can't load its models, instead of hanging.
    with ProcessPoolExecutor(workers, mp_context=ctx, initializer=_init,
                             initargs=(str(work), whisper_device)) as pool:
        queue = iter(todo)
        live = set()
        while True:
            while len(live) < workers * 2 and not stop.exists():
                job = next(queue, None)
                if job is None:
                    break
                live.add(pool.submit(_render, job, sets[job.speaker], attempts))
            if not live:
                break
            finished, live = wait(live, timeout=1, return_when=FIRST_COMPLETED)
            for r in finished:
                key, st, n = r.result()
                if st == "skipped":
                    continue
                done[st] += 1
                total = sum(done.values())
                rate = total / (time.time() - t0)
                eta = (len(todo) - total) / rate / 3600 if rate else 0
                say(f"{st:6} {key} ({n} take{'s' if n > 1 else ''})  {total}/{len(todo)}  "
                    f"failed {done['failed']}  {rate * 60:.1f}/min  eta {eta:.1f}h")
    if stop.exists():
        stop.unlink()   # consumed, so rerunning the same command resumes
        say("stopped (STOP file); rerun to resume")
    else:
        say("finished")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("command", nargs="?", default="render", choices=("render", "status"))
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--whisper-device", default="cuda")
    ap.add_argument("--attempts", type=int, default=4, choices=range(1, 21), metavar="1-20")
    ap.add_argument("--retry-failed", action="store_true")
    a = ap.parse_args()
    if a.command == "status":
        print(json.dumps(status(a.work), indent=1))
    else:
        run(a.work, a.workers, a.whisper_device, a.attempts, a.retry_failed)


if __name__ == "__main__":
    main()
