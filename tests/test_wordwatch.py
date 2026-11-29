import asyncio
import threading

from commentator import wordwatch
from commentator.models import Line
from commentator.prompts import closer_prompt
from commentator.state import SessionState
from commentator.wordwatch import WordWatch


def test_a_pet_word_is_flagged_on_its_third_line_and_not_before():
    w = WordWatch()
    w.add("That's a tidy finish from Josh.")
    w.add("A tidier strike this time, Nigel.")
    assert w.overused() == []
    w.add("He keeps it tidy and walks off with par.")
    assert w.overused() == [("tidy", 3)]


def test_names_golf_terms_and_plain_facts_never_count():
    w = WordWatch()
    for _ in range(4):
        w.add("Derek's lob wedge from the deep rough finishes short and left of the green.")
    assert w.overused() == []


def test_the_booth_hears_its_leaned_on_words_in_the_prompt_and_a_new_round_forgets_them():
    state = SessionState()
    state.record_lines([Line("Nigel", "A gentle touch from Josh."), Line("Duke", "Gently does it, Nigel."),
                        Line("Nigel", "Another gentle roll."), Line("Duke", "That's a lovely touch."),
                        Line("Nigel", "Such a gentle stroke."), Line("Duke", "Proper touch, that.")])
    user, _ = closer_prompt(facts=["Josh shot 37."], recent_lines=state.recent_lines)
    assert "leaned on this round: gentle (3 times), touch (3)." in user
    state.recent_lines.words.reset()
    user, _ = closer_prompt(facts=["Josh shot 37."], recent_lines=state.recent_lines)
    assert "leaned on" not in user


async def test_lines_recorded_while_the_tagger_loads_wait_for_it_instead_of_stalling_the_loop(monkeypatch):
    # The engine loads the tagger in a thread at startup: on a cold PC that takes tens of seconds, and
    # loading it on the event loop at the first line made lines voiced meanwhile miss their deadlines.
    monkeypatch.setattr(wordwatch, "_model", None)
    loaded, load = threading.Event(), wordwatch._load

    def slow_load():
        assert loaded.wait(10), "a line waited on the tagger"
        return load()

    monkeypatch.setattr(wordwatch, "_load", slow_load)
    warming = wordwatch.warm()
    await asyncio.sleep(0)   # the loader thread is running (and held) during the adds
    w = WordWatch()
    for text in ("That's a tidy finish.", "A tidier strike.", "He keeps it tidy."):
        w.add(text)
    assert w.overused() == []   # still loading: not counted yet, and nothing waited
    loaded.set()
    await warming
    assert w.overused() == [("tidy", 3)]


async def test_a_new_round_drops_lines_still_waiting_for_the_tagger(monkeypatch):
    monkeypatch.setattr(wordwatch, "_model", None)
    loaded, load = threading.Event(), wordwatch._load
    monkeypatch.setattr(wordwatch, "_load", lambda: loaded.wait(10) and load())
    warming = wordwatch.warm()
    await asyncio.sleep(0)
    w = WordWatch()
    for _ in range(3):
        w.add("That's a tidy finish.")
    w.reset()   # those were last round's
    loaded.set()
    await warming
    w.add("That's a tidy finish.")
    assert w.overused() == [] and w.counts["tidy"] == 1


async def test_a_tagger_that_fails_to_load_in_the_background_loads_on_first_use_instead(monkeypatch):
    monkeypatch.setattr(wordwatch, "_model", None)
    load, calls = wordwatch._load, []

    def flaky_load():
        calls.append(threading.current_thread() is threading.main_thread())
        if len(calls) == 1:
            raise OSError("disk hiccup")
        return load()

    monkeypatch.setattr(wordwatch, "_load", flaky_load)
    await wordwatch.warm()   # logged, not raised
    w = WordWatch()
    for text in ("That's a tidy finish.", "A tidier strike.", "He keeps it tidy."):
        w.add(text)
    assert w.overused() == [("tidy", 3)]
    assert calls[:2] == [False, True]   # the thread's try failed; the first line loaded it
