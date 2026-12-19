"""The canned-pack tools: line and audio checks, the writer's item cleaning, and render resume/build."""
import asyncio
import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "packs"))

import qa  # noqa: E402
import render  # noqa: E402
from tools.packs.copilot_llm import Reply, extract_json  # noqa: E402
from tools.packs.matrix import Cell, cells  # noqa: E402
from tools.packs.write_text import clean, fill, load, save  # noqa: E402

PUTT = Cell("putt/long/birdie/holed", "putt", "brief", ("pbp",), slots=("name", "feet"))
SHOT = Cell("shot/tee/penalty", "shot", "brief", ("pbp", "color"), min_lines=2)


def test_says_forgives_number_spelling_and_a_slip_but_not_a_wrong_line():
    assert qa.says("Holed from forty feet, the twenty-first birdie.", "Holed from 40 feet, the 21st birdie.")[0]
    assert qa.says("That had no business going in at all.", "That had no business going in at all")[0]
    assert not qa.says("That had no business going in at all.", "The weather is lovely this evening.")[0]
    assert not qa.says("Birdie!", "Bogey!")[0] and not qa.says("Birdie!", "")[0] and qa.says("Birdie!", "Birdie.")[0]
    assert not qa.says("Unplayable!", "Unpayable!")[0] and not qa.says("For birdie.", "For bogey.")[0]
    assert not qa.says("That looks playable!", "That looks unplayable!")[0]
    assert not qa.says("That putt is not going in.", "That putt is going in.")[0]
    assert not qa.says("That one breaks left, softly.", "That one breaks right, softly.")[0]
    assert qa.says("That putt isn't going in today.", "That putt is not going in today.")[0]
    # the recogniser's spellings of a call word it heard right, all confirmed by ear on George's takes
    assert qa.says("Steady golf. Par is the result, and there's not much more to say.",
                   "Steady golf. Power is the result, and there's not much more to say.")[0]
    assert qa.says("Rolling, rolling, and it drops! Holed from a long way out.",
                   "Rolling, rolling, and it drops. Hold from a long way out.")[0]
    assert qa.says("Par was there for the taking, and the hole spat it out.",
                   "Parr was there for the taking and the holes spat it out.")[0]
    assert not qa.says("Par is the result, and that is all.", "Bogey is the result, and that is all.")[0]
    assert not qa.says("Pure power.", "Pure par.")[0]
    assert not qa.says("That is pure power off the tee today.", "That is pure par off the tee today.")[0]
    assert not qa.says("Par. That swing had enough speed to carry the trees today.",
                       "That swing had enough power to carry the trees today.")[0]
    assert not qa.says("Par. Strength off the tee saved the day.", "Power off the tee saved the day.")[0]
    assert qa.says("Birdie! Birdie!", "Birdy! Birdie!")[0]
    assert not qa.says("It started left but came back right toward the cup.",
                       "It started right but came back left toward the cup.")[0]
    assert qa.says("Cannot miss.", "Can not miss.")[0] and qa.says("It didn't drop.", "It did not drop.")[0]
    assert not qa.says("It didn't drop.", "It didn't stop.")[0]


def test_says_forgives_the_british_voices_accent_spellings_and_word_breaks_but_not_a_changed_call():
    # heard on the canned packs' failed takes, each fine by ear
    assert qa.says("Opening hole, par three, and the honest truth about everyone's swing.",
                   "Opening hole, part three, and the honest truth about everyone's swing.")[0]
    assert qa.says("Green missed, autumn found. Wonderful.", "Green mist, autumn found. Wonderful.")[0]
    assert qa.says("Woefully underhit. The hole wasn't moving, I promise.",
                   "woefully under hit. The hole wasn't moving, I promise.")[0]
    assert qa.says("Short-ish. Good-ish. Let's call it decent.", "Shortish. Goodish. Let's call it decent.")[0]
    assert qa.says("That should be holed from there, no question.", "That should behold from there, no question.")[0]
    assert qa.says("A tap-in for par, and on we go.", "A tapping for pa, and on we go.")[0]
    assert qa.says("Nobody will be apologising for it either. Right on the number.",
                   "Nobody will be apologizing for it either. Write on the number.")[0]
    assert qa.says("Lacklustre. Lifeless. Short.", "lackluster, lifeless, short.")[0]
    assert qa.says("Then there's gonna be a whole lotta learning today.",
                   "Then there's going to be a whole lot of learning today.")[0]
    assert qa.says("Ninety per cent of a golf shot, that.", "90% of a golf shot that.")[0]
    assert qa.says("Badly mishit, and well wide.", "badly miss hit and well wide.")[0]
    assert qa.says("Should've putted it, frankly.", "Should have putted it, frankly.")[0]
    assert qa.says("They wouldn't miss.", "They would not miss.")[0] and qa.says("I won't look.", "I will not look.")[0]
    assert qa.says("Hmm. Tricky.", "Mmm, tricky.")[0]
    # nor a putt for a score, a changed count or a dropped "hardly"
    assert not qa.says("That's a birdie putt.", "That is a birdie.")[0]
    assert not qa.says("That's the first birdie.", "That is the third birdie.")[0]
    assert not qa.says("That's twenty-one putts.", "That is twenty putts.")[0]
    assert not qa.says("That's one under par.", "That is under par.")[0]
    assert not qa.says("That's hardly a gimme.", "That is a gimme.")[0]
    assert not qa.says("That's a hole in one.", "That is a hole in.")[0]
    assert not qa.says("That's just plain unlucky.", "That is just plain lucky.")[0]
    assert not qa.says("That ball is unplayable.", "That ball is unlucky.")[0]
    assert not qa.says("Right into the rocks", "Write into the leaves")[0]
    assert not qa.says("It is nowhere.", "It is now here.")[0]
    assert not qa.says("That is ten percent uphill.", "That is 10% downhill.")[0]
    assert not qa.says("That is ten per cent uphill.", "That is ten percent downhill.")[0]
    # forgiving more never fails a take that passed: a slurred "I'm" spelt out would be a word more to miss
    assert qa.says("I'm told that was meant to land on the green.", "Untold that was meant to land on the green.")[0] and qa.says("Mayday.", "May Day.")[0]
    # still wrong: a dropped sentence, a changed call, or a joined span that slips in a call word
    assert not qa.says("Someone has to christen the round. Par four, first hole.",
                       "Someone has to christen the round.")[0]
    assert not qa.says("Knocked in for bogey.", "Not in for bogey.")[0]
    assert not qa.says("Got away with one there. In it falls.", "Got away with one there, and it falls.")[0]
    assert not qa.says("That one breaks left, softly.", "That one breaks right, softly.")[0]
    assert not qa.says("A tidy save there.", "A tidy save not there.")[0]
    assert not qa.says("Par.", "Spa.")[0]
    assert not qa.says("No birdies today.", "Birdie today.")[0] and not qa.says("Beautiful. In!", "Beautifully!")[0]
    assert not qa.says("That is just par.", "That is just past.")[0]
    assert not qa.says("In. Incredible!", "Incredibly!")[0]
    assert not qa.says("That's a par five.", "That's a part four.")[0]
    assert not qa.says("That is not in.", "That's now in.")[0]
    assert not qa.says("It is unplayable.", "It is now playable.")[0]
    assert not qa.says("Unplayable!", "Play able!")[0] and not qa.says("Playable!", "Un play able!")[0]
    assert not qa.says("Just short!", "Just a shot!")[0] and not qa.says("That was short.", "That was so hot.")[0]
    assert not qa.says("Holed!", "Hot lead!")[0] and not qa.says("All in!", "Allison!")[0]
    assert not qa.says("Unbelievable!", "Unbelievably bad!")[0] and not qa.says("Fairway!", "Far away!")[0]
    assert not qa.says("That is a good looking putt.", "That is a goodlooking.")[0]
    assert not qa.says("Just missed the green.", "Just mist the fairway.")[0]
    assert not qa.says("Look at it go in!", "Look at it going!")[0] and not qa.says("Look at it going!", "Look at it go in!")[0]
    assert not qa.says("It ran on through.", "It ran on to rough.")[0]
    assert not qa.says("That was almost a birdie.", "That was a Bertie.")[0]
    assert not qa.says("Two putts for par.", "Three putts for part.")[0]
    assert not qa.says("Right into the woods.", "Write into the lake.")[0]
    assert not qa.says("Watch it roll in", "Watch it rolling")[0]
    assert not qa.says("Ten percent uphill", "Ten percent downhill")[0]
    assert not qa.says("No, it is in.", "Now it's in.")[0]
    assert not qa.says("Par four, straight away.", "Par, straightaway.")[0]
    assert not qa.says("That's in.", "That is thin.")[0] and not qa.says("That's par.", "That is parked.")[0]
    assert not qa.says("That's unlucky.", "That is lucky.")[0] and not qa.says("That is fair.", "That's unfair.")[0]


def test_audio_problem_catches_silence_clipping_stalls_and_rushing():
    sr = 24000
    speech = (0.3 * np.sin(np.linspace(0, 2000, sr * 2))).astype(np.float32)
    script = "A perfectly ordinary line of about thirty-five chars."
    assert qa.audio_problem(speech, sr, script) is None
    assert qa.audio_problem(speech[: sr // 10], sr, script) == "empty"
    assert qa.audio_problem(np.clip(speech * 10, -1, 1), sr, script) == "clipped"
    stalled = np.concatenate([speech[:sr], np.zeros(sr, np.float32), speech[:sr]])
    assert qa.audio_problem(stalled, sr, script).endswith("pause")
    assert qa.audio_problem(speech, sr, script * 3).startswith("too fast")
    # Slow only counts on a line long enough to have a pace, and the beats at its stops don't count against it.
    assert qa.audio_problem(speech[: int(sr * 0.7)], sr, "Ouch.") is None
    assert qa.audio_problem(speech[: int(sr * 2.9)], sr, "In, out, gone. Brutal.") is None
    assert qa.audio_problem(speech[: int(sr * 1.9)], sr, "Mumbled.") is None
    assert qa.audio_problem(np.tile(speech, 6)[: sr * 12], sr, "Par.").startswith("too slow")
    assert qa.audio_problem(np.tile(speech, 3), sr, "That one is a mumble.").startswith("too slow")


def test_clean_keeps_placeholders_in_text_only_and_rejects_bad_lines():
    item = clean(PUTT, {"lines": [{"speaker": "pbp", "text": "{name} holes it from {feet}.",
                                   "voiced": "Holes it from miles away."}]})
    assert item == [{"speaker": "pbp", "text": "{name} holes it from {feet}.", "voiced": "Holes it from miles away."}]
    assert clean(PUTT, {"lines": [{"speaker": "pbp", "text": "In from 40 feet.", "voiced": "x"}]}) == "digits"
    assert clean(PUTT, {"lines": [{"speaker": "pbp", "text": "{course} birdie.", "voiced": "Birdie."}]}) \
        == "placeholder course not allowed"
    assert clean(PUTT, {"lines": [{"speaker": "pbp", "text": "He holes it.", "voiced": "He holes it."}]}) \
        == "a gendered pronoun"
    assert clean(PUTT, {"lines": [{"speaker": "pbp", "text": None}]}) == "malformed"
    assert clean(PUTT, {"lines": [{"speaker": "pbp", "text": "{name} drops it from {feet}.",
                                   "voiced": "Drops it from forty feet."}]}) == "names a distance"
    assert clean(PUTT, {"lines": [{"speaker": "pbp", "text": "Twelve feet for birdie, and in.", "voiced": "x"}]}) \
        == "names a distance"
    holed_long = next(c for c in cells() if c.id == "shot/putt/holed_long")
    assert clean(holed_long, {"lines": [{"speaker": s, "text": "In from forty feet!", "voiced": "In from forty feet!"}
                                        for s in holed_long.speakers]}) == "names a distance"
    assert clean(PUTT, {"lines": [{"speaker": "pbp", "text": "{name} sinks it from twelve feet.",
                                   "voiced": "Sinks it."}]}) == "names a distance"
    assert clean(PUTT, {"lines": [{"speaker": "pbp", "text": "That three wood is perfect.", "voiced": "x"}]}) \
        == "a club or yardage"
    sand = next(c for c in cells() if c.id == "lie/approach/sand")
    assert clean(sand, {"lines": [{"speaker": "pbp", "text": "Plugged in the bunker.", "voiced": "x"}]}) \
        == "calls the sand a bunker"
    assert clean(sand, {"lines": [{"speaker": "pbp", "text": "{name} finds the sand.", "voiced": "Finds the bunker."}]}) \
        == "calls the sand a bunker"
    assert not isinstance(clean(sand, {"lines": [{"speaker": "pbp", "text": "Into the sand it goes.", "voiced": "x"}]}),
                          str)
    out = next(c for c in cells() if c.id == "shot/short/sand_out")
    assert clean(out, {"lines": [{"speaker": "pbp", "text": "Out of the trap.", "voiced": "x"},
                                 {"speaker": "color", "text": "Lovely.", "voiced": "x"}]}) == "calls the sand a bunker"
    # A blow-up hole's putt, a re-tee or a gimme chip: the line can't know the score.
    blowup = next(c for c in cells() if c.id == "putt/short/blowup/past")
    assert clean(blowup, {"lines": [{"speaker": "pbp", "text": "Slides by for triple.", "voiced": "x"}]}) \
        == "names a score"
    assert not isinstance(clean(blowup, {"lines": [{"speaker": "pbp", "text": "Slides by.", "voiced": "x"}]}), str)
    given = next(c for c in cells() if c.id == "shot/short/given")
    assert clean(given, {"lines": [{"speaker": "pbp", "text": "Stone dead for par.", "voiced": "x"},
                                   {"speaker": "color", "text": "Lovely.", "voiced": "x"}]}) == "names a score"


def test_judge_apply_drops_items_and_tags_where_the_ball_must_have_finished(tmp_path):
    from tools.packs import judge

    poor = next(c for c in cells() if c.id == "shot/short/poor")
    lie = next(c for c in cells() if c.kind == "lie")
    two = lambda a, b: [{"speaker": "pbp", "text": a, "voiced": a}, {"speaker": "color", "text": b, "voiced": b}]  # noqa: E731
    keep, drop, short = two("Ugly.", "Very."), two("Head came up.", "Again."), two("Never got there.", "Nope.")
    (tmp_path / "text").mkdir()
    (tmp_path / "judge").mkdir()
    save(tmp_path / "text" / f"{poor.file}.json", poor, [keep, drop, short])
    judge.write(tmp_path / "judge" / f"{poor.file}.json", {
        "cell": poor.id, "digest": poor.digest(), "checked": [], "flagged": {},
        "severity_checked": [judge.key(drop), judge.key(short)],
        "verdict": {judge.key(drop): "drop", judge.key(short): "short"}})
    judge.apply(tmp_path, ())
    tagged = [{**short[0], "needs": "short"}, short[1]]
    assert json.loads((tmp_path / "text" / f"{poor.file}.json").read_text())["items"] == [keep, tagged]
    assert load(tmp_path / "text" / f"{poor.file}.json", poor) == [keep, tagged]   # (clean keeps it)
    # Rejudged as a plain keep, it plays for any finish again.
    judge.write(tmp_path / "judge" / f"{poor.file}.json", {
        "cell": poor.id, "digest": poor.digest(), "checked": [], "flagged": {},
        "severity_checked": [judge.key(short)], "verdict": {}})
    judge.apply(tmp_path, ())
    assert json.loads((tmp_path / "text" / f"{poor.file}.json").read_text())["items"] == [keep, short]
    # Only a shot call is picked once the result is known: anywhere else a needs can't be met.
    line = [{"speaker": s, "text": "Short.", "voiced": "Short.", "needs": "short"} for s in lie.speakers[:1]]
    assert clean(lie, {"lines": line}) == "needs a finish the app can't check here"
    assert clean(poor, {"lines": [{**short[0], "needs": "left"}, short[1]]}) == "needs a finish the app can't check here"


def test_load_drops_saved_items_that_fail_todays_checks(tmp_path):
    path = tmp_path / "c.json"
    good = [{"speaker": "pbp", "text": "In it goes.", "voiced": "In it goes."}]
    save(path, PUTT, [good, [{"speaker": "pbp", "text": "He holes it.", "voiced": "He holes it."}]])
    assert load(path, PUTT) == [good]
    assert json.loads(path.read_text())["items"] == [good]
    # A hand-edited line saves in its cleaned form, so render sees what the writer counted.
    save(path, PUTT, [[{"speaker": "pbp", "text": "In it goes.", "voiced": "Stale words."}]])
    assert load(path, PUTT) == [good] and json.loads(path.read_text())["items"] == [good]
    for voiced in ("Sinks it from a foot away.", "Sinks it from a hundred feet."):
        assert qa.line_problem("Sinks it from {feet}.", voiced, ("feet",), 12) == "names a distance"
    assert qa.line_problem("That fairway wood delivers.", "That fairway wood delivers.", (), 12) == "a club or yardage"
    assert clean(SHOT, {"lines": [{"speaker": "color", "text": "Gone.", "voiced": "Gone."},
                                  {"speaker": "pbp", "text": "Yes.", "voiced": "Yes."}]}) == "speakers out of order"


def test_extract_json_strips_fences_and_chatter():
    assert json.loads(extract_json('Here you go:\n```json\n{"items": [1]}\n```')) == {"items": [1]}
    assert json.loads(extract_json('{"items": []} hope that helps')) == {"items": []}
    with pytest.raises(ValueError):
        extract_json("no json here")


def _pack(tmp_path: Path) -> Path:
    (tmp_path / "text").mkdir()
    (tmp_path / "refs").mkdir()
    (tmp_path / "refs" / "n.wav").write_bytes(b"nigel")
    (tmp_path / "refs" / "d.wav").write_bytes(b"duke")
    (tmp_path / "voices.json").write_text(json.dumps({"pbp": {"ref": "refs/n.wav", "exaggeration": 0.4},
                                                      "color": {"ref": "refs/d.wav", "exaggeration": 0.7}}))
    for cell, items in ((SHOT, [[("pbp", "Gone."), ("color", "Big miss.")], [("pbp", "Oh dear."), ("color", "Ouch.")]]),
                        (PUTT, [[("pbp", "In it goes.")]])):
        digest = next(c for c in cells() if c.id == cell.id).digest()
        (tmp_path / "text" / f"{cell.file}.json").write_text(json.dumps({"cell": cell.id, "kind": cell.kind,
                                                                         "digest": digest, "items": [
            [{"speaker": s, "text": t, "voiced": t} for s, t in item] for item in items]}))
    return tmp_path


def test_jobs_order_by_kind_then_item_and_resume_skips_only_current_markers(tmp_path):
    work = _pack(tmp_path)
    todo = render.jobs(work)
    assert [(j.key.split("/")[0], j.item, j.line) for j in todo] == [
        (PUTT.file, 0, 0), (SHOT.file, 0, 0), (SHOT.file, 0, 1), (SHOT.file, 1, 0), (SHOT.file, 1, 1)]
    # A clip's key is its speaker and words, so dropping an item or editing another line orphans nothing.
    shot = work / "text" / f"{SHOT.file}.json"
    d = json.loads(shot.read_text())
    shot.write_text(json.dumps({**d, "items": d["items"][1:]}))
    assert [j.key for j in render.jobs(work) if j.key.startswith(SHOT.file)] == [j.key for j in todo[3:]]
    edited = [d["items"][0][0], {**d["items"][0][1], "text": "Costly.", "voiced": "Costly."}]
    shot.write_text(json.dumps({**d, "items": [edited] + d["items"][1:]}))
    assert render.jobs(work)[1].key == todo[1].key and render.jobs(work)[2].key != todo[2].key
    # The same line in two items is one clip, voiced once.
    shot.write_text(json.dumps({**d, "items": d["items"] + [[d["items"][0][0], {**d["items"][0][1], "text": "Ouch!",
                                                                                "voiced": "Ouch!"}]]}))
    both = render.jobs(work)
    assert len(both) == 7 and len(render.pending(work, both, render.settings(work))) == 6
    # An exchange that fails today's text checks is never voiced or packed, even if it was written before them.
    bad = [{"speaker": "pbp", "text": "From forty feet, gone.", "voiced": "From forty feet, gone."},
           {"speaker": "color", "text": "Big miss.", "voiced": "Big miss."}]
    shot.write_text(json.dumps({**d, "items": [bad] + d["items"]}))
    assert [j.key for j in render.jobs(work) if j.key.startswith(SHOT.file)] == [j.key for j in todo[1:]]
    shot.write_text(json.dumps(d))
    sets = render.settings(work)

    def mark(job, status, text=None, speaker_sets=None, wav=True):
        render.write_atomic(work / "audio" / f"{job.key}.json", json.dumps(
            {"text": text or job.text, "settings": speaker_sets or sets[job.speaker], "status": status,
             "audio_qa": qa.AUDIO_QA,
             "best": {"heard": text or job.text}}).encode())
        if wav:
            render.write_atomic(work / "audio" / f"{job.key}.wav", b"RIFF")

    mark(todo[0], "ok")
    mark(todo[1], "failed")
    mark(todo[2], "ok", text="An older line.")
    mark(todo[3], "ok", speaker_sets="old-voice")
    mark(todo[4], "ok", wav=False)
    assert [j.key for j in render.pending(work, todo, sets)] == [j.key for j in todo[2:]]
    assert [j.key for j in render.pending(work, todo, sets, retry_failed=True)] == [j.key for j in todo[1:]]
    (work / "refs" / "d.wav").write_bytes(b"new duke")
    assert render.settings(work)["color"] != sets["color"] and render.settings(work)["pbp"] == sets["pbp"]
    putt = work / "text" / f"{PUTT.file}.json"
    putt.write_text(json.dumps({**json.loads(putt.read_text()), "digest": "old-brief"}))
    assert render.stale(render.texts(work)) == [PUTT.file]
    assert all(not j.key.startswith(PUTT.file) for j in render.jobs(work))


def test_render_retries_a_bad_take_then_build_packs_only_whole_items(tmp_path, monkeypatch):
    sf = pytest.importorskip("soundfile")
    import build

    work = _pack(tmp_path)
    sets = render.settings(work)
    sr = 24000
    good = (0.3 * np.sin(np.linspace(0, 900, sr))).astype(np.float32)
    takes = []

    def fake_take(job, attempt):
        takes.append((job.key, attempt))
        bad = (job.kind, job.item, job.line) == ("shot", 1, 1) or (job.item == job.line == 0 and attempt == 0)
        info = {"seed": attempt, "problem": "heard 3 word errors" if bad else None,
                "heard": "something else" if bad else job.text,
                "word_errors": 3 if bad else 0, "similarity": 0.5 if bad else 1.0}
        return good, sr, info

    monkeypatch.setattr(render, "_take", fake_take)
    monkeypatch.setitem(render._W, "work", work)
    results = [render._render(j, sets[j.speaker], 3) for j in render.jobs(work)]
    by = {(j.kind, j.item, j.line): j.key for j in render.jobs(work)}
    assert (by["putt", 0, 0], "ok", 2) in results
    assert (by["shot", 1, 1], "failed", 3) in results
    assert render.pending(work, render.jobs(work), sets) == []
    failed = next(j for j in render.jobs(work) if j.key == by["shot", 1, 1])
    # A take that failed only on the words passes once the rules accept its transcript, without a re-render.
    mpath = work / "audio" / f"{failed.key}.json"
    saved = mpath.read_text()
    m = json.loads(saved)
    mpath.write_text(json.dumps({**m, "best": {**m["best"], "heard": failed.text}}))
    assert render.current(work, failed, sets)["status"] == "ok"
    # So does one that failed only on an audio check the rules have since relaxed, re-checked from its WAV.
    mpath.write_text(json.dumps({**m, "best": {**m["best"], "heard": failed.text, "problem": "too slow (8 chars/s)"}}))
    assert render.current(work, failed, sets)["status"] == "ok"
    monkeypatch.setattr(render, "audio_problem", lambda *a: "too slow (8 chars/s)")
    assert render.current(work, failed, sets)["status"] == "failed"
    monkeypatch.setattr(render, "audio_problem", qa.audio_problem)
    wav = work / "audio" / f"{failed.key}.wav"
    wav_bytes = wav.read_bytes()
    wav.write_bytes(b"not a wav")   # unreadable: render it again rather than crash the run
    assert render.current(work, failed, sets) is None
    wav.write_bytes(wav_bytes)
    mpath.write_text(saved)
    # A pass under older audio checks is re-checked: kept if it still passes, re-rendered if not.
    good_job = next(j for j in render.jobs(work) if j.key == by["putt", 0, 0])
    gpath = work / "audio" / f"{good_job.key}.json"
    gpath.write_text(json.dumps({**json.loads(gpath.read_text()), "audio_qa": 0}))
    assert render.current(work, good_job, sets)["status"] == "ok"
    monkeypatch.setattr(render, "audio_problem", lambda *a: "a long pause")
    assert render.current(work, good_job, sets) is None
    monkeypatch.undo()
    monkeypatch.setattr(render, "_take", fake_take)
    monkeypatch.setitem(render._W, "work", work)
    takes.clear()
    assert render._render(good_job, sets[good_job.speaker], 3)[1] == "ok"
    # A take that raises costs one attempt, not the run; a line whose every take raises is failed, not stuck.
    def flaky(job, attempt):
        if job.key == good_job.key and attempt < 9:
            raise RuntimeError("index out of range")
        return fake_take(job, attempt)

    monkeypatch.setattr(render, "_take", flaky)
    assert render._render(good_job, sets[good_job.speaker], 3)[1:] == ("failed", 3)
    assert not (work / "audio" / f"{good_job.key}.wav").exists()
    assert good_job not in render.pending(work, [good_job], sets)
    assert render._render(good_job, sets[good_job.speaker], 3)[1:] == ("failed", 3)   # new seeds each time
    assert render._render(good_job, sets[good_job.speaker], 3)[1:] == ("ok", 1)        # until one renders
    monkeypatch.setattr(render, "_take", lambda job, attempt: (_ for _ in ()).throw(RuntimeError("CUDA error")))
    with pytest.raises(RuntimeError):
        render._render(good_job, sets[good_job.speaker], 3)
    monkeypatch.setattr(render, "_take", lambda job, attempt: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(MemoryError):
        render._render(good_job, sets[good_job.speaker], 3)
    monkeypatch.setattr(render, "_take", fake_take)
    takes.clear()
    render._render(failed, sets[failed.speaker], 2)
    assert takes == [(failed.key, 3), (failed.key, 4)]  # a retry tries new seeds
    (work / "STOP").write_text("")
    assert render._render(failed, sets[failed.speaker], 2) == (failed.key, "skipped", 0)
    (work / "STOP").unlink()

    out = build.build(work, tmp_path / "out", "en-test", 1, thin=2)
    assert out["zip"] == "en-test.zip" and out["types"] == ["putt", "shot"] and out["items"] == 2
    assert out["thin"] == {"putt/long/birdie/holed": 1, "shot/tee/penalty": 1} and out["stale"] == []
    assert "putt/long/birdie/lip_out" in out["missing"] and not any(m.startswith("flight/") for m in out["missing"])
    import zipfile
    with zipfile.ZipFile(tmp_path / "out" / "en-test.zip") as z:
        man = json.loads(z.read("manifest.json"))
        assert man["pack"] == "en-test" and man["version"] == 1
        item = man["types"]["shot"]["cells"]["shot/tee/penalty"]["items"][0]
        assert [line["text"] for line in item] == ["Gone.", "Big miss."]
        audio, rate = sf.read(io_bytes(z.read(item[0]["audio"])))
    assert rate == sr and np.max(np.abs(audio)) <= 0.95
    putt = work / "text" / f"{PUTT.file}.json"
    putt.write_text(json.dumps({**json.loads(putt.read_text()), "digest": "old-brief"}))
    out = build.build(work, tmp_path / "out", "en-test", 2, thin=2)
    assert out["stale"] == [PUTT.file] and out["types"] == ["shot"]
    for f in (work / "audio").rglob("*.json"):
        f.unlink()
    with pytest.raises(SystemExit):  # nothing rendered must not wipe the built zip
        build.build(work, tmp_path / "out", "en-test", 3)
    for f in (work / "text").glob("*.json"):
        f.unlink()
    with pytest.raises(SystemExit):  # nor must a missing text tree
        build.build(work, tmp_path / "out", "en-test", 3)
    with zipfile.ZipFile(tmp_path / "out" / "en-test.zip") as z:
        assert json.loads(z.read("manifest.json"))["version"] == 2
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["en-test.zip"]


def io_bytes(data: bytes):
    import io
    return io.BytesIO(data)


def test_render_run_fails_fast_when_workers_cannot_load_models(tmp_path):
    import importlib.util
    from concurrent.futures.process import BrokenProcessPool

    if importlib.util.find_spec("chatterbox"):
        pytest.skip("needs an environment where the worker's model load fails")
    work = _pack(tmp_path)
    # Without Chatterbox the worker initializer raises: the run must stop, not hang.
    with pytest.raises(BrokenProcessPool):
        render.run(work, workers=1, whisper_device="cpu", attempts=1, retry_failed=False)


def test_fill_counts_a_paid_reply_that_has_no_json(tmp_path):
    class Prose:
        async def complete_json(self, *a, **k):
            return Reply(text="Sorry, I can't help with that.", input_tokens=10, output_tokens=5, premium_requests=15.0,
                         ai_credits=0.0)

    stats = {"in": 0, "out": 0, "premium": 0.0, "credits": 0.0, "list_usd": 0.0, "rejected": 0, "done": 0,
             "cells": 1, "short": []}
    asyncio.run(fill(Prose(), "sys", PUTT, tmp_path / "p.json", 4, stats))   # two dry calls end it
    assert (stats["in"], stats["out"], stats["premium"]) == (20, 10, 30.0)


def test_deep_fill_asks_in_batches_and_stops_when_the_model_runs_dry(tmp_path):
    from tools.packs.matrix import TARGETS, target
    assert set(TARGETS) <= {c.id for c in cells()} and target("putt/tap/par/holed") == 50

    class Stale:   # 70 fresh lines, then only repeats of them
        def __init__(self):
            self.asked, self.n = [], 0

        async def complete_json(self, system, user, schema, cache=False):
            want = int(user.split("Write ")[1].split(" items")[0])
            self.asked.append(want)
            out = []
            for _ in range(want):
                rng = np.random.default_rng(self.n % 70)   # 70 unrelated lines, the same 70 thereafter
                self.n += 1
                text = " ".join("".join(rng.choice(list("abcdefghijklmnopqrstuvwxyz"), 6)) for _ in range(3)) + "."
                out.append({"lines": [{"speaker": "pbp", "text": text, "voiced": text}]})
            return Reply(text=json.dumps({"items": out}), input_tokens=1, output_tokens=1, premium_requests=15.0,
                         ai_credits=0.0)

    llm = Stale()
    stats = {"in": 0, "out": 0, "premium": 0.0, "credits": 0.0, "list_usd": 0.0, "rejected": 0, "done": 0,
             "cells": 1, "short": []}
    cell = Cell("flight/tee/on_target", "flight", "brief", ("pbp",), slots=())
    asyncio.run(fill(llm, "sys", cell, tmp_path / "f.json", 400, stats))
    assert max(llm.asked) == 60 and len(load(tmp_path / "f.json", cell)) == 70
    assert len(llm.asked) == 4 and stats["short"] == [cell.id]   # two calls of fresh lines, then two dry ones
    asyncio.run(fill(llm, "sys", cell, tmp_path / "f.json", 400, stats))   # a resume doesn't pay to hear them again
    assert len(llm.asked) == 4
    asyncio.run(fill(llm, "sys", cell, tmp_path / "f.json", 400, stats, retry=True))
    assert len(llm.asked) == 6
