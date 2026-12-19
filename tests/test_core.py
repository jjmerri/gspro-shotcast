import pytest
import os
import asyncio
import logging
import time
import contextlib
import json
import random
import re
from dataclasses import replace

from commentator.config import Config
from commentator.engine import TREE_CALL_WATCH_SECONDS, TREE_CALLS, Engine
from commentator.hud import Hud
from commentator.interest import score_shot
from commentator.league import League
from commentator.llm.base import LLMClient, LLMResult
from commentator.models import PreShotEvent, Shot
from commentator.prompts import parse_lines
from commentator.sources.gspro_sniffer import is_shot_message
from commentator.sources.replay import ReplaySource
from commentator.sources.stream import JsonStreamDecoder
from commentator.speech import SpeechQueue
from commentator.state import ShotRecord
from commentator.tts.console_tts import ConsoleTTS
from tests.engine_patch import patch_engine

SHOT = {
    "DeviceID": "Uneekor", "Units": "Yards", "ShotNumber": 3, "APIversion": "1",
    "BallData": {"Speed": 160.1, "SpinAxis": -3.0, "TotalSpin": 2500, "HLA": -1.0, "VLA": 12.0, "CarryDistance": 270.4},
    "ClubData": {"Speed": 110.0},
    "ShotDataOptions": {"ContainsBallData": True, "ContainsClubData": True, "IsHeartBeat": False},
}
HEARTBEAT = {"ShotDataOptions": {"ContainsBallData": False, "IsHeartBeat": True}}


def test_stream_decoder_handles_split_and_concatenated_messages():
    payload = (json.dumps(HEARTBEAT) + json.dumps(SHOT)).encode()
    d = JsonStreamDecoder()
    out = d.feed(payload[:30]) + d.feed(payload[30:90]) + d.feed(payload[90:])
    assert out == [HEARTBEAT, SHOT]


def test_stream_decoder_resyncs_after_garbage():
    d = JsonStreamDecoder()
    assert d.feed(b'"Speed": 1}, garbage ' + json.dumps(SHOT).encode())[-1] == SHOT


def test_shot_filtering_and_parsing():
    assert is_shot_message(SHOT)
    assert not is_shot_message(HEARTBEAT)
    shot = Shot.from_gspro(SHOT, {"Club": "DR", "Handed": "RH"})
    assert shot.carry == 270.4 and shot.club == "DR" and shot.spin_axis == -3.0


def test_from_gspro_captures_club_data_and_presence():
    # Modeled on a real EYE XO2 message: rich ClubData, ContainsClubData true.
    msg = {
        "Units": "Yards", "ShotNumber": 7,
        "BallData": {"Speed": 106.6, "SpinAxis": 0.0, "TotalSpin": 0.0, "BackSpin": 3396.6,
                     "SideSpin": -414.7, "HLA": -4.0, "VLA": 21.0, "CarryDistance": 158.0},
        "ClubData": {"Speed": 74.9, "AngleOfAttack": 8.4, "FaceToTarget": -0.5, "Path": -0.4,
                     "VerticalFaceImpact": -7.6, "HorizontalFaceImpact": 8.1, "Loft": 25.7},
        "ShotDataOptions": {"ContainsBallData": True, "ContainsClubData": True, "IsHeartBeat": False},
    }
    shot = Shot.from_gspro(msg, {"Handed": "RH"})
    assert shot.club_measured
    assert shot.angle_of_attack == 8.4 and shot.face_to_target == -0.5 and shot.path == -0.4
    assert shot.horizontal_face_impact == 8.1 and shot.vertical_face_impact == -7.6
    # The EYE XO2 zeroes axis/total and sends back/side; from_gspro reconstructs the axis.
    assert shot.spin_axis is not None and shot.spin_axis != 0.0
    # A player without the club markers: no club data reported.
    plain = Shot.from_gspro({**msg, "ClubData": {},
                             "ShotDataOptions": {"ContainsBallData": True, "ContainsClubData": False}})
    assert not plain.club_measured


def test_club_delivery_facts():
    from commentator.facts import club_delivery_facts, club_delivery_notable

    # No club markers -> silent, whatever the fields say.
    assert club_delivery_facts(Shot(club="7I", angle_of_attack=-5, face_to_target=4, path=-3)) == []
    # A fade shape: face open to the path, out-to-in, caught toward the toe and high.
    shot = Shot(club="7I", club_measured=True, ball_speed=110, club_speed=85, angle_of_attack=-3.5,
                face_to_target=3.0, path=-2.0, horizontal_face_impact=10.0, vertical_face_impact=8.0)
    text = " ".join(club_delivery_facts(shot))
    assert "descending" in text and "out-to-in" in text and "open to the path" in text
    assert "toe" in text and "high on the face" in text
    assert club_delivery_notable(shot)  # face-to-path 5 deg
    # A flush, square driver: smash factor surfaces, no shape/strike noise.
    flush = Shot(club="DR", club_measured=True, ball_speed=167, club_speed=113,
                 angle_of_attack=2.0, face_to_target=0.3, path=0.5)
    ftext = " ".join(club_delivery_facts(flush))
    assert "Smash factor 1.4" in ftext and "hitting up" in ftext
    assert "open to the path" not in ftext and "Strike" not in ftext
    # An ordinary, unremarkable delivery isn't forced notable.
    assert not club_delivery_notable(Shot(club="9I", club_measured=True, ball_speed=115, club_speed=90,
                                          angle_of_attack=-2.0, face_to_target=0.5, path=0.0))
    # Garbage readings are bounded out.
    assert club_delivery_facts(Shot(club="DR", club_measured=True, angle_of_attack=99,
                                    face_to_target=99, path=-99)) == []


def test_putt_detection():
    assert Shot(club="PT", ball_speed=8).is_putt
    assert Shot(ball_speed=9, vla=1.0).is_putt
    assert not Shot(club="DR", ball_speed=160, vla=12).is_putt


def test_tts_active_voices_follows_the_provider():
    from commentator.config import TTSConfig

    assert TTSConfig(provider="kokoro").active_voices == {"pbp": "bm_george", "color": "am_michael"}
    assert TTSConfig(provider="openai").active_voices == {"pbp": "fable", "color": "ballad"}
    # Delivery instructions are OpenAI-only; Kokoro gets none (and ignores the field anyway).
    assert TTSConfig(provider="kokoro").active_instructions == {}
    oi = TTSConfig(provider="openai").active_instructions
    assert "British" in oi["pbp"] and "dry" in oi["color"].lower()
    assert TTSConfig(provider="google").active_voices["pbp"] == "en-GB-Chirp3-HD-Iapetus"
    assert TTSConfig(provider="google").active_instructions == {}


# Full UTF-8 prompt fingerprints from origin/main (979ee05) with the league bullet's gross-flight exception,
# with the default cast and no league notes.
@pytest.mark.parametrize(("language", "variant", "digest"), [
    ("en", "league", "984c3e45718283853c0cdbcbf88884e1da9d991770439fa578cfd9dba713b125"),
    ("en", "practice", "1c0e0e592b9bdd36daf75a38a25e4297a91b0e1908720965eabd27a811cc25cd"),
    ("en", "tournament", "926a604bebe4c6160eca413b636a08e5fe9fdb6f8631b3334ae8137d90979873"),
    ("fr", "league", "4f09ef02160328e8f502230bb1bb2ce43c27cf803f05075463d4c13a04cf7556"),
    ("fr", "practice", "5960492d1be081cd4c5abe146aa00c963a7a3df72736a9172dcead1072b471e3"),
    ("fr", "tournament", "abedbb4aa2b81e873d4785f4178f171382bc272b0a351c706a5eefc221fff88f"),
    ("es", "league", "724ff01461d3ed78de282cc782da2e5afd7edf9c97ae711c50f4c181f63cf151"),
    ("es", "practice", "ed94816942442a6f6198026ddb39f14bb9c23c82a89b3573f3cf706b8bce7236"),
    ("es", "tournament", "fb9bf0f3e0e78e0fe65bc105ba21c99e4f6ad30820789edb9293cc3d0a02b269"),
    ("de", "league", "76f2c1d05f253d41226c61eabe953da9de93917638b4d10a578c9c9701521eba"),
    ("de", "practice", "9530d2c8bfd1c47b5f72e47cabc0cf2ab16f33e4294ac11c5414c06cead5597b"),
    ("de", "tournament", "e4cbc1077a7f4ed0b12670ce852456080dcba5bd50d1df602b3c2aa87e45e2b1"),
    ("it", "league", "cd7fe8edfe72ad84dbca18112d4f67a8b741b246fd446fe0660d4e75afc946c1"),
    ("it", "practice", "6ff833926ee7e564173abbdb5f7a2b9af29de7412d031f976c5c7451219af357"),
    ("it", "tournament", "9217bb3aa4d01882d38e9a067912150e9a78435576993d1bbd80038470314155"),
    ("pt", "league", "6b19da44e386875759673bdd25f1dfa1dbf07bda6e9b8246ab231a1e4ecfe451"),
    ("pt", "practice", "08347c831edec3130d5c2a5d170ba96e0054ea1cefefa875e65c1b1f9712d345"),
    ("pt", "tournament", "447443130ec311600c7e0feeb93728cbf168487857d78faf47c3cccc450a6da3"),
    ("nl", "league", "708e4cdfa74254aadcb75e2b8259c278c8f0fc4d65ab325ac23352b8fb1fdcfc"),
    ("nl", "practice", "881263a6d76891a14f4a4ebae078a6565f4aafbb661e8116d4782bfffee5bae5"),
    ("nl", "tournament", "6658e3b6ba24f81edea17da2f7e96ed40397ecfe2d73237cf4a63736b546aa18"),
])
def test_default_and_explicit_broadcast_keep_the_cached_system_prompt(language, variant, digest):
    from hashlib import sha256
    from commentator.prompts import system_prompt

    league = League({})
    for settings in ({"language": language}, {"language": language, "tone": "broadcast"}):
        cfg = Config.model_validate({"commentary": settings})
        prompt = system_prompt(cfg, league, is_league=variant == "league", tournament=variant == "tournament")
        assert sha256(prompt.encode()).hexdigest() == digest


def test_booth_tone_replaces_the_broadcast_instruction():
    from commentator.prompts import system_prompt

    cfg = Config.model_validate({"commentary": {"tone": "roast"}})
    prompt = system_prompt(cfg, League({}))
    assert "give good shots grudging respect" in prompt
    assert "never a person's body, looks, family or identity, and never swear" in prompt
    assert "not a roast" not in prompt


@pytest.mark.parametrize("tone", ["unknown", "adults"])
def test_unknown_commentary_tone_is_refused(tone):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=r"commentary\.tone"):
        Config.model_validate({"commentary": {"tone": tone}})


_PRESET = "Big voice, boundless energy."
_PRESET_LINES = {"pbp": ["Oh, he has \"flushed\" it! Two seventy-one in the air!", "Oh no, no, no! That's wet!"],
                 "color": ["Best swing I have seen all year!", "Shake it off! Drop it, reload!"]}


def _preset(**overrides) -> Config:
    personas = {key: {"name": name, "style": _PRESET, "examples": _PRESET_LINES[key]}
                for key, name in (("pbp", "Nigel"), ("color", "Duke"))}
    for key, persona in overrides.items():
        personas[key] = persona
    return Config.model_validate({"personas": personas})


def test_a_preset_brings_its_own_example_lines_and_stays_in_character():
    import json

    from commentator.prompts import TONE_EXAMPLES, system_prompt, voice_note

    prompt = system_prompt(_preset(), League({}))
    examples = prompt.split("Examples", 1)[1].split("League notes:", 1)[0]
    for line in TONE_EXAMPLES["broadcast"]:
        assert line not in examples
    goods = [json.loads(l.removeprefix("GOOD: ")) for l in examples.splitlines() if l.startswith("GOOD: ")]
    assert [[(x["speaker"], x["text"]) for x in g["lines"]] for g in goods] == [
        [("pbp", _PRESET_LINES["pbp"][0]), ("color", _PRESET_LINES["color"][0])],
        [("pbp", _PRESET_LINES["pbp"][1]), ("color", _PRESET_LINES["color"][1])],
    ]
    assert "Above all, stay in character" in prompt and f'- "pbp" is Nigel: {_PRESET}' in prompt
    assert voice_note(_preset()) == (f"Voice: Nigel and Duke are both this: {_PRESET} Say it the way only they "
                                     "would; a line any booth could say is a wasted line.")


def test_a_preset_on_one_commentator_keeps_the_other_on_the_tone_examples():
    from commentator.prompts import TONE_EXAMPLES, system_prompt, voice_note

    duke = {"name": "Duke", "style": "Opinionated analyst"}
    cfg = _preset(color=duke)
    prompt = system_prompt(cfg, League({}))
    drive1, drive2, wet1, wet2 = TONE_EXAMPLES["broadcast"]
    assert _PRESET_LINES["pbp"][1] in prompt and wet1 not in prompt
    assert drive2 in prompt and wet2 in prompt
    assert voice_note(cfg) == (f"Voice: Nigel: {_PRESET} Duke: Opinionated analyst. Say it the way only they "
                               "would; a line any booth could say is a wasted line.")


def test_a_shared_voice_note_finishes_the_style_before_the_instruction():
    from commentator.prompts import voice_note

    cfg = _preset()
    for persona in cfg.personas.values():
        persona.style = "Wry "
    assert "Nigel and Duke are both this: Wry. Say it" in voice_note(cfg)


@pytest.mark.parametrize("tone", ["broadcast", "roast"])
def test_the_copy_check_uses_the_worked_examples_heading_not_styles_or_reminders(tmp_path, tone):
    from commentator.grounding import repeats

    cfg = _preset()
    cfg.log_dir = str(tmp_path)
    cfg.commentary.tone = tone
    cfg.personas["pbp"].style = "Understatement.\n\nExamples: a sting in the tail."
    engine = Engine(cfg=cfg, league=League({}), source=None, live_llm=FakeLLM(cfg.llm.live), segment_llm=None,
                    speech=None)
    examples = [engine.system_examples]
    assert repeats(_PRESET_LINES["color"][0], examples)
    assert not repeats("That had a sting in the tail.", examples)
    assert not repeats("A tame line is a wasted line.", examples)


def test_without_preset_lines_the_booth_is_unchanged():
    from commentator.prompts import system_prompt, voice_note

    cfg = Config()
    assert voice_note(cfg) == "" and "stay in character" not in system_prompt(cfg, League({}))


@pytest.mark.parametrize("examples", [[], ["one"], ["one", "two", "three"], ["one", " "]])
def test_preset_lines_come_in_twos(examples):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="two lines|at least 2 items|at most 2 items"):
        Config.model_validate({"personas": {"pbp": {"name": "N", "style": "s", "examples": examples}}})


def test_the_booth_speaks_the_configured_language():
    from commentator.engine import TREE_CALLS_BY_LANGUAGE
    from commentator.models import Line
    from commentator.prompts import system_prompt

    league = League.load("data/league.example.json")
    english = Config()
    assert "Plain conversational English" in system_prompt(english, league)
    assert "The broadcast is in" not in system_prompt(english, league)
    french = Config.model_validate({"commentary": {"language": "fr"}})
    assert "Plain conversational French" in system_prompt(french, league)
    assert "The broadcast is in French" in system_prompt(french, league)

    def voice(cfg, speaker):
        return SpeechQueue(cfg, ConsoleTTS())._voice_for(Line(speaker=speaker, text=""))

    # Google: the same Chirp voice in the booth's language, unless one in another language was set.
    google = Config.model_validate({"commentary": {"language": "fr"}, "tts": {"provider": "google"}})
    assert voice(google, "pbp") == ("fr-FR-Chirp3-HD-Iapetus", None)
    assert voice(google, "color") == ("fr-FR-Chirp3-HD-Orus", None)
    google.tts.google_voices["color"] = "fr-CA-Chirp3-HD-Orus"
    assert voice(google, "color")[0] == "fr-CA-Chirp3-HD-Orus"
    portuguese = Config.model_validate({"commentary": {"language": "pt"}, "tts": {"provider": "google"}})
    assert voice(portuguese, "pbp")[0] == "pt-BR-Chirp3-HD-Iapetus"
    assert voice(Config.model_validate({"tts": {"provider": "google"}}), "pbp")[0] == "en-GB-Chirp3-HD-Iapetus"
    # OpenAI's voices speak any language; their British/American direction gets a native accent.
    assert "native French accent" in voice(french, "pbp")[1]
    assert "Language:" not in voice(english, "pbp")[1]
    # Every language the setting takes has its voice locale and stock tree calls.
    from typing import get_args
    from commentator.config import LANGUAGES, Language
    assert set(get_args(Language)) == set(LANGUAGES) == set(TREE_CALLS_BY_LANGUAGE)
    for high, low in TREE_CALLS_BY_LANGUAGE.values():
        assert len(set(high + low)) == len(high + low)   # no line repeated


async def test_an_opener_in_another_language_needs_no_english_welcome(tmp_path):
    class OneLLM(FakeLLM):
        async def complete_json(self, system, user, schema, images=None):
            self.prompts.append(user)
            return LLMResult(text=json.dumps({"lines": [
                {"speaker": "pbp", "text": "Bonsoir à tous, et bienvenue à Loudon."}]}))

    e = _mini_engine(tmp_path)
    e.cfg.commentary.language = "fr"
    llm = OneLLM(e.cfg.llm.live)
    lines = await e._compose("opener", llm, "THE ROUND IS ABOUT TO START.", "", [], mode="round")
    assert len(llm.prompts) == 1 and [l.text for l in lines] == ["Bonsoir à tous, et bienvenue à Loudon."]


async def test_google_stream_rejoins_split_samples_and_cancels_the_call_when_closed(monkeypatch):
    pytest.importorskip("google.cloud.texttospeech")
    from types import SimpleNamespace

    from commentator.config import TTSConfig
    import numpy as np

    from commentator.tts.google_tts import GoogleTTS

    monkeypatch.setenv("GOOGLE_TTS_API_KEY", "k")
    pcm = np.array([1000, -2000, 3000, 4000], dtype="<i2").tobytes()

    class Call:
        cancelled = False

        def __init__(self, chunks):
            self.chunks = chunks

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for c in self.chunks:
                yield SimpleNamespace(audio_content=c)

        def cancel(self):
            Call.cancelled = True

    sent = []
    connected = asyncio.Event()
    connected.set()

    class Client:
        async def streaming_synthesize(self, requests, timeout):
            sent.extend([r async for r in requests])
            await connected.wait()
            return Call([pcm[:3], pcm[3:7], pcm[7:]])   # chunks that split 16-bit samples

    tts = GoogleTTS(TTSConfig(provider="google"))
    tts._client = Client()
    blocks = [b async for b in tts.stream("Hello.", "en-GB-Chirp3-HD-Iapetus")]
    assert np.allclose(np.concatenate(blocks) * 32768, [1000, -2000, 3000, 4000])
    assert sent[0].streaming_config.voice.language_code == "en-GB" and sent[1].input.text == "Hello."
    assert Call.cancelled

    # Abandoned while the connection is still coming up: the call is cancelled once it arrives.
    Call.cancelled = False
    connected.clear()
    stream = tts.stream("Hello.", "en-GB-Chirp3-HD-Iapetus")
    task = asyncio.create_task(anext(stream))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await stream.aclose()
    assert not Call.cancelled
    connected.set()
    await asyncio.sleep(0.01)
    assert Call.cancelled


def test_interest_scoring():
    prior = [ShotRecord("Tony", Shot(club="PW", carry=120), None, Hud(), [])]
    big, tags = score_shot(Shot(club="DR", carry=300, ball_speed=175, hla=0.5), [], Hud())
    assert big >= 0.5 and "monster_carry" in tags
    water, tags = score_shot(Shot(club="7I", carry=150, hla=1), prior, Hud(lie="water"))
    assert "in_water" in tags and water >= 0.5
    dull, _ = score_shot(Shot(club="8I", carry=150, ball_speed=115, hla=1, spin_axis=2), prior, Hud(lie="fairway"))
    assert dull < 0.5
    # A missed green into the rough, and a good approach that finds the green, both get a comment.
    rough, tags = score_shot(Shot(club="7I", carry=150, hla=1), prior, Hud(lie="rough"))
    assert "in_rough" in tags and rough >= 0.5
    green, tags = score_shot(Shot(club="9I", carry=140, hla=1), prior, Hud(lie="green"))
    assert "found_green" in tags and green >= 0.5
    # A makeable putt (3-12 ft) is tagged so it always gets a word; a tap-in and a long lag are not.
    _, tags = score_shot(Shot(ball_speed=6), prior, Hud(lie="green", to_pin="5 feet 2 inches"))
    assert "makeable_putt" in tags
    _, tags = score_shot(Shot(ball_speed=3), prior, Hud(lie="green", to_pin="1 feet 6 inches"))
    assert "makeable_putt" not in tags
    _, tags = score_shot(Shot(ball_speed=12), prior, Hud(lie="green", to_pin="30 feet"))
    assert "makeable_putt" not in tags


def test_a_holed_putt_is_never_routine():
    from commentator.interest import holed_putt_score
    # A drained 32-footer scored 0.10 as a routine lag and went uncalled on a failed dice roll.
    long_hud = Hud(lie="green", to_pin="32 feet 9 inches")
    assert holed_putt_score(0.1, long_hud, ["putt", "long_putt"], 0.5, 0.9) == 0.9
    assert holed_putt_score(0.1, Hud(lie="green", to_pin="7 feet 2 inches"), [], 0.5, 0.9) == 0.5
    assert holed_putt_score(0.1, Hud(lie="green", to_pin="15 feet"), [], 0.5, 0.9) == 0.5
    assert holed_putt_score(0.1, Hud(lie="green", to_pin="1 feet 6 inches"), [], 0.5, 0.9) == 0.1  # tap-in
    assert holed_putt_score(0.1, Hud(lie="green"), ["long_putt"], 0.5, 0.9) == 0.9   # distance unread
    assert holed_putt_score(0.1, Hud(lie="green"), [], 0.5, 0.9) == 0.5


def test_holed_putt_cue_scales_with_length():
    from commentator.interest import holed_putt_cue
    assert holed_putt_cue(8) == "" and holed_putt_cue(None) == ""
    assert "6 out of 10" in holed_putt_cue(15)
    assert "8 out of 10" in holed_putt_cue(25)
    assert "10 out of 10" in holed_putt_cue(45)


def test_a_putt_for_eagle_or_birdie_is_a_bigger_call_than_the_same_putt_for_par():
    from commentator.interest import holed_putt_level, holed_putt_score
    assert [holed_putt_level(ft, -2) for ft in (2, 8, 15, None)] == [8, 9, 10, 9]   # eagle
    assert [holed_putt_level(ft, -1) for ft in (2, 8, 15, 25, 45, None)] == [None, 6, 7, 9, 10, 6]   # birdie
    assert [holed_putt_level(ft, 0) for ft in (8, 15, 25)] == [None, 6, 8]          # par: length only
    tap_in = Hud(lie="green", to_pin="2 feet")
    assert holed_putt_score(0.1, tap_in, [], 0.5, 0.9, to_par=-2) == 0.9
    assert holed_putt_score(0.1, tap_in, [], 0.5, 0.9, to_par=-1) == 0.5
    assert holed_putt_score(0.1, tap_in, [], 0.5, 0.9, to_par=0) == 0.1


def test_player_matching_tolerates_ocr_noise():
    league = League.load("data/league.example.json")
    assert league.match_player("MikeD") == "Mike"
    assert league.match_player("Player: SarahK  Hcp 9.4") == "Sarah"
    assert league.match_player("Big T") == "Tony"
    both = League({"teams": [{"name": "A", "players": [{"name": "Dan"}, {"name": "Daniel"}]}]})
    assert both.match_player("Daniel E Shot 1 350 yds") == "Daniel"
    assert both.match_player("Dan E Shot 1 350 yds") == "Dan"
    assert league.match_player("Priyaa") == "Priya"
    assert league.match_player("Nobody") is None
    # GSPro lists the other players under the active one; the first name is the one hitting.
    assert league.match_player("Tony E Shot 1 400.3 YDS Mike 400.3yds E") == "Tony"


def test_parse_lines_clamps_and_validates():
    raw = json.dumps({"lines": [
        {"speaker": "pbp", "text": "  Lovely   strike. "},
        {"speaker": "ghost", "text": "Short one first. " + "word " * 50},
        {"speaker": "color", "text": ""},
        {"speaker": "color", "text": "word " * 50},
    ]})
    lines = parse_lines(raw, ["pbp", "color"], max_words=10)
    assert [line.speaker for line in lines] == ["pbp", "pbp"]
    assert lines[0].text == "Lovely strike."
    assert lines[1].text == "Short one first."
    assert parse_lines("not json", ["pbp"], 10) == []


def test_parse_lines_logs_the_lines_it_cuts_or_drops(caplog):
    raw = json.dumps({"lines": [{"speaker": "pbp", "text": "Short one first. " + "word " * 20},
                                {"speaker": "pbp", "text": "word " * 20}]})
    with caplog.at_level("WARNING", logger="commentator.prompts"):
        parse_lines(raw, ["pbp"], max_words=10)
    assert ["Cut a 23-word" in caplog.messages[0], "Dropped a 20-word" in caplog.messages[1]] == [True, True]


def test_a_line_a_few_words_over_the_cap_airs_whole():
    # Live, at the 18-word cap: dropped whole, with no sentence end to cut back to.
    near = "Derek has eight feet to save par and stay at plus two; it turns hard left to right late."
    over = "Derek has eight feet for par to stay at one over; it turns a little left to right late. I think it slides by."
    raw = json.dumps({"lines": [{"speaker": "pbp", "text": near}, {"speaker": "pbp", "text": over}]})
    assert [l.text for l in parse_lines(raw, ["pbp"], max_words=18)] == [
        near, "Derek has eight feet for par to stay at one over; it turns a little left to right late."]


def test_parse_lines_strips_a_leaked_speaker_label():
    # A model sometimes echoes its own role key or display name into the text; it must not be spoken.
    raw = json.dumps({"lines": [
        {"speaker": "pbp", "text": "pbp: A composed start down the middle."},
        {"speaker": "color", "text": "Duke: and he commits to it."},
        {"speaker": "pbp", "text": "color: pbp: double-prefixed somehow."},
        {"speaker": "pbp", "text": "The pbp: label mid-line stays untouched."},
    ]}, )
    lines = parse_lines(raw, ["pbp", "color"], max_words=20, names=["Nigel", "Duke"])
    assert lines[0].text == "A composed start down the middle."
    assert lines[1].text == "and he commits to it."
    assert lines[2].text == "double-prefixed somehow."
    assert lines[3].text == "The pbp: label mid-line stays untouched."  # only a leading label is stripped
    # A "line" that is only the label (a flight line came back as just "pbp") isn't spoken.
    only = json.dumps({"lines": [{"speaker": "pbp", "text": "pbp"}, {"speaker": "pbp", "text": "Nigel."}]})
    assert parse_lines(only, ["pbp", "color"], max_words=20, names=["Nigel", "Duke"]) == []


class FakeLLM(LLMClient):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.prompts: list[str] = []

    async def complete_json(self, system, user, schema, images=None, cache=True):
        self.prompts.append(user)
        if m := re.search(r"Next hole: (.+)", user):
            text = f"Segment for {m.group(1)}"
        elif "THE ROUND IS" in user:
            text = "Round line."
        elif "golf world" in user or "Golf-world headline" in user:
            text = "What a week out on tour."
        elif m := re.search(r"Player: (\w+)", user):
            text = f"Shot by {m.group(1)}"
        else:
            text = "A line."
        return LLMResult(text=json.dumps({"lines": [{"speaker": "pbp", "text": text}]}), input_tokens=100, output_tokens=20)


async def test_engine_replay_end_to_end(tmp_path, monkeypatch):
    import threading

    from commentator import wordwatch

    # The pet-word tagger loads in a thread at startup, never on the event loop at the first line (that
    # stalled the booth for seconds, and lines voiced meanwhile were dropped as late).
    monkeypatch.setattr(wordwatch, "_model", None)
    load, loads_on_loop = wordwatch._load, []

    def watched_load():
        if wordwatch._model is None:
            loads_on_loop.append(threading.current_thread() is threading.main_thread())
        return load()

    monkeypatch.setattr(wordwatch, "_load", watched_load)
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.provider = "console"
    cfg.tts.console_simulate_duration = False
    cfg.commentary.min_seconds_between_comments = 0
    cfg.commentary.routine_comment_rate = 1.0
    llm = FakeLLM(cfg.llm.live)
    engine = Engine(
        cfg=cfg,
        league=League.load("data/league.example.json"),
        source=ReplaySource("data/sample_shots.jsonl", speed=1000),
        live_llm=llm,
        segment_llm=llm,
        speech=SpeechQueue(cfg, ConsoleTTS()),
        rng=random.Random(0),
    )
    await engine.run()

    transcript = (tmp_path / next(p.name for p in tmp_path.glob("transcript-*.txt"))).read_text()
    assert "Shot by Tony" in transcript and "Shot by Sarah" in transcript
    assert "Segment for Hole 2" in transcript
    # First hole banner at startup is not a transition, so only one segment.
    assert transcript.count("Segment for") == 1
    water_prompt = next(p for p in llm.prompts if "now in the water" in p)
    assert "started well left and curved hard left" in water_prompt
    assert engine.stats["lines_rejected"] == 0
    assert loads_on_loop and not any(loads_on_loop)
    rows = [json.loads(r) for r in (tmp_path / "usage.jsonl").read_text().splitlines()]
    assert not [r for r in rows if r.get("outcome") == "dropped"]
    assert len(rows) == len(llm.prompts)


async def test_going_on_air_loads_the_first_lines_needs_off_the_event_loop(tmp_path, monkeypatch):
    from commentator import speech, wordwatch

    warmed = []
    monkeypatch.setattr(wordwatch, "warm", lambda: warmed.append("tagger"))
    monkeypatch.setattr(speech, "warm_audio", lambda: warmed.append("audio"))
    cfg = Config(log_dir=str(tmp_path))
    cfg.commentary.enabled = False
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=None, segment_llm=None, speech=None)
    engine.set_commentary(True)   # a booth started off air, switched on from the overlay
    await asyncio.sleep(0.05)
    assert sorted(warmed) == ["audio", "tagger"]


async def test_speech_queue_stays_busy_until_playback_finishes():
    import asyncio

    from commentator.models import Line
    from commentator.tts.base import TTS, Audio

    class SlowTTS(TTS):
        async def synthesize(self, text, voice, instructions=None):
            await asyncio.sleep(0.05)
            return Audio(samples=None, sample_rate=1)

    played: list[str] = []

    async def fake_play(audio):
        await asyncio.sleep(0.05)
        played.append("x")

    cfg = Config()
    speech = SpeechQueue(cfg, SlowTTS(), player=fake_play)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "one"), Line("color", "two")])
    await asyncio.sleep(0.01)
    assert not speech.is_idle()
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    assert played == ["x", "x"]


async def test_speech_queue_pauses_between_lines_but_not_after_silence():
    import asyncio
    import time

    from commentator.models import Line
    from commentator.tts.base import TTS, Audio

    class QuickTTS(TTS):
        async def synthesize(self, text, voice, instructions=None):
            return Audio(samples=text, sample_rate=1)

    # Gaps and plays long next to a busy CI runner's scheduling delays (70 ms seen), so "waited out a
    # gap" and "started at once" stay far apart.
    turn, line, play, prompt = 0.6, 0.3, 0.1, 0.15
    spans: list[tuple[str, float, float]] = []
    started: list[str] = []

    async def fake_play(audio):
        start = time.monotonic()
        started.append(audio.samples)
        await asyncio.sleep(play)
        spans.append((audio.samples, start, time.monotonic()))

    async def until(done):
        while not done():
            await asyncio.sleep(0.005)

    async def drain():
        await until(speech.is_idle)

    cfg = Config()
    cfg.tts.turn_gap_seconds, cfg.tts.line_gap_seconds = turn, line
    speech = SpeechQueue(cfg, QuickTTS(), player=fake_play)
    task = asyncio.create_task(speech.run())
    try:
        speech.say([Line("pbp", "one"), Line("pbp", "two"), Line("color", "three")])
        await drain()
        assert [s[0] for s in spans] == ["one", "two", "three"]
        slack = 0.02   # Windows' clock ticks about every 16 ms
        assert spans[1][1] - spans[0][2] >= line - slack     # same speaker carries on
        assert spans[2][1] - spans[1][2] >= turn - slack     # the other one takes over
        assert spans[2][1] - spans[1][2] < turn + line            # one gap, not both

        await asyncio.sleep(turn + 0.1)   # longer than either gap: the next line starts at once
        queued = time.monotonic()
        speech.say([Line("pbp", "four")])
        await drain()
        assert spans[3][1] - queued < prompt

        # An interrupt doesn't wait out a pending pause.
        await asyncio.sleep(turn + 0.1)
        speech.say([Line("color", "five")])
        await until(lambda: "five" in started)
        speech.say([Line("pbp", "six")])
        await until(lambda: len(spans) == 5 and speech._gap is not None)   # "five" done; "six" is in its pause
        cut = time.monotonic()
        speech.say([Line("color", "seven")], interrupt=True)
        await drain()
        assert [s[0] for s in spans[4:]] == ["five", "seven"]
        assert spans[5][1] - cut < prompt
    finally:
        task.cancel()


async def test_a_logged_line_gets_the_time_it_played_whichever_comes_first(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    import commentator.speech as speech_mod
    from commentator.models import Line
    from commentator.store import Store
    from commentator.tts.base import TTS, Audio

    class QuickTTS(TTS):
        async def synthesize(self, text, voice, instructions=None):
            return Audio(samples=text, sample_rate=1)

    # The queue's wall clock only, moved by the playback (Windows' clock ticks too coarsely to measure
    # a short play): asyncio's sleeps and the queue's monotonic deadlines run on the real ones.
    start, clock = 1_800_000_000.0, [1_800_000_000.0]
    fake_time = SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
    fake_time.time = lambda: clock[0]
    monkeypatch.setattr(speech_mod, "time", fake_time)

    async def fake_play(audio):
        await asyncio.sleep(0.01)
        clock[0] += 0.05

    path = tmp_path / "season.db"
    with sqlite3.connect(path) as db:   # a database from before air times were logged
        db.execute("CREATE TABLE lines (id INTEGER PRIMARY KEY, session_id INTEGER, shot_id INTEGER,"
                   " ts REAL, kind TEXT, speaker TEXT, text TEXT, excluded INTEGER NOT NULL DEFAULT 0)")
    store = Store(str(path))
    speech = SpeechQueue(Config(), QuickTTS(), player=fake_play)
    speech.on_aired = store.mark_aired
    task = asyncio.create_task(speech.run())
    try:
        early, late = Line("pbp", "logged first"), Line("color", "played first")
        store.record_lines("shot", [early])
        speech.say([early, late])
        while not speech.is_idle():
            await asyncio.sleep(0.01)
        store.record_lines("reaction", [late])
        rows = [tuple(r) for r in store.db.execute("SELECT text, aired_at, aired_seconds FROM lines ORDER BY id")]
        played = pytest.approx(0.05, abs=1e-3)
        assert rows == [("logged first", pytest.approx(start, abs=1e-6), played),
                        ("played first", pytest.approx(start + 0.05, abs=1e-6), played)]
    finally:
        task.cancel()
        store.close()


class _StallingTTS:
    """A remote voice whose listed calls hang (a stalled cloud request); the rest answer at once."""

    remote = True
    concurrent = True

    def __init__(self, stall_calls=(), delays=None):
        self.calls = 0
        self.stall_calls = set(stall_calls)
        self.delays = delays or {}  # call number -> seconds it takes to answer
        self.active = self.max_active = 0

    async def synthesize(self, text, voice, instructions=None):
        import asyncio

        from commentator.tts.base import Audio

        self.calls += 1
        n = self.calls
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if n in self.stall_calls:
                await asyncio.sleep(60)
            await asyncio.sleep(self.delays.get(n, 0))
        finally:
            self.active -= 1
        return Audio(samples=None, sample_rate=n)


def _fast_tts_cfg(**tts):
    cfg = Config()
    cfg.tts.hedge_after_seconds = tts.get("hedge", 0.05)
    cfg.tts.live_deadline_seconds = tts.get("live", 0.2)
    cfg.tts.prepare_deadline_seconds = tts.get("prepare", 1.0)
    return cfg


async def test_prepare_hedges_a_stalled_tts_request():
    from commentator.models import Line

    tts = _StallingTTS(stall_calls={1})
    speech = SpeechQueue(_fast_tts_cfg(), tts)
    audio = await speech.prepare(Line("pbp", "Finds the fairway."))
    assert audio is not None and audio.sample_rate == 2  # the hedge answered for the stalled first


async def test_a_slow_request_isnt_killed_by_its_hedge():
    from commentator.models import Line

    # The first request is slow but working; the hedge sent after 0.1 s stalls. The slow one wins.
    tts = _StallingTTS(stall_calls={2}, delays={1: 0.15})
    speech = SpeechQueue(_fast_tts_cfg(hedge=0.1), tts)
    audio = await speech.prepare(Line("pbp", "Finds the fairway."))
    assert audio is not None and audio.sample_rate == 1 and tts.calls == 2


async def test_hedging_gives_up_at_the_deadline_with_two_requests_in_flight_at_most():
    import asyncio
    import time

    from commentator.models import Line

    tts = _StallingTTS(stall_calls=set(range(1, 100)))
    speech = SpeechQueue(_fast_tts_cfg(hedge=0.1, prepare=0.45), tts)
    started = time.monotonic()
    assert await speech.prepare(Line("pbp", "never")) is None
    assert time.monotonic() - started < 0.6
    assert tts.calls >= 4 and tts.max_active == 2  # kept re-hedging, never more than two at once
    await asyncio.sleep(0.01)  # let the cancellations land
    assert tts.active == 0  # every request was cancelled once it gave up


async def test_live_line_that_cant_be_voiced_in_time_is_dropped_not_played_late():
    import asyncio

    from commentator.models import Line

    played: list[str] = []

    async def rec_play(audio):
        played.append("x")

    tts = _StallingTTS(stall_calls={1})
    speech = SpeechQueue(_fast_tts_cfg(hedge=1.0, live=0.1), tts, player=rec_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "too late")])
    started = asyncio.get_running_loop().time()
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    assert asyncio.get_running_loop().time() - started < 0.5  # gave up at the live deadline, not 60 s
    assert played == []
    speech.say([Line("pbp", "on time")])  # the queue isn't wedged behind the stall
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert played == ["x"]


async def test_interrupt_cancels_a_stalled_synth_so_the_new_line_isnt_held_up():
    import asyncio
    import time

    from commentator.models import Line

    played: list[str] = []

    async def rec_play(audio):
        played.append("x")

    tts = _StallingTTS(stall_calls={1})
    speech = SpeechQueue(_fast_tts_cfg(hedge=30, live=30), tts, player=rec_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "stalls")])
    await asyncio.sleep(0.02)
    started = time.monotonic()
    speech.say([Line("pbp", "the next shot's call")], interrupt=True)
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 0.5 and played == ["x"]


async def test_a_new_shot_drops_waiting_lines_but_lets_the_one_on_air_finish():
    import asyncio

    from commentator.models import Line

    played: list[str] = []
    gate = asyncio.Event()

    async def rec_play(audio):
        played.append("start")
        await gate.wait()
        played.append("end")

    tts = _StallingTTS(stall_calls=set())
    speech = SpeechQueue(_fast_tts_cfg(hedge=30, live=30), tts, player=rec_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "on air"), Line("color", "old news"), Line("pbp", "older news")])
    while played != ["start"]:
        await asyncio.sleep(0.01)
    speech.drop_queued()
    gate.set()
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    assert played == ["start", "end"]   # the line on air finished, the two behind it never played
    speech.say([Line("pbp", "the new shot's call")])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert played == ["start", "end", "start", "end"]


async def test_a_line_counts_as_said_only_once_most_of_it_has_played():
    # Riviera, 2026-12-02: "I'm calling it in" was dropped unheard, and the booth later said
    # "You called Derek's putt in". A line's aired hooks fire only for what the room heard.
    import asyncio

    from commentator.models import Line, if_dropped, when_aired

    gate = asyncio.Event()

    async def rec_play(audio):
        await gate.wait()

    speech = SpeechQueue(_fast_tts_cfg(hedge=30, live=30), _StallingTTS(stall_calls=set()), player=rec_play,
                         stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    lines = [Line("pbp", "on air"), Line("color", "I'm calling it in.")]
    heard, dropped = [], []
    speech.say(lines)   # (hooked once queued, as the engine does: a line never queued counts as said)
    for line in lines:
        when_aired(line, lambda line=line: heard.append(line.text))
        if_dropped(line, lambda line=line: dropped.append(line.text))
    while speech._playing is None:
        await asyncio.sleep(0.01)
    assert heard == []   # not yet: it's still playing
    speech.drop_queued()
    gate.set()
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    assert heard == ["on air"] and dropped == ["I'm calling it in."]

    gate.clear()
    cut = Line("pbp", "A long line that the next swing cuts off well before its call at the end.")
    speech.say([cut])
    if_dropped(cut, lambda: dropped.append("cut"))
    while speech._playing is None or speech._playing.done():
        await asyncio.sleep(0.01)
    speech.interrupt()
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert dropped[-1] == "cut" and cut._speech == "dropped"


async def test_a_quit_on_a_new_tee_drops_only_the_lines_queued_since_the_hole_began(capsys):
    import asyncio

    from commentator.models import Line

    played: list[int] = []
    gate = asyncio.Event()

    async def rec_play(audio):
        played.append(1)
        await gate.wait()

    speech = SpeechQueue(_fast_tts_cfg(hedge=30, live=30), _StallingTTS(stall_calls=set()), player=rec_play,
                         stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "on air"), Line("color", "the ninth's wrap")])
    while played != [1]:
        await asyncio.sleep(0.01)
    mark = speech.exchange_mark()                 # the hole change
    speech.say([Line("pbp", "the tenth's intro"), Line("color", "the weather")])
    speech.drop_since(mark)                       # quit on the tenth tee
    gate.set()
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    speech.say([Line("pbp", "the closer")])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert capsys.readouterr().out.split("\n")[:3] == ["  [Nigel] on air", "  [Duke] the ninth's wrap",
                                                       "  [Nigel] the closer"]


async def test_a_new_shot_lets_an_aside_on_air_play_out_and_a_routine_call_waits_for_it():
    import asyncio

    from commentator.models import Line

    played: list[str] = []
    gate = asyncio.Event()

    async def rec_play(audio):
        played.append("start")
        await gate.wait()
        played.append("end")

    speech = SpeechQueue(_fast_tts_cfg(hedge=30, live=30), _StallingTTS(stall_calls=set()),
                         player=rec_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "the story"), Line("color", "the reply")], interrupt=True, banter=True)
    while played != ["start"]:
        await asyncio.sleep(0.01)
    speech.drop_queued()   # the next shot is struck mid-aside
    assert speech.banter_airing() and not speech.banter_held()   # a big moment could still cut this one
    waiting = asyncio.create_task(speech.wait_banter(5))
    gate.set()
    await waiting
    assert played == ["start", "end", "start", "end"] and not speech.banter_airing()   # both lines aired
    # Once it's done, a new shot drops what's waiting as before.
    gate.clear()
    speech.say([Line("pbp", "on air"), Line("color", "old news")])
    while played[-1] != "start":
        await asyncio.sleep(0.01)
    speech.drop_queued()
    gate.set()
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert played.count("start") == 3


async def test_live_lines_voice_in_parallel_so_a_stall_doesnt_delay_the_next():
    import asyncio
    import time

    from commentator.models import Line

    spoken: list[str] = []
    starts: list[float] = []

    class RecTTS(_StallingTTS):
        async def synthesize(self, text, voice, instructions=None):
            starts.append(time.monotonic())
            audio = await super().synthesize(text, voice, instructions)
            audio.samples = text  # tag the clip with its line so playback is visible
            return audio

    async def rec_play(audio):
        spoken.append(audio.samples)

    speech = SpeechQueue(_fast_tts_cfg(hedge=0.3, live=0.3), RecTTS(stall_calls={1}),
                         player=rec_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    started = time.monotonic()
    speech.say([Line("pbp", "stalls")])
    speech.say([Line("pbp", "next")])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert spoken == ["next"]
    assert starts[1] - started < 0.1  # "next" was voiced alongside the stall, not after its 0.3 s deadline


async def test_losing_a_line_drops_the_replies_in_its_exchange():
    import asyncio

    from commentator.models import Line

    played: list[str] = []

    async def rec_play(audio):
        played.append("x")

    speech = SpeechQueue(_fast_tts_cfg(hedge=1.0, live=0.1), _StallingTTS(stall_calls={1}),
                         player=rec_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "the setup line"), Line("color", "a reply to it")])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    speech.say([Line("pbp", "a new exchange")])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert played == ["x"]  # the reply went with its lost opener; the next exchange still plays


async def test_prepare_exchange_voices_in_parallel_and_cuts_at_the_first_failure():
    import time

    from commentator.models import Line

    lines = [Line("pbp", "one"), Line("color", "two"), Line("pbp", "three")]
    # Line two's first request stalls: every line is voiced at once, the stalled one is hedged, and
    # the whole exchange still lands.
    speech = SpeechQueue(_fast_tts_cfg(hedge=0.2), _StallingTTS(stall_calls={2}))
    started = time.monotonic()
    kept, audio = await speech.prepare_exchange(lines)
    assert kept == lines and len(audio) == 3
    assert time.monotonic() - started < 0.4  # one hedge, not three serial waits

    # Line two can't be voiced at all: the exchange is cut before it.
    speech = SpeechQueue(_fast_tts_cfg(hedge=1.0, prepare=0.1), _StallingTTS(stall_calls={2}))
    kept, audio = await speech.prepare_exchange(lines)
    assert kept == lines[:1] and len(audio) == 1


class _StreamingTTS:
    """A streaming cloud voice. Per call number: "stall" never sends a byte, "error" fails at once,
    "gap" sends a block then goes silent; anything else streams three 5-sample blocks."""

    remote = True
    concurrent = True
    stream_sample_rate = 10

    def __init__(self, plans=None):
        self.plans = plans or {}
        self.calls = 0
        self.active = 0

    async def synthesize(self, text, voice, instructions=None):
        raise AssertionError("streaming voice: whole-clip synth shouldn't be used")

    async def stream(self, text, voice, instructions=None):
        import asyncio

        import numpy as np

        self.calls += 1
        plan = self.plans.get(self.calls)
        self.active += 1
        try:
            if plan == "stall":
                await asyncio.sleep(60)
            if plan == "error":
                raise RuntimeError("HTTP 500")
            if plan == "endless":   # keeps trickling audio, never finishes
                while True:
                    yield np.full(5, 0.1, dtype="float32")
                    await asyncio.sleep(0.02)
            for i in range(3):
                yield np.full(5, 0.1, dtype="float32")
                if plan == "gap":
                    await asyncio.sleep(60)
                await asyncio.sleep(0.01)
        finally:
            self.active -= 1


class _Rows:
    def __init__(self):
        self.rows = []

    def write(self, row):
        self.rows.append(row)


def _stream_cfg(timeout=0.1, live=1.0, retries=1):
    cfg = Config()
    cfg.tts.first_audio_timeout_seconds = timeout
    cfg.tts.live_deadline_seconds = live
    cfg.tts.retries = retries
    return cfg


async def test_streamed_line_retries_once_when_the_first_request_sends_no_audio():
    import asyncio
    import time

    from commentator.models import Line

    played = []

    async def rec_play(audio):
        played.append((time.monotonic(), audio))
        await audio.finished.wait()

    tts = _StreamingTTS({1: "stall"})
    speech = SpeechQueue(_stream_cfg(), tts, player=rec_play, stopper=lambda: None)
    speech.usage = rows = _Rows()
    task = asyncio.create_task(speech.run())
    started = time.monotonic()
    speech.say([Line("pbp", "Finds the fairway.")])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert tts.calls == 2 and len(played) == 1
    assert played[0][0] - started < 0.3   # retried at the 0.1 s first-audio timeout, not the 1 s deadline
    assert played[0][1].seconds == 1.5 and played[0][1].ok   # the whole clip, 3 x 5 samples at 10 Hz
    await asyncio.sleep(0.01)
    assert tts.active == 0   # the stalled request was cancelled
    tts_rows = sorted((r for r in rows.rows if r["kind"] == "tts"), key=lambda r: r["attempt"])
    assert [(r["attempt"], r["outcome"]) for r in tts_rows] == [(1, "unanswered"), (2, "ok")]
    assert tts_rows[1]["audio_s"] == 1.5 and tts_rows[1]["first_audio_s"] is not None
    assert tts_rows[0]["est_cost_usd"] == 0
    aired = [r for r in rows.rows if r["kind"] == "line"]
    assert aired[0]["outcome"] == "aired" and aired[0]["streamed"] and aired[0]["wait_s"] < 0.3


async def test_streamed_line_gives_up_after_one_retry_and_retries_an_error_at_once():
    import asyncio
    import time

    from commentator.models import Line

    # Both requests stall: only one retry is sent, and the line is dropped at its deadline.
    tts = _StreamingTTS({1: "stall", 2: "stall", 3: "stall"})
    speech = SpeechQueue(_stream_cfg(timeout=0.05, live=0.3), tts)
    started = time.monotonic()
    ok, audio = await speech._synthesize(Line("pbp", "never"), time.monotonic() + 0.3, live=True)
    assert not ok and audio is None and tts.calls == 2
    assert time.monotonic() - started < 0.5
    await asyncio.sleep(0.01)
    assert tts.active == 0

    # A request that errors is retried straight away, without waiting out the first-audio timeout.
    tts = _StreamingTTS({1: "error"})
    speech = SpeechQueue(_stream_cfg(timeout=5), tts)
    started = time.monotonic()
    ok, audio = await speech._synthesize(Line("pbp", "retry"), time.monotonic() + 5, live=True)
    assert ok and tts.calls == 2 and time.monotonic() - started < 0.2
    await audio.finished.wait()


async def test_streamed_prepare_returns_the_whole_clip_and_a_broken_stream_fails():
    from commentator import speech as speech_mod
    from commentator.models import Line

    speech = SpeechQueue(_stream_cfg(), _StreamingTTS())
    audio = await speech.prepare(Line("pbp", "Ahead of time."))
    assert audio is not None and len(audio.samples) == 15 and audio.sample_rate == 10

    old = speech_mod._STREAM_GAP_SECONDS
    speech_mod._STREAM_GAP_SECONDS = 0.05
    try:
        speech = SpeechQueue(_stream_cfg(), _StreamingTTS({1: "gap"}))
        assert await speech.prepare(Line("pbp", "Cut short.")) is None
    finally:
        speech_mod._STREAM_GAP_SECONDS = old


async def test_interrupt_stops_the_downloads_of_streamed_lines_still_queued():
    import asyncio

    from commentator.models import Line

    async def stuck_play(audio):
        await asyncio.sleep(60)

    tts = _StreamingTTS({n: "endless" for n in range(1, 10)})
    speech = SpeechQueue(_stream_cfg(), tts, player=stuck_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "one"), Line("color", "two"), Line("pbp", "three")])
    await asyncio.sleep(0.1)
    assert tts.active == 3
    speech.interrupt()
    await asyncio.sleep(0.05)
    assert tts.active == 0 and speech.is_idle()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_streamed_prepare_gives_up_at_its_deadline_even_while_audio_trickles_in():
    import asyncio
    import time

    from commentator.models import Line

    tts = _StreamingTTS({1: "endless"})
    speech = SpeechQueue(_stream_cfg(), tts)
    started = time.monotonic()
    ok, audio = await speech._synthesize(Line("pbp", "slow"), time.monotonic() + 0.2)
    assert not ok and audio is None and time.monotonic() - started < 0.4
    await asyncio.sleep(0.01)
    assert tts.active == 0


async def test_streamed_clip_plays_as_it_arrives_and_an_interrupt_stops_it(monkeypatch, caplog):
    import asyncio
    import sys
    import time
    import types

    import numpy as np

    from commentator import speech as speech_mod
    from commentator.tts.base import StreamedAudio

    written, aborted, dry = [], [], set()

    class FakeStream:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def write(self, data):
            written.append(len(data))
            time.sleep(0.005)
            return len(written) in dry   # the card ran dry before this write

        def abort(self):
            aborted.append(True)

    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(OutputStream=FakeStream))
    monkeypatch.setattr(speech_mod, "_last_play_end", 0.0)   # long idle: lead silence first

    clip = StreamedAudio(100)
    clip.prebuffer = 0.3
    clip.push(np.zeros(20, dtype="float32"))
    playing = asyncio.create_task(speech_mod.play(clip))
    await asyncio.sleep(0.05)
    assert written == []   # 0.2 s in hand: still waiting for the 0.3 s head start
    clip.push(np.zeros(20, dtype="float32"))
    await asyncio.sleep(0.02)
    clip.push(np.zeros(10, dtype="float32"))   # arrives mid-playback
    clip.finish(True)
    await asyncio.wait_for(playing, 1)
    assert written[:2] == [60, 5] and sum(written) == 110 and not aborted   # 0.6 s lead, then 50 ms blocks
    assert clip.played == 50

    # A clip shorter than the head start plays once it's all in, and a dry card is counted.
    written.clear()
    dry.update({1, 3})   # the first write's flag is the stream starting up, not a gap
    clip = StreamedAudio(100)
    clip.prebuffer = 0.3
    clip.push(np.zeros(15, dtype="float32"))
    clip.finish(True)
    with caplog.at_level("INFO", logger="commentator.speech"):
        await asyncio.wait_for(speech_mod.play(clip), 1)
    assert sum(written) == 15 and "ran dry 1 time(s)" in caplog.text
    dry.clear()

    written.clear()
    clip = StreamedAudio(100)
    clip.push(np.zeros(10_000, dtype="float32"))   # 100 s of audio
    playing = asyncio.create_task(speech_mod.play(clip))
    await asyncio.sleep(0.05)
    playing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await playing
    await asyncio.sleep(0.05)
    assert aborted and len(written) < 50   # stopped within a block or two, not after 100 s
    assert speech_mod._aired_seconds(clip) < 1 < clip.seconds   # aired counts only what played


async def test_cloud_voice_without_prevoice_keeps_branch_text_and_voices_it_as_it_airs(tmp_path):
    from commentator.models import Line

    cfg = Config(log_dir=str(tmp_path))
    speech = SpeechQueue(cfg, _StreamingTTS())
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=speech, screen=None)
    assert speech.usage is engine.usage
    lines = [Line("pbp", "one"), Line("color", "two")]
    said = []
    speech.say = lambda ls, interrupt=False, deadline=None: said.append((ls, interrupt))
    speech.say_prepared_sequence = lambda items: said.append(("prepared", items))

    kept, audio = await engine._voice_ahead(lines)
    assert kept == lines and audio == [None, None] and speech.tts.calls == 0   # nothing voiced yet
    engine._air_exchange(list(zip(kept, audio)))
    assert said == [(lines, True)]

    cfg.tts.prevoice = True   # the old behavior: voiced ahead, played as prepared clips
    kept, audio = await engine._voice_ahead(lines)
    assert len(audio) == 2 and all(a is not None for a in audio)
    engine._air_exchange(list(zip(kept, audio)))
    assert said[-1][0] == "prepared"


def test_the_booth_checks_gspro_views_size_only_while_it_is_up_and_read(tmp_path):
    from types import SimpleNamespace

    size = [(3840, 2160)]
    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None,
                    screen=SimpleNamespace(view_size=lambda: size[0]))
    engine._health_checks("startup")
    engine.health.clear_verified(screen=engine._view_size())
    size[0] = (3450, 2160)
    engine._health_checks("round start")
    assert "3450x2160" in engine.health.get("changed.screen").message
    size[0] = None                                       # GSPro closed: nothing checked
    engine._health_checks("startup")
    assert engine.health.get("changed.screen")
    cfg.screen.ocr = False                               # nothing's read off the screen
    engine._health_checks("startup")
    assert engine.health.get("changed.screen") is None


def test_a_gspro_version_warning_saved_by_an_older_booth_is_cleared(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None)
    engine.health.raise_issue("changed.gspro_version", "warn", "GSPro's version changed", verify=True)
    engine._health_checks("startup")
    assert engine.health.get("changed.gspro_version") is None


def test_usage_prices_openai_cached_tokens_and_summarizes_voice_cost_and_latency(tmp_path):
    from commentator.usage import UsageLog, estimate_cost, summarize, tts_cost

    # OpenAI's prompt_tokens include the cached ones: 1M prompt with 800k cached is 200k full + 800k cached.
    cost = estimate_cost("gpt-6-luna", {"input_tokens": 1_000_000, "cache_read_tokens": 800_000,
                                        "service_tier": "default"})
    assert cost == pytest.approx(0.2 * 0.10 + 0.8 * 0.01)
    # Fast mode bills 2x; a row from before the tier was logged ran on the "fast" default.
    assert estimate_cost("gpt-6-luna", {"output_tokens": 1_000_000, "service_tier": "fast"}) == pytest.approx(1.0)
    assert estimate_cost("gpt-6-luna", {"output_tokens": 1_000_000}) == pytest.approx(1.0)
    assert estimate_cost("gpt-6-luna", {"output_tokens": 1_000_000, "service_tier": None}) == pytest.approx(0.5)
    # gpt-6.2-sol (opener/closer/chat) is priced, not logged at $0.
    assert estimate_cost("gpt-6.2-sol", {"input_tokens": 1_000_000, "cache_read_tokens": 500_000,
                                         "output_tokens": 100_000, "service_tier": "default"}) == pytest.approx(2.05)
    # Cache reads: 0.05x input on Opus/Sonnet 5.5, the standard 0.1x elsewhere.
    assert estimate_cost("claude-opus-5-5", {"cache_read_tokens": 1_000_000}) == pytest.approx(0.20)
    assert estimate_cost("claude-haiku-4-5-20251001", {"cache_read_tokens": 1_000_000}) == pytest.approx(0.10)
    assert tts_cost("gpt-4o-mini-tts", 100, 60) == pytest.approx(0.015)
    assert tts_cost("gpt-4o-mini-tts", 100, 0) == 0 and tts_cost("kokoro", 100, 60) == 0

    log = UsageLog(str(tmp_path))
    log.write({"kind": "tts", "provider": "openai", "model": "gpt-4o-mini-tts", "outcome": "ok",
               "first_audio_s": 0.4, "audio_s": 120, "est_cost_usd": 0.03})
    log.write({"kind": "tts", "provider": "openai", "model": "gpt-4o-mini-tts", "outcome": "unanswered",
               "first_audio_s": None, "audio_s": 0, "est_cost_usd": 0})
    log.write({"kind": "line", "outcome": "aired", "wait_s": 0.6, "audio_s": 60})
    log.write({"kind": "line", "outcome": "dropped", "reason": "no_voice"})
    log.write({"kind": "live", "provider": "openai", "model": "gpt-6-luna", "input_tokens": 1_000_000,
               "cache_read_tokens": 0, "output_tokens": 0, "latency_s": 1.0, "est_cost_usd": 0.0})
    out = summarize(str(tmp_path), weeks=1)
    row = out.splitlines()[1]
    assert "openai $0.20" in row       # recomputed at the fast tier: older OpenAI rows were logged at $0
    assert "$    0.03" in row and "2.0/1.0" in row and "1/2" in row and "0.40/0.40s" in row
    assert row.rstrip().endswith("1")  # one dropped line
    assert "Last night x 1 weeks: $0.23" in out


async def test_a_line_past_its_own_deadline_is_dropped():
    import asyncio
    import time

    from commentator.models import Line

    played: list[str] = []

    async def rec_play(audio):
        played.append("x")

    speech = SpeechQueue(_fast_tts_cfg(), _StallingTTS(), player=rec_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    speech.say([Line("pbp", "the ball already landed")], deadline=time.monotonic() - 0.1)
    speech.say([Line("pbp", "still in time")], deadline=time.monotonic() + 5)
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert played == ["x"]


async def test_say_prepared_sequence_plays_every_line_not_just_the_last():
    # Regression: looping say_prepared interrupts between lines and drops all but the last, which
    # silently truncated the hole wrap and would gut the multi-line closer. The sequence helper
    # interrupts once and feeds the whole exchange.
    import asyncio

    from commentator.models import Line
    from commentator.tts.base import TTS, Audio

    class InstantTTS(TTS):
        async def synthesize(self, text, voice, instructions=None):
            return Audio(samples=None, sample_rate=1)

    spoken: list[str] = []

    async def rec_play(audio):
        spoken.append("x")
        await asyncio.sleep(0.005)

    cfg = Config()
    speech = SpeechQueue(cfg, InstantTTS(), player=rec_play, stopper=lambda: None)
    clips = [(Line("pbp", f"line {i}"), Audio(samples=None, sample_rate=1)) for i in range(5)]
    task = asyncio.create_task(speech.run())
    speech.say_prepared_sequence(clips)
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert len(spoken) == 5  # all five played, not just the last


async def test_interrupt_mid_sequence_releases_the_synth_loop():
    # Regression: a plain interrupt landing mid-sequence must clear the sequencing token, or the synth
    # loop drops every ordinary line forever and the booth goes silent.
    import asyncio

    from commentator.models import Line
    from commentator.tts.base import TTS, Audio

    class InstantTTS(TTS):
        async def synthesize(self, text, voice, instructions=None):
            await asyncio.sleep(0.005)
            return Audio(samples=None, sample_rate=1)

    spoken: list[str] = []

    async def rec_play(audio):
        spoken.append("x")
        await asyncio.sleep(0.005)

    cfg = Config()
    speech = SpeechQueue(cfg, InstantTTS(), player=rec_play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    clips = [(Line("pbp", f"seq {i}"), Audio(samples=None, sample_rate=1)) for i in range(5)]
    speech.say_prepared_sequence(clips)
    await asyncio.sleep(0.008)
    speech.say([Line("pbp", "a later reaction")], interrupt=True)  # bumps generation mid-sequence
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    # The token must be released so ordinary lines are heard again.
    assert speech._sequencing is None
    speech.say([Line("pbp", "after")])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert "x" in spoken  # the post-interrupt line was synthesized and played, not dropped forever


# Exact OCR output captured from GSPro 3.1.x release frames (see data/screens/SOURCES.md).
def test_hud_parsers_on_real_ocr_output():
    from commentator.hud import (OcrItem, hole_key, is_lie_cell, parse_club, parse_hole_box, parse_lie,
                                 parse_player_box, parse_tiles)

    p = parse_player_box(["Mixtape_Golf", "4th (-1)", "Shot 4", "19.5 YDS", "▲4FT 6"])
    assert p["shot_number"] == 4 and p["score_to_par"] == "-1" and p["to_pin"] == "19.5 yards"
    assert parse_player_box(["Mixtape_Golf", "E", "Shot 1", "359.1 YDS", "5.0YDS"])["score_to_par"] == "E"
    # On the tee the score is bare, not bracketed: "+4" was read as no score at all.
    assert parse_player_box(["Drew", "+4", "Shot 1", "504.7 YDS", "OFT 4"])["score_to_par"] == "+4"
    assert parse_player_box(["Dan -1", "Shot 1", "300.6 YDS", "5.0 YDS"])["score_to_par"] == "-1"
    assert parse_player_box(["Mixtape_Golf", "3rd (E)", "Shot 3", "10 FT 8", "OFT O"])["to_pin"] == "10 feet 8 inches"
    assert parse_player_box(["MyGolfQuest", "2nd (E)", "Shot 2", "98.2 m", "50"])["to_pin"] == "98.2 metres"

    h = parse_hole_box(["10", "DPC Scottsdale", "PAR 4", "338 m"])
    assert h == {"hole_number": 10, "course": "DPC Scottsdale", "par": 4, "hole_length": "338 metres"}
    assert parse_hole_box(["Palmer Hills", "PAR 5", "504 YDS"])["hole_length"] == "504 yards"
    assert hole_key(Hud(par=4, hole_length="338 metres")) == "par 4 338 metres"

    assert parse_lie(["Green", "O0T"]) == "green"
    assert parse_lie(["Rough"]) == "rough"
    # GSPro 4's one-word headers (read off the 1280x720 practice tee), only as a whole item.
    assert parse_lie(["Total Spin", "Club Speed", "Semi"]) == "semi rough"
    assert parse_lie(["Total Spin", "Club Speed", "Pine"]) == "pine straw"
    assert parse_lie(["Total Spin", "Club Speed", "Timber"]) == "structure"
    assert parse_lie(["PINE COUNTRY CLUB!"]) is None
    assert is_lie_cell("Pine")

    # GSPro 3.59 (public beta): "Hole 2" over the course, "RIGHT HAND", feet and inches run together.
    assert parse_hole_box(["Hole 2", "Paynes Valley", "PAR 3", "153 YDS"])["hole_number"] == 2
    assert parse_hole_box(["Hole 2", "Paynes Valley", "PAR 3", "153 YDS"])["course"] == "Paynes Valley"
    assert parse_player_box(["Josh", "E", "28ft4"])["to_pin"] == "28 feet 4 inches"
    # The elevation's "0ft 0" ran into the distance: the inches stop at the next "ft".
    assert parse_player_box(["Josh", "E", "5ft 50ft 0"])["to_pin"] == "5 feet 5 inches"
    assert parse_club(["Driver", "RIGHT HAND"])["handed"] == "RH"

    # Two-column tiles come out of OCR as value, value, label, label; pairing is by position.
    items = [OcrItem("2.6 1-0", 1725, 115, 30), OcrItem("86.2", 1840, 115, 30),
             OcrItem("CLUB PATH", 1725, 141, 14), OcrItem("CARRY (game)", 1840, 141, 14),
             OcrItem("2.7 0", 1725, 184, 30), OcrItem("94.4", 1840, 184, 30),
             OcrItem("FACE to TARGET", 1725, 210, 14), OcrItem("CARRY (raw)", 1840, 210, 14)]
    assert parse_tiles(items) == {"club path": "2.6 1-0", "carry (game)": "86.2",
                                  "face to target": "2.7 0", "carry (raw)": "94.4"}


def test_read_hud_on_saved_frame():
    import pytest

    pytest.importorskip("rapidocr")
    from pathlib import Path

    frame = Path("data/screens/mix_h2_shot4_hud_t0220.png")
    if not frame.exists():
        pytest.skip("GSPro frames not downloaded")
    from PIL import Image

    from commentator.config import ScreenConfig
    from commentator.screen import Screen

    cfg = ScreenConfig()
    hud = Screen(cfg).read_hud(["player_box", "hole_box", "tiles", "lie"], Image.open(frame).convert("RGB"))
    assert (hud.shot_number, hud.score_to_par, hud.par, hud.lie) == (4, "-1", 5, "rough")
    assert hud.tiles["total length"] == "222.3"


def test_facts_describe_flight_and_count_streaks():
    from commentator.facts import history_facts, shot_facts

    facts = " ".join(shot_facts(Shot(club="7I", hla=-9.5, spin_axis=-26, carry=96.0, ball_speed=82)))
    assert "7-iron" in facts and "started well left" in facts and "curved hard left" in facts and "96 yards" in facts
    assert "mph" not in facts  # slow shots don't get a speed to misquote
    prior = [ShotRecord("Tony", Shot(club="DR", hla=4.1, carry=248), None, Hud(), []),
             ShotRecord("Tony", Shot(club="5I", hla=3.0, carry=180), None, Hud(), [])]
    hist = " ".join(history_facts("Tony", prior))
    assert "Tony's 3rd shot today" in hist and "last 2 full shots before this one all started right" in hist
    assert "180 yards" in hist
    prior[1].carry_game = 191.4   # GSPro's carry for the conditions replaces the launch monitor's
    assert "191 yards" in " ".join(history_facts("Tony", prior)) and "180" not in " ".join(history_facts("Tony", prior))
    # A chip: no start line or curve, and it neither breaks nor joins the streak, nor hears it
    chip = Shot(club="LW", hla=-6, spin_axis=-20, carry=18.0)
    assert "started" not in " ".join(shot_facts(chip, chip=True)) and "curved" not in " ".join(shot_facts(chip, chip=True))
    prior.append(ShotRecord("Tony", chip, None, Hud(), [], to_pin_before="21.5 yards"))
    hist = " ".join(history_facts("Tony", prior))
    assert "last 2 full shots before this one all started right" in hist and "lob wedge" not in hist
    assert "started right" not in " ".join(history_facts("Tony", prior, chip=True))


def test_moment_facts_tally_the_round_only_once_a_moment_repeats():
    from commentator.facts import gimme_edge, lie_cost_fact, moment_facts

    assert gimme_edge(1.22 + 2 / 36, 1.22) and not gimme_edge(1.22 + 4 / 36, 1.22) and not gimme_edge(1.2, 1.22)
    putt = lambda **kw: ShotRecord("Tony", Shot(club="PT"), None, Hud(), [], **kw)
    rnd = [putt(cup="lip_out"), putt(cup="lip_out", mulligan=True), putt(gimme_edge=True)]
    before = " ".join(moment_facts("Tony", rnd, putt=True, at_edge=True))
    assert "Optional colour" in before and "1 lip-out earlier this round" in before and "2 times this round" in before
    assert moment_facts("Tony", rnd[:2], putt=True, at_edge=True)[1:] == []   # a first near miss isn't a tally
    assert moment_facts("Tony", [], putt(cup="lip_out")) == []                 # nor is a first lip-out
    assert "Tony's 2nd lip-out this round" in moment_facts("Tony", rnd, putt(cup="lip_out"))[0]
    assert "flier" in lie_cost_fact("rough", (57, 98)) and "heavy" in lie_cost_fact("deep rough", (53, 80))
    assert lie_cost_fact("sand", (100, 93)) is None and lie_cost_fact("rough", None) is None


def test_grounding_rejects_invented_numbers_counts_and_outcomes():
    from commentator.grounding import check_line
    # A live putt reaction with no result from the log can't say it dropped.
    unknown = "Whether the putt went in is not known: don't say it dropped, went in or missed."
    assert not check_line("A gentle touch, and it drops for par.", unknown, "").ok
    assert check_line("A gentle touch, and it drops for par.", "The putt went in the hole: holed.", "").ok
    assert check_line("It drops onto the green.", "The ball is now on the green.", "").ok
    assert check_line("It rolls in the rough.", "The ball is now in the rough.", "").ok
    # A decimal comma (French, Spanish...) is one number, not two.
    assert check_line("Il reste 7,5 pieds pour le putt.", "To the pin: 7.5 feet.", "").ok
    assert not check_line("Il reste 9,5 pieds pour le putt.", "To the pin: 7.5 feet.", "").ok

    facts = "Player: Tony\nClub: 7-iron. Carry: 96 yards.\nWhere the ball finished: not known.\nThis is Tony's 2nd shot today."
    league = "points: 31\nhandicap: 12.0"
    assert check_line("Tony carries it 96, and his team sits on 31 points.", facts, league).ok
    assert not check_line("A long putt from 25 feet.", facts, league).ok
    assert not check_line("That's three in a row for Big T.", facts, league).ok
    assert check_line("That's two shots tonight for Tony.", facts, league).ok
    assert not check_line("And it's found the water.", facts, league).ok
    assert not check_line("Tony finds the fairway.", facts, league).ok  # finish unknown
    # Spelled-out numbers get the same rounding tolerance as digits: a yardage may be rounded, but a
    # far-off number is still invented.
    close = "Player: Tony\nThe pin is 18.7 yards away."
    assert check_line("Nineteen yards to the pin.", close, "").ok
    assert not check_line("Thirty yards to the pin.", close, "").ok
    in_rough = facts + "\nThe ball is now in the rough."
    assert check_line("Missed the fairway, Big T just bought the first round.", in_rough, league).ok
    assert check_line("A rough swing thought from Tony.", facts, league).ok
    assert not check_line("Tony finds the middle of the fairway.", in_rough, league).ok
    assert check_line("Tony finds the rough.", in_rough, league).ok
    assert not check_line("Sarah taps in for par.", facts, league).ok
    # A round's results are counted in the plural; "a bogey" is backed by "bogeys", not by nothing.
    card = "Shed Heads: net even. Holes: a birdie (8), bogeys (3, 5, 9)."
    assert check_line("A birdie on eight, though a bogey at the last.", card, "", mode="round").ok
    assert not check_line("An eagle on the fourth.", card, "", mode="round").ok
    # Text-only pre-shot line (seen_image=False): a current-lie mention stands by any synonym (facts say
    # "sand", the line "bunker"), but a hazard it never saw is still a guess.
    from_sand = "Player: Tony\nLie: the ball lies in the sand.\nTo the pin: 25 yards."
    assert check_line("Out of the bunker now, 25 to the flag.", from_sand, "", mode="preshot", seen_image=False).ok
    assert not check_line("Careful of the water long.", from_sand, "", mode="preshot", seen_image=False).ok
    assert check_line("And it's found the water.", facts + '\nOn-screen shot result: "Water Hazard"', league).ok
    assert check_line("Those two have a rivalry brewing.", facts, league).ok
    hook = "Club: 8-iron. The ball started a little left and curved gently left."
    assert not check_line("Lovely soft fade from Mike.", hook, league).ok
    assert check_line("Lovely little draw from Mike.", hook, league).ok
    with_history = hook + "\nMike's previous full shot: driver. The ball started a little right and curved gently right."
    assert check_line("Lovely little draw from Mike.", with_history, league).ok


def test_repeats_flags_copied_phrases_only():
    from commentator.grounding import repeats

    earlier = ["Mike steps up and absolutely leans on that, 296 in the air."]
    assert repeats("Sarah steps up and absolutely leans on that one.", earlier) is not None
    assert repeats("Sarah steps up and makes it look easy.", earlier) is None


def test_flight_and_preshot_modes():
    from commentator.grounding import check_line

    facts = "The ball is in the air right now. It has not landed.\nThe ball started well left and curved hard left."
    assert not check_line("And that's landed on the green.", facts, "", mode="flight").ok
    assert not check_line("Heading for the water left.", facts, "", mode="flight").ok  # never saw the hole
    assert check_line("Heading for the water left.", facts, "", mode="flight", seen_image=True).ok
    assert not check_line("That's in the water.", facts, "", mode="flight", seen_image=True).ok
    assert check_line("Needs to turn back now, this is drifting.", facts, "", mode="flight").ok
    assert not check_line("Fading right into the desert.", facts, "", mode="flight", seen_image=True).ok
    assert check_line("Fading right toward the desert.", facts, "", mode="flight", seen_image=True).ok
    straight = "The ball is in the air right now. It has not landed.\nThe ball started on line and flew fairly straight."
    assert check_line("That's tracking beautifully down the middle of the fairway.", straight, "", mode="flight").ok
    assert not check_line("That's landed in the middle of the fairway.", straight, "", mode="flight").ok
    assert not check_line("It finds the fairway.", straight, "", mode="flight").ok
    assert not check_line("That one's on the green.", straight, "", mode="flight").ok
    assert check_line("Hanging in the air over the fairway, lovely.", straight, "", mode="flight").ok
    pre = "The ball currently lies in the rough.\nThe pin is 84.8 yards away."
    assert not check_line("He has to avoid the bunkers left.", pre, "", mode="preshot").ok
    assert check_line("He has to avoid the bunker short right.", pre, "", mode="preshot", seen_image=True).ok
    assert check_line("Mike's in the rough with 85 to the flag.", pre, "", mode="preshot").ok
    assert check_line("He needs to find the green from here.", pre, "", mode="preshot").ok
    sand = "The ball currently lies in the sand."
    assert check_line("Sarah lies in the sand.", sand, "", mode="preshot", seen_image=True).ok
    assert check_line("Sarah's ball is in the sand.", "The ball is now in the sand.", "").ok


def test_a_general_plural_of_a_hazard_the_facts_name_once_stands():
    from commentator.grounding import check_line

    # "Stay out of the trees" or "the bunkers on this course" is ordinary golf talk, not a count, so
    # one feature in the facts backs the plural on air - and the plural in the facts backs the singular.
    one = ("Lie: fairway. 145 yards to the pin.\n"
           "Hole layout: a bunker right, about 20 to 40 yards out; a tree close to the left.")
    assert check_line("Those bunkers make distance control crucial.", one, "", mode="preshot").ok
    assert check_line("Keep it out of the trees here.", one, "", mode="preshot").ok
    assert check_line("Mind that bunker.", "Hole layout: bunkers short of the green.", "", mode="preshot").ok
    # Still a guess when the facts name no such feature at all.
    assert not check_line("Keep it out of the trees here.", "Lie: fairway. 145 yards to the pin.", "",
                          mode="preshot").ok


def test_flight_projection_facts():
    from commentator.facts import flight_facts, to_yards

    assert round(to_yards("98.2 metres"), 1) == 107.4 and round(to_yards("10 feet 8 inches"), 2) == 3.56
    assert "short of the pin" in " ".join(flight_facts(Shot(club="9I", carry=95, hla=0), "107.4 yards"))
    assert "past the pin" in " ".join(flight_facts(Shot(club="9I", carry=120, hla=0), "107.4 yards"))
    # Bands, not a yardage the booth would read out mid-flight
    sand = " ".join(flight_facts(Shot(club="PW", carry=136, hla=0), "120 yards", 0.8, "sand")[-1:])
    assert "a little short of the pin" in sand and not re.search(r"\d", sand)
    assert "well short of the pin" in " ".join(flight_facts(Shot(club="9I", carry=88, hla=0), "107 yards"))
    # Aimed right of the flag to draw it back: the start line is from the aim, and the shape is told
    # against the flag
    draw = Shot(club="7I", carry=160, hla=0, spin_axis=-12, total_spin=6500)
    aimed = " ".join(flight_facts(draw, "160 yards", aim=(47, 339)))
    assert "started on the line the player aimed" in aimed
    assert "started right of the flag and is curving back toward it, on course" in aimed
    assert "the shape the player set up for" in aimed
    assert "curving away to the left" in " ".join(flight_facts(draw, "160 yards"))
    fade = " ".join(flight_facts(replace(draw, hla=4, spin_axis=10), "160 yards"))
    assert "started right of the flag and is curving further right" in fade and "set up for" not in fade
    assert "flag" not in " ".join(flight_facts(draw, "400 yards"))   # out of reach: no shape against the flag
    assert "around the pin" in " ".join(flight_facts(Shot(club="GW", carry=86.4, hla=0.8), "84.8 yards"))
    assert "out of reach" in " ".join(flight_facts(Shot(club="DR", carry=240, hla=0), "504.2 yards"))


async def test_flight_line_interrupts_and_beats_reaction(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    cfg.commentary.preshot_rate = 1.0

    class PhaseLLM(LLMClient):
        async def complete_json(self, system, user, schema, images=None):
            kind = "flight" if user.startswith("IN FLIGHT") else "pre" if user.startswith("PRE-SHOT") else "after"
            return LLMResult(text=json.dumps({"lines": [{"speaker": "pbp", "text": f"{kind} call"}]}))

    llm = PhaseLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=ReplaySource("data/flight_test.jsonl", speed=1e6), live_llm=llm, segment_llm=llm,
                    speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0), await_preshot=True)
    await engine.run()
    said = [l.split(": ", 1)[1] for l in next(tmp_path.glob("transcript-*")).read_text().splitlines()]
    first_shot = said[: said.index("after call") + 1]
    assert first_shot == ["pre call", "flight call", "after call"]
    assert len(engine.flight_latencies) == 4


@pytest.mark.parametrize("late, from_files", [(8, False), (1, True)])
async def test_a_shot_delivered_after_the_ball_landed_gets_no_flight_call(tmp_path, late, from_files):
    from commentator.models import ShotEvent

    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    cfg.commentary.preshot_rate = 1.0

    class PhaseLLM(LLMClient):
        async def complete_json(self, system, user, schema, images=None):
            kind = "flight" if user.startswith("IN FLIGHT") else "pre" if user.startswith("PRE-SHOT") else "after"
            return LLMResult(text=json.dumps({"lines": [{"speaker": "pbp", "text": f"{kind} call"}]}))

    class SavedAtRest:
        """GSPro 3.59's saved shot: snapshotted in the air, delivered once the ball stopped."""
        on_impact = None

        def __init__(self, inner):
            self.inner = inner

        async def events(self):
            async for ev in self.inner.events():
                if isinstance(ev, ShotEvent):
                    self.on_impact(ev)
                    ev.impact_at -= late
                    ev.landed = from_files
                yield ev

    llm = PhaseLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=SavedAtRest(ReplaySource("data/flight_test.jsonl", speed=1e6)), live_llm=llm,
                    segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0), await_preshot=True)
    await engine.run()
    said = [l.split(": ", 1)[1] for l in next(tmp_path.glob("transcript-*")).read_text().splitlines()]
    assert "after call" in said and "flight call" not in said
    assert engine.flight_latencies == []


@pytest.mark.parametrize("launch, calls", [(None, 4), (1.5, 0)])
async def test_a_monitor_that_sends_no_carry_gets_flight_calls_unless_launched_near_flat(tmp_path, launch, calls):
    import dataclasses
    from commentator.models import ShotEvent

    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    cfg.commentary.preshot_rate = 1.0

    class PhaseLLM(LLMClient):
        async def complete_json(self, system, user, schema, images=None):
            kind = "flight" if user.startswith("IN FLIGHT") else "pre" if user.startswith("PRE-SHOT") else "after"
            return LLMResult(text=json.dumps({"lines": [{"speaker": "pbp", "text": f"{kind} call"}]}))

    class NoCarry:
        """springbok's connector: GSPro gets the ball numbers with a carry of 0."""
        def __init__(self, inner):
            self.inner = inner

        async def events(self):
            async for ev in self.inner.events():
                if isinstance(ev, ShotEvent):
                    ev.shot = dataclasses.replace(ev.shot, carry=0.0, vla=launch or ev.shot.vla)
                yield ev

    llm = PhaseLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=NoCarry(ReplaySource("data/flight_test.jsonl", speed=1e6)), live_llm=llm,
                    segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0), await_preshot=True)
    await engine.run()
    said = [l.split(": ", 1)[1] for l in next(tmp_path.glob("transcript-*")).read_text().splitlines()]
    assert said.count("flight call") == calls and len(engine.flight_latencies) == calls
    assert all(not row[0] for row in engine.store.db.execute("SELECT carry_raw FROM shots"))   # never stored as measured


async def test_the_impact_snapshot_ends_the_setups_moment(tmp_path):
    import dataclasses
    from commentator.models import ShotEvent
    from commentator.models import Shot
    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=ReplaySource("data/flight_test.jsonl"),
                    live_llm=None, segment_llm=None, speech=None, rng=random.Random(0))
    preshot = asyncio.create_task(asyncio.sleep(10))
    engine._preshot_task, seq = preshot, engine._shot_seq
    engine._struck_at = 0.0
    engine._capture_impact(ev := ShotEvent(shot=Shot()))
    await asyncio.sleep(0)
    assert preshot.cancelled() and engine._shot_seq == ev.impact_seq == seq + 1
    assert engine._struck_at > 0   # a ball struck, even if its data never comes: not idle for an install
    # A ball struck before this one is handled: this one is superseded and stays behind it.
    engine._capture_impact(newer := ShotEvent(shot=Shot()))
    engine._preshot_task = asyncio.create_task(asyncio.sleep(10))
    await engine.handle_shot(dataclasses.replace(ev, shot=Shot(ball_speed=120.0, vla=14.0, carry=180.0)))
    assert engine._shot_seq == newer.impact_seq == seq + 2 and not engine._preshot_task.cancelled()
    engine._preshot_task.cancel()


async def test_a_reaction_written_after_a_newer_shot_was_hit_is_not_aired(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    cfg.commentary.preshot_rate = 1.0
    holder = {}

    class SupersedingLLM(LLMClient):
        async def complete_json(self, system, user, schema, images=None):
            if any(k in user for k in ("React to this shot", "routine shot", "This is a big moment")):   # the live reaction: the next ball is struck while it's out
                holder["e"]._shot_seq += 1
                holder["reactions"] = holder.get("reactions", 0) + 1
                return LLMResult(text=json.dumps({"lines": [{"speaker": "pbp", "text": "stale reaction"}]}))
            kind = "flight" if user.startswith("IN FLIGHT") else "pre" if user.startswith("PRE-SHOT") else "after"
            return LLMResult(text=json.dumps({"lines": [{"speaker": "pbp", "text": f"{kind} call"}]}))

    llm = SupersedingLLM(cfg.llm.live)
    engine = holder["e"] = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                                  source=ReplaySource("data/flight_test.jsonl", speed=1e6), live_llm=llm,
                                  segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0),
                                  await_preshot=True)
    await engine.run()
    said = [x.split(": ", 1)[1] for x in next(tmp_path.glob("transcript-*")).read_text().splitlines()]
    assert "flight call" in said and "stale reaction" not in said
    assert holder["reactions"] > 0


def test_projection_picks_outcomes_for_flight_test_scenarios():
    from commentator.flight_pick import Hazard, project

    # A: wedge from 84.8 yards, carrying 86.4 on line -> on target on flat ground; from the rough to a
    # pin 4.8 yards uphill it carried short but rolled to 10 feet, so with roll-out it's not "short"
    wedge = Shot(club="GW", carry=86.4, hla=0.8, spin_axis=2)
    assert project(wedge, "84.8 yards", []).outcome == "on_target"
    assert project(wedge, "84.8 yards", [], carry_factor=0.94, elevation_yards=4.8).outcome == "on_target"
    # Elevated tee (pin ~16 yards below): a ball whose flat carry reads a touch shy of the
    # elevation-adjusted pin finishes pin high, not short, because a downhill ball runs past its
    # flat carry. The widened dead-band keeps the booth from confidently calling it short.
    downhill = Shot(club="7I", carry=168, hla=0.0, spin_axis=0)
    assert project(downhill, "196 yards", [], elevation_yards=-16.4).outcome == "on_target"
    # B: par 5 drive starting left and hooking, penalty area down the left -> trouble. A penalty area
    # runs down the side, so it's in play even without a distance; a bunker the model couldn't place
    # at a distance is not (it's as likely beside the green), so that drifts to a plain side call.
    left_pen = [Hazard("penalty area", "left", None, None)]
    assert project(Shot(club="DR", carry=240, hla=-10, spin_axis=-30), "504.2 yards", left_pen).outcome == "left_trouble"
    vague_bunker = [Hazard("bunker", "left", None, None)]
    assert project(Shot(club="DR", carry=240, hla=-10, spin_axis=-30), "504.2 yards", vague_bunker).outcome == "left"
    # C: drive starting right and slicing, nothing mapped on the right -> plain right
    lake_left = [Hazard("water", "left", 200, 280)]
    assert project(Shot(club="DR", carry=235, hla=3.5, spin_axis=16), "338.4 metres", lake_left).outcome == "right"
    # D: 9-iron, 103 yards raw at a 98.2-metre (107-yard) pin. From a clean lie that's on target,
    # but it was hit from desert sand: GSPro gave it 0.91 of that carry and it finished ~10 m short.
    d = Shot(club="9I", carry=103.2, hla=-0.6, spin_axis=-2)
    assert project(d, "98.2 metres", []).outcome == "on_target"
    assert project(d, "98.2 metres", [], carry_factor=0.9).outcome == "short"
    # Short and long only make sense when the green is in range
    assert project(Shot(club="9I", carry=90, hla=0), "107 yards", []).outcome == "short"
    assert project(Shot(club="9I", carry=125, hla=0), "107 yards", []).outcome == "long"
    # Trouble out of carry range isn't called
    far = [Hazard("water", "left", 280, 320)]
    assert project(Shot(club="DR", carry=200, hla=-4, spin_axis=-15), "400 yards", far).outcome == "left"
    # E: aimed right of the flag to play a draw: started on the aim and drew back to the pin. With the
    # green out of reach the spot aimed at is the target, so the same draw is a miss left of it.
    draw = Shot(club="7I", carry=160, hla=0, spin_axis=-12, total_spin=6500)
    assert project(draw, "160 yards", []).outcome == "left"
    assert project(draw, "160 yards", [], aim=(47, 339)).outcome == "on_target"
    assert project(draw, "260 yards", [], aim=(47, 339)).outcome == "left"
    # F: a click about 85 yards out with the pin at 130 is a layup or a way out: no length call off the
    # pin, and a pre-written line that has it going at the flag is dropped for the live call.
    from commentator.flight_pick import FlightPlan, pick_line
    layup = Shot(club="9I", carry=105, hla=0, spin_axis=0)
    assert project(layup, "130 yards", []).outcome == "short"
    assert project(layup, "130 yards", [], aim=(0, 100)).outcome == "on_target"
    plan = FlightPlan(player=None, to_pin="130 yards", lines={"on_target": "Right at the flag!", "short": "Short."})
    assert pick_line(plan, layup, "130 yards", aim=(0, 100)) is None
    plan.lines["on_target"] = "Straight at the flagstick."
    assert pick_line(plan, layup, "130 yards", aim=(0, 100)) is None
    plan.lines["on_target"] = "Back in play."
    assert pick_line(plan, layup, "130 yards", aim=(0, 100)) == ("on_target", "Back in play.")
    # G: a layup heading at its spot takes the layup line, a miss off it still the side call
    plan.lines.update(layup="Laying it up to his number.", right="Leaking right.")
    assert pick_line(plan, layup, "130 yards", aim=(0, 100)) == ("layup", "Laying it up to his number.")
    assert pick_line(plan, replace(layup, hla=12), "130 yards", aim=(0, 100))[0] == "right"
    assert pick_line(plan, layup, "130 yards")[0] == "short"   # no click short of the green: not a layup
    # H: aimed right, drawing back onto the flag's line takes the coming-back line, even a touch long;
    # the same draw aimed at the flag (curving away) or a big miss long doesn't
    plan = FlightPlan(player=None, to_pin="160 yards", lines={"coming_back": "Working back to the flag.",
                                                              "on_target": "Dead on it.", "left": "Pulled.",
                                                              "long": "Too much club."})
    assert pick_line(plan, draw, "160 yards", aim=(47, 339)) == ("coming_back", "Working back to the flag.")
    assert pick_line(plan, draw, "155 yards", aim=(47, 339))[0] == "coming_back"
    assert pick_line(plan, draw, "160 yards")[0] == "left"
    assert pick_line(plan, draw, "125 yards", aim=(47, 339))[0] == "long"
    del plan.lines["coming_back"]
    assert pick_line(plan, draw, "160 yards", aim=(47, 339)) == ("on_target", "Dead on it.")


async def test_impact_uses_preshot_plan_without_a_model_call(tmp_path):
    if not os.path.isfile("data/screens/mgq_h10_tee_distance_markers_t0272.png"):
        pytest.skip("GSPro frames not downloaded (the hazard read needs the screenshot)")
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    cfg.commentary.preshot_rate = 0.0  # plans are still built when no setup line is spoken
    calls: list[str] = []

    class PlanLLM(LLMClient):
        async def complete_json(self, system, user, schema, images=None):
            calls.append(user.split(".", 1)[0])
            # The pre-shot is three calls now: hazards, branches (flight lines), and the spoken line. All
            # start with PRE-SHOT, so check HAZARDS then BRANCHES before the plain line call.
            if "HAZARDS" in user:
                return LLMResult(text=json.dumps(
                    {"hazards": [{"kind": "penalty area", "side": "left", "from_yards": None, "to_yards": None}]}))
            if "BRANCHES" in user:
                n = sum(1 for c in calls if c == "PRE-SHOT BRANCHES")  # fresh per shot; identical lines trip the repeat guard
                lines = {k: None for k in ("on_target", "short", "long", "left", "right", "left_trouble", "right_trouble")}
                lines.update(on_target=f"Right at it {n}, looks good.", left=f"Pulled {n}, drifting left.",
                             left_trouble=f"Bending left {n}, into dangerous country.", right=f"Leaking {n} right now.",
                             short=f"Needs {n} legs.", long=f"Too {n} much club.")
                reactions = {k: f"Settled {n} in the {k}." for k in ("green", "fairway", "rough", "sand")}
                return LLMResult(text=json.dumps({"flight_lines": lines, "reaction_lines": reactions}))
            if user.startswith("PRE-SHOT"):  # the spoken line call
                return LLMResult(text=json.dumps({"lines": []}))
            return LLMResult(text=json.dumps({"lines": [{"speaker": "color", "text": "After it landed."}]}))

    llm = PlanLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=ReplaySource("data/flight_test.jsonl", speed=1e6), live_llm=llm, segment_llm=llm,
                    speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0), await_preshot=True)
    await engine.run()
    said = (next(tmp_path.glob("transcript-*")).read_text())
    # Scenario A: rough plus a pin 4.8 yards uphill. This older-GSPro frame kept 0.96 of its carry and
    # rolled to 10 feet, but the league's measured rough default (0.90) projects it short.
    assert "Needs 1 legs." in said
    assert "into dangerous country" in said  # scenario B: the left_trouble branch, generic (text-only)
    assert "right now." in said  # scenario C
    assert "IN FLIGHT" not in calls
    assert engine.stats["flight_planned"] == 4
    assert max(engine.flight_latencies) < 0.5


def test_carry_model_penalties_depend_on_the_shot():
    from commentator.carry_model import CarryModel

    m = CarryModel()
    assert m.factor("fairway", 150) == 1.0 and m.factor(None, 150) == 1.0
    assert m.factor("concrete", 150) == 1.0 and m.factor("pine straw", 150) == 0.93
    # Same Sand surface, very different penalty: a greenside splash vs a full fairway-bunker shot.
    assert m.factor("sand", 13) == 0.74 and m.factor("sand", 160) == 0.90
    assert 0.78 < m.factor("sand", 50) < 0.79  # greenside bunkers play shorter than fairway ones
    assert m.factor("deep rough", 100) == m.factor("deep rough", 170) == 0.69


def test_carry_model_defaults_cover_rough_like_lies_and_a_low_launch():
    from commentator.carry_model import CarryModel

    m = CarryModel()
    # GSPro treats dirt and leaves like rough, and semi rough as a light rough.
    assert m.penalty("dirt", 150) == m.penalty("leaves", 150) == m.penalty("rough", 150) == 0.93
    assert m.penalty("semi rough", 150) == 0.98
    # A low launch out of rough-like lies keeps less; a typical or high one keeps the measured default.
    assert m.penalty("rough", 150, 20) == m.penalty("rough", 150, 40) == 0.93
    assert 0.77 < m.penalty("rough", 150, 3) < 0.78
    assert 0.87 < m.penalty("rough", 150, 10) < 0.88
    assert 0.20 < m.penalty("deep rough", 120, 0) < 0.21
    assert m.penalty("deep rough", 120, 30) == 0.69
    assert m.penalty("semi rough", 150, 0) == 0.98 and m.penalty("sand", 150, 0) == m.penalty("sand", 150)


def test_carry_model_checks_a_shot_against_its_prediction():
    from commentator.carry_model import CarryModel

    m = CarryModel(course_altitude_ft={"Denver CC": 5000})
    assert m.baseline("Denver CC") == 1.1 and m.baseline("Hill Top") == 1.0
    # Within 5% of the prediction (150 x 1.1 x 0.93 = 153.5 out of Denver's rough): nothing to say.
    assert m.check("rough", 150, 158, "Denver CC", 25, "gspro") is None
    line = m.check("rough", 150, 120, "Denver CC", 25, "gspro")
    assert "carried 120 yd level from rough, predicted 153 yd (150 yd GSPro raw x 1.023), -22% off" in line
    assert "[launch 25.0 deg, course Denver CC]" in line
    assert "+11% off" in m.check("fairway", 200, 222)   # a clean lie checks the course's altitude alone
    assert m.check("rough", 5, 1) is None and m.check("rough", 150, None) is None
    assert m.check("tee", 100, 105) is None and m.check("tee", 100, 95) is None   # 5% off exactly
    assert CarryModel({"Deep": -50000}).check("tee", 100, 100, "Deep") is None   # no prediction


def test_course_altitude_flies_each_shot_by_its_ball_numbers():
    from commentator import ball_flight
    from commentator.carry_model import CarryModel

    m = CarryModel(course_altitude_ft={"Denver CC": 5000, "Sea": 0})
    drive, iron = Shot(ball_speed=150, vla=11, total_spin=2700, spin_axis=0), Shot(ball_speed=120, vla=16, total_spin=7000, spin_axis=0)
    low = Shot(ball_speed=110, vla=3, total_spin=5000, spin_axis=0)   # kept up by its spin: thin air lifts it less
    assert 1.04 < m.baseline("Denver CC", shot=drive) < 1.06 < 1.08 < m.baseline("Denver CC", shot=iron) < 1.10
    assert m.baseline("Denver CC", shot=low) < 0.95
    assert m.baseline("Sea", shot=iron) == 1.0
    # Without usable ball numbers (none, or launched below level): the flat 2% per 1,000 ft.
    assert m.baseline("Denver CC", shot=Shot()) == m.baseline("Denver CC", shot=replace(drive, vla=-2)) == 1.1
    assert m.baseline("Denver CC", shot=replace(drive, spin_axis=None)) == 1.1
    assert m.factor("tee", 200, "Denver CC", 11, "lm", drive) == m.baseline("Denver CC", shot=drive)
    assert "x 1.086" in m.check("fairway", 166, 150, "Denver CC", 16, "gspro", iron)
    assert 240 < ball_flight.carry_yards(150, 11, 2700) < 252
    no_spin = [ball_flight.altitude_factor(150, 12, 0, axis, 5000) for axis in (0, 90)]
    assert no_spin[0] == no_spin[1]   # no spin, no lift: its axis means nothing
    assert ball_flight.altitude_factor(145, 0.04, 2800, 0, 5000) < 0.6
    assert ball_flight.altitude_factor(145, 12, -1, 0, 5000) is None is ball_flight.altitude_factor(145, 12, 2800, float("nan"), 5000)   # barely launched, still flown



def test_the_flight_gives_its_hang_time_curve_and_height_on_the_way():
    from commentator import ball_flight
    from commentator.flight import point_at

    fade = ball_flight.flight(150, 11, 2700, 5)
    assert fade.carry_yd == pytest.approx(ball_flight.carry_yards(150, 11, 2700, 5))
    assert 6 < fade.hang_s < 7 and fade.lateral_yd > 5
    assert ball_flight.flight(150, 11, 2700, -5).lateral_yd == pytest.approx(-fade.lateral_yd)
    height, out, landed = fade.at(fade.hang_s / 2)
    assert height > 50 and 0 < out < fade.carry_yd and not landed
    assert fade.at(fade.hang_s + 1) == (0.0, fade.carry_yd, True)
    # A tree hit's height comes from it; with no spin axis to fly it, from the rough model
    p = point_at(150, 11, 2700, 5, 200, 2.0)
    assert (p.height_ft, p.out_yd) == pytest.approx(fade.at(2.0)[:2])
    assert point_at(150, 11, 2700, None, 200, 2.0).height_ft != pytest.approx(p.height_ft)
    assert ball_flight.flight(150, ball_flight.MIN_LAUNCH - 0.5, 2700, 0) is None   # GSPro flies those differently
    assert ball_flight.flight(150, 11, None, 0) is None is ball_flight.flight(150, 11, -1, 0)


def test_the_projection_lands_the_ball_off_its_line_where_gspros_flight_does():
    import math
    from commentator import ball_flight
    from commentator.flight_pick import START_LINE_SHARE, project

    fade = Shot(club="7I", carry=160, hla=0, ball_speed=120, vla=16, total_spin=7000, spin_axis=8)
    f = ball_flight.flight(120, 16, 7000, 8)
    p = project(fade, None, [])
    assert p.start == 0 and p.curve == pytest.approx(f.lateral_yd) and p.curve > 5
    assert project(fade, None, [], 0.9).curve == pytest.approx(0.9 * f.lateral_yd)   # shortened by the lie
    assert project(replace(fade, hla=3), None, []).start == pytest.approx(f.out_yd * math.sin(math.radians(3)))
    # Without a spin reading it can't be flown: the fitted share of the start line
    assert project(replace(fade, hla=3, total_spin=None), None, []).start == \
        pytest.approx(START_LINE_SHARE * 160 * math.sin(math.radians(3)))


def test_a_flight_line_must_start_a_second_before_the_ball_comes_down(tmp_path):
    from commentator import ball_flight
    from commentator.engine.common import FLIGHT_LINE_LEAD_SECONDS

    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, screen=None)
    drive = Shot(ball_speed=150, vla=11, total_spin=2700, spin_axis=0)
    hang = ball_flight.flight(150, 11, 2700, 0).hang_s
    assert engine._flight_line_deadline(drive, 100.0, "tee", 245) == pytest.approx(100 + hang - FLIGHT_LINE_LEAD_SECONDS)
    # Deep rough comes down sooner, like it carries shorter; up high the course's altitude flies it
    deep = engine.carry.penalty("deep rough", 245, 11)
    assert engine._flight_line_deadline(drive, 100.0, "deep rough", 245) == pytest.approx(100 + hang * deep - FLIGHT_LINE_LEAD_SECONDS)
    engine.carry.altitude["Denver CC"], engine.current_course = 5000, "Denver CC"
    high = ball_flight.flight(150, 11, 2700, 0, 5000).hang_s
    assert high != pytest.approx(hang)
    assert engine._flight_line_deadline(drive, 100.0, "tee", 245) == pytest.approx(100 + high - FLIGHT_LINE_LEAD_SECONDS)
    # A shot that can't be flown: the configured deadline
    assert engine._flight_line_deadline(replace(drive, total_spin=None), 100.0, "tee", 245) == \
        100 + cfg.tts.flight_audio_deadline_seconds
    # A low one out of deep rough is down before a written line could start: no call goes out
    asked = []
    async def generate(*a):
        asked.append(a)
        return []
    engine._generate = generate
    chunk = Shot(ball_speed=130, vla=3, total_spin=2000, spin_axis=0, carry=126)
    asyncio.run(engine._in_flight(chunk, Hud(lie="deep rough"), None, None, time.monotonic(), 1.0))
    assert asked == [] and engine.stats["flight_late"] == 1

def _rec(round_id, hole_seq, n, lie="fairway", game=240.0):
    from types import SimpleNamespace

    return SimpleNamespace(player="Mike", round_id=round_id, hole_seq=hole_seq, hole=f"Hole {hole_seq}",
                           shot_number=n, lie_before=lie, carry_game=game, shot=SimpleNamespace(is_putt=False))


def test_a_live_shot_is_checked_with_its_landing_height_from_the_next_stroke():
    from types import SimpleNamespace

    seen = []
    eng = SimpleNamespace(carry=SimpleNamespace(check=lambda *a: seen.append(a[2])), _next_stroke=Engine._next_stroke,
                          _carry_key=Engine._carry_key, round=None)
    eng._carry_next = lambda *a: Engine._carry_next(eng, *a)
    shot = ("gspro", 240.0, "Wynn", 12.0)
    Engine._check_carry(eng, _rec(1, 1, 1), 4.0, 320.0, shot, next_rec=_rec(1, 1, 2), next_elevation=10.0)
    Engine._check_carry(eng, _rec(1, 1, 1), 4.0, 320.0, shot, next_rec=_rec(1, 1, 3), next_elevation=10.0)
    Engine._check_carry(eng, _rec(1, 1, 1), 4.0, 320.0, shot)
    Engine._check_carry(eng, _rec(1, 1, 1, game=None), 4.0, 320.0, shot, next_rec=_rec(1, 1, 2), next_elevation=10.0)
    josh = _rec(1, 1, 2)
    josh.player = "Josh"   # GSPro's round file has the next stroke as another player's
    Engine._check_carry(eng, _rec(1, 1, 1), 4.0, 320.0, shot, next_rec=josh, next_elevation=10.0)
    assert seen == [234.0]   # a penalty or round end in between: the landing is unknown, so nothing checked
    seen.clear()
    short = ("gspro", 100.0, "Wynn", 12.0)   # 69 yards from deep rough: 51 short of a pin up the hill
    Engine._check_carry(eng, _rec(1, 2, 2, "deep rough", 69.0), 10.0, 120.0, short)
    Engine._check_carry(eng, _rec(1, 2, 2, "deep rough", 110.0), 10.0, 120.0, short)   # by the pin
    assert seen == [120.0]


def test_a_carry_check_reads_what_was_corrected_on_the_shots_record_since():
    from types import SimpleNamespace

    seen = []
    eng = SimpleNamespace(_carry_trail={}, CARRY_TRAIL=Engine.CARRY_TRAIL, _carry_key=Engine._carry_key,
                          _next_stroke=Engine._next_stroke, _own_ball_next=Engine._own_ball_next, round=None,
                          carry=SimpleNamespace(check=lambda *a: seen.append(a[:4])))
    eng._check_carry = lambda *a, **k: Engine._check_carry(eng, *a, **k)
    eng._carry_next = lambda *a: Engine._carry_next(eng, *a)
    drive = _rec(1, 3, 1, "fairway", None)   # its tiles hidden in flight
    Engine._trail_carry(eng, "Mike", (1, drive, 4.0, 300.0, ("lm", 100.0, "Wynn", 12.0), (False, 0)))
    # GSPro's round file has it on hole 4 from deep rough; its carry is read at the next setup.
    drive.hole_seq, drive.hole, drive.lie_before, drive.carry_game = 4, "Hole 4", "deep rough", 69.0
    Engine._trail_carry(eng, "Mike", (2, _rec(1, 4, 2), 10.0, 60.0, None, (False, 0)))
    assert seen == [("deep rough", 100.0, 63.0, "Wynn")]   # leveled by its next stroke on hole 4
    seen.clear()
    # GSPro's CARRY (raw), read at the next setup, is the baseline over the launch monitor's.
    drive = _rec(1, 5, 1)
    Engine._trail_carry(eng, "Mike", (3, drive, 4.0, 300.0, ("lm", 0.0, "Wynn", 12.0), (False, 0)))
    Engine._carry_raw_late(eng, drive, 250.0)
    Engine._trail_carry(eng, "Mike", (4, _rec(1, 5, 2), 4.0, 60.0, None, (False, 0)))
    assert seen == [("fairway", 250.0, 240.0, "Wynn")]
    seen.clear()
    chip = _rec(1, 6, 2, "fringe", 19.0)
    Engine._trail_carry(eng, "Mike", (5, chip, 4.0, 20.0, ("gspro", 14.0, "Wynn", 3.0), (False, 0)))
    chip.shot.is_putt = True   # GSPro's round file calls it a putt
    Engine._trail_carry(eng, "Mike", (6, _rec(1, 6, 3), 4.0, 1.0, None, (False, 0)))
    assert seen == []


def test_carry_waits_for_the_next_stroke_even_when_shot_handlers_finish_out_of_order():
    from types import SimpleNamespace

    OWN = (False, 0)   # not a shared-ball format; no balls dropped
    seen = []
    K = Engine._carry_key

    def check(rec, elev, pin, args, nxt=None, next_elev=None):
        seen.append((K(rec), elev, pin, args) + ((K(nxt), next_elev) if nxt is not None else ()))
    eng = SimpleNamespace(_carry_trail={}, _check_carry=check, CARRY_TRAIL=Engine.CARRY_TRAIL, _carry_key=K,
                          _next_stroke=Engine._next_stroke, _own_ball_next=Engine._own_ball_next)
    eng._carry_next = lambda *a: Engine._carry_next(eng, *a)
    shot = ("gspro", 240.0, "Wynn", 12.0)
    Engine._trail_carry(eng, "Mike", (2, _rec(1, 1, 2), 10.0, 60.0, None, OWN))
    assert not seen
    Engine._trail_carry(eng, "Mike", (1, _rec(1, 1, 1), 4.0, 300.0, shot, OWN))
    assert seen == [((1, 1, 1), 4.0, 300.0, shot, (1, 1, 2), 10.0)]
    seen.clear()
    Engine._trail_carry(eng, "Mike", (5, _rec(1, 1, 1), 4.0, 300.0, shot, OWN))   # a replay, out of order:
    Engine._trail_carry(eng, "Mike", (7, _rec(1, 1, 3), 2.0, 20.0, None, OWN))    # 3 before 2
    assert not seen
    Engine._trail_carry(eng, "Mike", (6, _rec(1, 1, 2), 10.0, 60.0, None, OWN))
    assert seen == [((1, 1, 1), 4.0, 300.0, shot, (1, 1, 2), 10.0)]
    seen.clear()
    Engine._trail_carry(eng, None, (3, _rec(1, 2, 1), 4.0, 300.0, shot, (True, None)))   # unnamed
    Engine._trail_carry(eng, None, (4, _rec(1, 2, 2), 10.0, 60.0, None, (True, None)))
    assert seen == [((1, 2, 1), 4.0, 300.0, shot)]   # maybe another ball: near-pin rule only
    seen.clear()
    Engine._trail_carry(eng, "Mike", (8, _rec(1, 3, 1), 4.0, 300.0, shot, OWN))
    Engine._trail_carry(eng, "Mike", (9, _rec(1, 3, 2), 10.0, 60.0, None, (True, 1)))   # scramble shows late:
    assert seen == [((1, 3, 1), 4.0, 300.0, shot)]                                 # a partner's ball
    seen.clear()
    Engine._trail_carry(eng, "Mike", (31, _rec(1, 6, 1), 4.0, 300.0, shot, (False, None)))   # no GSPro index
    Engine._trail_carry(eng, "Mike", (32, _rec(1, 6, 2), 10.0, 60.0, None, (False, None)))
    assert seen[-1] == ((1, 6, 1), 4.0, 300.0, shot, (1, 6, 2), 10.0)
    seen.clear()
    Engine._trail_carry(eng, "Mike", (21, _rec(1, 5, 1), 4.0, 300.0, shot, (True, 1)))
    Engine._trail_carry(eng, "Mike", (22, _rec(1, 5, 2), 10.0, 60.0, None, (True, 1)))   # Mike's was picked
    assert seen == [((1, 5, 1), 4.0, 300.0, shot, (1, 5, 2), 10.0)]
    seen.clear()
    eng._carry_trail.clear()
    Engine._trail_carry(eng, "Mike", (12, _rec(2, 1, 2), 10.0, 60.0, shot, OWN))   # 2, 3, then 1
    Engine._trail_carry(eng, "Mike", (13, _rec(2, 1, 3), 2.0, 20.0, None, OWN))
    Engine._trail_carry(eng, "Mike", (11, _rec(2, 1, 1), 4.0, 300.0, shot, OWN))
    assert [a[4:] for a in seen] == [((2, 1, 3), 2.0), ((2, 1, 2), 10.0)]


def _backdate(store, date="2000-01-01"):
    store.db.execute("UPDATE sessions SET date = ? WHERE id = ?", (date, store.session_id))
    store.db.commit()


def test_booth_lookups_during_play_do_not_scan_history(tmp_path):
    """Every query a shot runs (recording it, its lines and result, and the booth's lookups) finds its
    rows by an index: a full scan of shots or lines grows with every season played."""
    from commentator.models import Line
    from commentator.store import Store

    st = Store(str(tmp_path / "season.db"))

    def rec(n, club="DR"):
        return st.record_shot(player="Mike", hole="Hole 1, par 4, 400 yards", shot=Shot(club=club, carry=200.0),
                              before=Hud(lie="tee", shot_number=n), after=Hud(lie="fairway"), tags=[],
                              carry_game_yards=200.0, total_yards=210.0, offline_yards=1.0, course="Pebble")

    first = rec(1)
    seen: list[str] = []
    st.db.set_trace_callback(seen.append)
    putt = rec(2, "PT")
    st.record_lines("shot", [Line("pbp", "Lovely.")], putt)
    st.set_shot_result(putt, outcome="holed")
    st.shot_struck_before(time.time() + 60, 600)
    st.shot_struck_after(0, 600)
    st.shot_brief(first)
    st.course_name("PEBBLE")   # a round's course, as each round is saved and as the booth recalls a hole
    st.db.set_trace_callback(None)
    scans = []
    for sql in seen:
        if re.match(r"\s*(SELECT|UPDATE|DELETE|WITH)\b", sql, re.I):
            plan = [r[3] for r in st.db.execute("EXPLAIN QUERY PLAN " + sql)]
            scans += [(p, " ".join(sql.split())) for p in plan if re.match(r"SCAN (shots|lines)\b", p)]
    assert len(seen) > 10 and scans == []
    st.close()


def test_store_counts_the_season_again_for_the_planner_once_it_has_outgrown_the_last_count(tmp_path):
    import sqlite3

    from commentator.store import Store

    path = str(tmp_path / "season.db")

    def add_lines(db, n):
        db.executemany("INSERT INTO lines (session_id, shot_id, ts, kind, speaker, text) VALUES (1, ?, 0, 'shot', 'a', 'x')",
                       [(i // 3,) for i in range(n)])
        db.commit()

    def plan(db):
        sql = f"SELECT text FROM lines WHERE shot_id IN ({','.join('?' * 500)}) ORDER BY ts, id"
        return [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql, list(range(500)))]

    st = Store(path)
    add_lines(st.db, 1500)
    st.close()
    Store(path).close()                # counted at 1,500
    with sqlite3.connect(path) as db:
        add_lines(db, 12000)           # a few seasons later
        assert any(p.startswith("SCAN lines") for p in plan(db))   # planned as if it were still small
    Store(path).close()
    with sqlite3.connect(path) as db:
        assert any(p.startswith("SEARCH lines USING INDEX lines_shot") for p in plan(db))
        counted = db.execute("SELECT MAX(CAST(stat AS INTEGER)) FROM sqlite_stat1 WHERE tbl = 'lines'").fetchone()[0]
    assert counted == 13500
    with sqlite3.connect(path) as db:
        add_lines(db, 100)
    Store(path).close()                # not again till it's grown that much more
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT MAX(CAST(stat AS INTEGER)) FROM sqlite_stat1 WHERE tbl = 'lines'").fetchone()[0] == 13500


def test_an_old_season_file_drops_the_carry_snapshot(tmp_path):
    import sqlite3

    from commentator.store import Store

    path = str(tmp_path / "season.db")
    Store(path).close()
    with sqlite3.connect(path) as db:   # what a file from when the carry model learned has
        db.execute("CREATE TABLE carry_snapshot (id INTEGER PRIMARY KEY, key TEXT, before_ts REAL, state TEXT)")
        db.execute("INSERT INTO carry_snapshot VALUES (1, 'k', 0, '{}')")
        db.execute("CREATE TRIGGER shots_carry_insert AFTER INSERT ON shots BEGIN DELETE FROM carry_snapshot; END")
    Store(path).close()
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT type FROM sqlite_master WHERE name LIKE '%carry%'").fetchall() == [("table",)]
        assert db.execute("SELECT COUNT(*) FROM carry_snapshot").fetchone()[0] == 0   # an older version rebuilds


def test_store_keeps_the_season(tmp_path):
    from commentator.models import Line
    from commentator.store import Store

    db = str(tmp_path / "season.db")
    week1 = Store(db)
    drive = Shot(club="DR", carry=250.0, ball_speed=160, hla=0)
    week1.record_shot(player="Mike", hole="Hole 1", shot=drive, before=Hud(lie="tee"), after=Hud(lie="fairway"),
                      tags=[], carry_game_yards=262.0, total_yards=280.0, offline_yards=3.0)
    week1.record_shot(player="Mike", hole="Hole 2", shot=Shot(club="7I", carry=160.0),
                      before=Hud(lie="rough", to_pin="165 yards", elevation_yards=0.0),
                      after=Hud(lie="green"), tags=[], carry_game_yards=152.0, total_yards=158.0, offline_yards=1.0)
    week1.record_lines("shot", [Line("pbp", "Lovely.")], 1)
    _backdate(week1)
    week1.close()

    week2 = Store(db)
    stats = week2.season_stats("Mike")
    assert stats["longest_drive"] == 280.0 and stats["nights"] == 1   # total distance, not carry
    assert week2.season_longest_drive() == ("Mike", 280.0)
    board = week2.leaderboard()[0]
    assert board["player"] == "Mike" and board["fairway_pct"] == 100
    # Today's league drives, anyone's (the record above is before today): not a practice one.
    assert week2.today_longest_league_drive() is None
    for who, total, league in (("Derek", 279.7, True), ("Dan", 300.0, False), ("Dan", 240.0, True)):
        week2.record_shot(player=who, hole="Hole 1", shot=drive, before=Hud(lie="tee"), after=Hud(lie="rough"),
                          tags=[], carry_game_yards=total - 10, total_yards=total, offline_yards=3.0, is_league=league)
    assert week2.today_longest_league_drive() == ("Derek", 279.7)


def test_store_keeps_club_delivery_and_backfills_older_files(tmp_path):
    from commentator.store import CLUB_COLS, Store

    measured = {"BallData": {"Speed": 106.6, "VLA": 21.0, "CarryDistance": 158.0},
                "ClubData": {"Speed": 74.9, "AngleOfAttack": -4.2, "FaceToTarget": -0.5, "Path": 1.3,
                             "VerticalFaceImpact": -7.6, "HorizontalFaceImpact": 8.1, "Loft": 25.7},
                "ShotDataOptions": {"ContainsBallData": True, "ContainsClubData": True}}
    # No club markers: the monitor still sends zeros, which must not read as a square face.
    unmeasured = {**measured, "ClubData": {"Speed": 0.0, "Path": 0.0, "AngleOfAttack": 0.0},
                  "ShotDataOptions": {"ContainsBallData": True, "ContainsClubData": False}}
    db = str(tmp_path / "season.db")
    st = Store(db)
    for msg in (measured, unmeasured):
        st.record_shot(player="Mike", hole="Hole 1", shot=Shot.from_gspro(msg), before=Hud(), after=Hud(),
                       tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
    cols = ", ".join(CLUB_COLS)
    expected = [(1.3, -4.2, -0.5, 25.7, 8.1, -7.6), (None,) * 6]
    assert [tuple(r) for r in st.db.execute(f"SELECT {cols} FROM shots ORDER BY id")] == expected
    # A season.db from before these columns existed.
    st.db.execute("ALTER TABLE shots RENAME TO shots_new")
    old_cols = [r["name"] for r in st.db.execute("PRAGMA table_info(shots_new)") if r["name"] not in CLUB_COLS]
    st.db.execute(f"CREATE TABLE shots AS SELECT {', '.join(old_cols)} FROM shots_new")
    st.db.execute("DROP TABLE shots_new")
    st.close()
    reopened = Store(db)
    assert [tuple(r) for r in reopened.db.execute(f"SELECT {cols} FROM shots ORDER BY id")] == expected


def test_the_startup_finish_backfill_rereads_only_the_round_records_changed_since_it_last_ran(tmp_path):
    from commentator.store import Store

    db = str(tmp_path / "season.db")
    for night in range(2):
        st = Store(db)
        st.record_shot(player="Mike", hole="Hole 1", shot=Shot(club="7I", carry=150.0), before=Hud(lie="fairway"),
                       after=Hud(lie="green"), tags=[], carry_game_yards=150.0, total_yards=155.0, offline_yards=1.0)
        st.close()
    st = Store(db, new_session=False)
    (old, new), = [st.db.execute("SELECT min(session_id), max(session_id) FROM shots").fetchone()]
    assert old != new and st.db.execute("SELECT count(*) FROM round_records WHERE finishes_gen IS NOT gen").fetchone()[0] == 0
    # A holed-out full shot with no finish in each night; the newer night's record is noted as checked.
    st.db.execute("UPDATE shots SET outcome = 'holed', finish_yards = NULL")
    st.db.execute("UPDATE round_records SET finishes_gen = gen WHERE uuid IN"
                  " (SELECT record_uuid FROM shots WHERE session_id = ?)", (new,))
    st.db.commit()
    st.close()
    st = Store(db, new_session=False)
    got = dict(st.db.execute("SELECT session_id, finish_yards FROM shots").fetchall())
    assert got == {old: 0.0, new: None}   # the older night's edit is filled; the noted record isn't reread
    assert st.db.execute("SELECT count(*) FROM round_records WHERE finishes_gen IS NOT gen").fetchone()[0] == 0
    # A shot deleted from a night is noted against the night, not only its record (which may go with it).
    st.close()
    st = Store(db)
    for hole in ("Hole 1", "Hole 2"):
        st.record_shot(player="Mike", hole=hole, shot=Shot(club="7I", carry=150.0), before=Hud(lie="fairway"),
                       after=Hud(lie="green"), tags=[], carry_game_yards=150.0, total_yards=155.0, offline_yards=1.0)
    third = st.db.execute("SELECT max(session_id) FROM shots").fetchone()[0]
    st.db.execute("UPDATE shots SET outcome = 'holed', finish_yards = NULL")
    st.db.execute("INSERT INTO round_records (uuid, kind, session_id, state, assigned) VALUES"
                  " ('alone', 'round', ?, 'finished', 'inferred')", (third,))
    st.db.execute("UPDATE shots SET record_uuid = 'alone' WHERE id = (SELECT max(id) FROM shots)")
    st.db.execute("UPDATE round_records SET finishes_gen = gen")
    st.db.execute("DELETE FROM shots WHERE id = (SELECT max(id) FROM shots)")   # its record's only shot
    st.db.commit()
    st.close()
    st = Store(db, new_session=False)
    got = dict(st.db.execute("SELECT session_id, finish_yards FROM shots").fetchall())
    assert got == {old: None, new: None, third: 0.0}
    assert st.db.execute("SELECT count(*) FROM finish_recheck").fetchone()[0] == 0
    st.close()


def test_driving_records_count_only_tee_shots(tmp_path):
    from commentator.store import Store

    db = str(tmp_path / "season.db")
    old = Store(db)
    old.record_shot(player="Mike", hole="Hole 1", shot=Shot(club="DR", carry=240.0), before=Hud(lie="tee", shot_number=1),
                    after=Hud(lie="fairway"), tags=[], carry_game_yards=240.0, total_yards=260.0, offline_yards=1.0)
    old.record_shot(player="Mike", hole="Hole 1", shot=Shot(club="DR", carry=200.0),
                    before=Hud(lie="fairway", shot_number=2), after=Hud(lie="green"), tags=[],
                    carry_game_yards=200.0, total_yards=280.0, offline_yards=1.0)   # driver off the deck
    putt = Shot(club="DR", ball_speed=3.9)
    putt.putter = True                                                              # a putt the HUD read as DR
    old.record_shot(player="Mike", hole="Hole 2", shot=putt, before=Hud(lie="fairway", shot_number=2),
                    after=Hud(lie="green"), tags=[], carry_game_yards=0.0, total_yards=2.2, offline_yards=None)
    _backdate(old)
    old.close()
    stats = Store(db).season_stats("Mike")
    assert stats["avg_drive"] == 260.0 and stats["longest_drive"] == 260.0


# How a shot reaction prompt opens (shot_prompt's guidance, ahead of its facts).
_REACTION = ("React to this shot", "This was a routine shot", "This is a big moment")


async def test_season_best_drive_is_called_out(tmp_path):
    from commentator.store import Store

    db = str(tmp_path / "season.db")
    old = Store(db)
    old.record_shot(player="Mike", hole="Hole 1", shot=Shot(club="DR", carry=280.0), before=Hud(lie="tee"),
                    after=Hud(lie="fairway"), tags=[], carry_game_yards=290.0, total_yards=None, offline_yards=None)
    old.record_shot(player="Tony", hole="Hole 1", shot=Shot(club="DR", carry=240.0), before=Hud(lie="tee"),
                    after=Hud(lie="rough"), tags=[], carry_game_yards=245.0, total_yards=None, offline_yards=None)
    _backdate(old)
    old.close()
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    llm = FakeLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=ReplaySource("data/sample_shots.jsonl", speed=1e6), live_llm=llm, segment_llm=llm,
                    speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0), store=Store(db))
    await engine.run()
    reactions = [p for p in llm.prompts if p.startswith(_REACTION)]
    tony = next(p for p in reactions if "Player: Tony" in p and "driver" in p)
    assert "new personal best: longer than Tony's longest drive from earlier weeks (245 yards)" in tony
    mike = next(p for p in reactions if "Player: Mike" in p and "driver" in p)
    assert "new personal best: longer than Mike's longest drive from earlier weeks (290 yards)" in mike


async def test_a_practice_drive_past_the_league_best_is_no_league_record(tmp_path):
    # A practice round's drive was called "the league's longest", though only league rounds count.
    from commentator.store import Store

    db = str(tmp_path / "season.db")
    old = Store(db)
    old.record_shot(player="Mike", hole="Hole 1", shot=Shot(club="DR", carry=50.0), before=Hud(lie="tee"),
                    after=Hud(lie="fairway"), tags=[], carry_game_yards=50.0, total_yards=None, offline_yards=None)
    old.record_shot(player="Tony", hole="Hole 1", shot=Shot(club="DR", carry=900.0), before=Hud(lie="tee"),
                    after=Hud(lie="fairway"), tags=[], carry_game_yards=900.0, total_yards=None, offline_yards=None,
                    is_league=False)
    _backdate(old)
    old.close()
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    llm = FakeLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=ReplaySource("data/sample_shots.jsonl", speed=1e6), live_llm=llm, segment_llm=llm,
                    speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0), store=Store(db))
    await engine.run()
    reactions = [p for p in llm.prompts if p.startswith(_REACTION) and "Player: Tony" in p and "driver" in p]
    assert reactions and not any("longest drive in the league" in p for p in reactions)


async def test_a_drive_shorter_than_one_earlier_today_is_no_personal_best(tmp_path):
    # Kathy's earlier-weeks best was 117 yards, so every drive past it was "a personal best" all
    # night, the 142-yarder after a 227 included.
    from commentator.store import Store

    db = str(tmp_path / "season.db")
    old = Store(db)
    old.record_shot(player="Tony", hole="Hole 1", shot=Shot(club="DR", carry=200.0), before=Hud(lie="tee"),
                    after=Hud(lie="rough"), tags=[], carry_game_yards=205.0, total_yards=None, offline_yards=None)
    _backdate(old)
    old.close()
    today = Store(db)
    today.record_shot(player="Tony", hole="Hole 1", shot=Shot(club="DR", carry=380.0), before=Hud(lie="tee"),
                      after=Hud(lie="fairway"), tags=[], carry_game_yards=390.0, total_yards=None, offline_yards=None)
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.routine_comment_rate = 1.0
    cfg.commentary.min_seconds_between_comments = 0
    llm = FakeLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=ReplaySource("data/sample_shots.jsonl", speed=1e6), live_llm=llm, segment_llm=llm,
                    speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0), store=today)
    await engine.run()
    tony = next(p for p in llm.prompts if p.startswith(_REACTION) and "Player: Tony" in p and "driver" in p)
    assert "new personal best" not in tony
    assert "Not a personal best: Tony hit a longer drive earlier today (390 yards)" in tony
def test_slope_and_elevation_parsing():
    from commentator.hud import parse_elevation, parse_slope

    assert parse_slope(["4.7° UP", "3.3º LEFT"]) == {"slope_updown": 4.7, "slope_side": "left", "slope_side_degrees": 3.3}
    assert parse_slope(["0.8°", "DOWN", "0.8° LEFT"])["slope_updown"] == -0.8
    assert parse_elevation("▼11.7YDS", metric=False, arrow=None) == -11.7  # glyph read by OCR
    assert parse_elevation("4.8 YDS", metric=False, arrow="up") == 4.8
    assert parse_elevation("4.8 YDS", metric=False, arrow=None) is None  # direction unknown: don't guess
    assert round(parse_elevation("▼2.6", metric=True, arrow=None), 2) == -2.84  # metres
    assert round(parse_elevation("50", metric=True, arrow="up"), 2) == 0.55  # centimetres
    assert parse_elevation("▲4FT 6", metric=False, arrow="down") == 1.5  # glyph beats pixels
    assert parse_elevation("▲0'8", metric=False, arrow=None) == 8 / 36   # feet'inches
    assert parse_elevation("5IN", metric=False, arrow="down") == -5 / 36
    assert parse_elevation("Oft 3", metric=False, arrow="up") == 3 / 36   # 3.59's "0ft 3", O for 0


def test_player_box_elevation_skips_only_the_lie_cell():
    from PIL import Image

    from commentator.hud import OcrItem
    from commentator.screen import Screen

    img = Image.new("RGB", (600, 120))
    for name in ("Alex Smith", "Alex Green", "Green"):   # a name holding a lie word isn't the lie
        items = [OcrItem(name, 100, 20, 20, 60), OcrItem("19.5 YDS", 100, 60, 20, 60),
                 OcrItem("▲4FT 6", 250, 60, 20, 220)]
        assert Screen._elevation(img, items, metric=False) == 1.5
    # 3.59: the lie follows the elevation on the distance row, then the shot-number strip.
    items = [OcrItem("Josh", 100, 20, 20, 80), OcrItem("25.4yd", 100, 60, 20, 70), OcrItem("▲1ft 2", 250, 60, 20, 220),
             OcrItem("Green", 350, 60, 20, 320), OcrItem("123", 450, 60, 20, 430)]
    assert Screen._elevation(img, items, metric=False) == 14 / 36


def test_the_359_shot_box_is_read_as_the_strip_beside_it_says():
    """At 3450 px the boxed "1" OCRs as "7" in some framings: the strip's next digit settles it."""
    from PIL import Image

    from commentator.config import ScreenConfig
    from commentator.hud import OcrItem
    from commentator.screen import Screen

    img = Image.open("tests/fixtures/player_box_359_shot_strip.png").convert("RGB")   # Josh, tee, box on 1
    items = [OcrItem("Josh", 116.75, 76, 64, 63), OcrItem("E", 666.5, 75, 54, 649),
             OcrItem("332.0 yd", 129.75, 142, 40, 68), OcrItem("▼ 7.8yd", 265.25, 142.5, 39, 212),
             OcrItem("Tee", 432.5, 141, 32, 404), OcrItem("1", 600, 140.25, 30, 591),
             OcrItem("2 3 4", 669.75, 141, 36, 620)]
    s = Screen(ScreenConfig())
    reads = iter(["7", "1", "", "1"])
    s.ocr_items = lambda crop: [OcrItem(next(reads), 10, 10, 10, 5)]
    assert s._strip_shot(img, items) == 1
    # Without the strip's other digits, the framings' most common read.
    reads = iter(["7", "1", "", "1"])
    assert s._strip_shot(img, items[:-1]) == 1
    # Past par the strip runs to two digits: "10" left of the box means 11, not 2.
    reads = iter(["1", "11", "11", "11"])
    assert s._strip_shot(img, items[:-2] + [OcrItem("10", 560, 140, 30, 550)]) == 11
    # Plain strip digits left of the box (past the lie): not the first stroke, whatever the box reads.
    # Derek's third at Kiawah's 18th, "1 2 [3] 4", OCR'd "１２ 3" with the box alone read "1".
    mid = items[:-2] + [OcrItem("１２", 520, 140, 30, 500), OcrItem("4", 640, 140, 30, 630)]
    reads = iter(["1", "1", "", "1"])
    assert s._strip_shot(img, mid) == 3
    reads = iter(["1", "1", "", "1"])
    assert s._strip_shot(img, mid[:-1]) is None   # nothing else to go on: left to GSPro's log
    reads = iter(["３", "３", "３", "３"])   # a full-width read of the box counts
    assert s._strip_shot(img, mid[:-1]) == 3


def test_putt_elevation_is_spoken_in_inches_and_feet():
    from commentator.facts import elevation_facts
    from commentator.hud import Hud

    def facts(yards, lie="green"):
        return elevation_facts(Hud(lie=lie, elevation_yards=yards))

    assert facts(2 / 36) == []   # a couple of inches is flat enough
    assert facts(-5 / 36) == ["The putt is 5 inches downhill: the hole sits below the ball."]
    up = facts(46 / 36)
    assert up[0].startswith("The putt is 3 feet 10 inches uphill: the hole sits above the ball. That's a big climb")
    assert facts(1.5)[0].startswith("The putt is 4 feet 6 inches uphill")
    # Off the green it's still yards, from 2 up.
    assert facts(1.5, "fairway") == []
    assert facts(4.8, "fairway") == ["The pin is about 5 yards uphill from the ball."]


def test_elevation_changes_the_projection():
    from commentator.flight_pick import project

    wedge = Shot(club="SW", carry=100, hla=0)
    assert project(wedge, "100 yards", []).outcome == "on_target"
    assert project(wedge, "100 yards", [], elevation_yards=18).outcome == "short"
    assert project(wedge, "100 yards", [], elevation_yards=-12).outcome == "long"


def test_length_call_counts_roll_out_and_a_softer_uphill():
    from commentator.flight_pick import project

    # 8-iron, 131.5 carry at a flat 143.5-yard pin: rolled out to 141 and finished 9 feet away.
    eight = Shot(club="8I", carry=131.5, total_spin=6336, vla=27.8, hla=0)
    assert project(eight, "143.5 yards", [], elevation_yards=-1.4).outcome == "on_target"
    # Lob wedge from the rough to a pin 6.1 yards uphill at 66.1: finished on the green 13 feet away.
    lob = Shot(club="LW", carry=70.8, total_spin=10885, vla=32.9, hla=0)
    assert project(lob, "66.1 yards", [], carry_factor=0.908, elevation_yards=6.1).outcome == "on_target"
    # Still short when it's clearly short, roll and all.
    assert project(Shot(club="7I", carry=130, total_spin=7000, vla=18, hla=0), "160 yards", []).outcome == "short"


def test_slope_facts_follow_gspro_definitions():
    from commentator.facts import slope_facts

    hud = Hud(slope_updown=4.7, slope_side="left", slope_side_degrees=3.3)
    rh = " ".join(slope_facts(hud, "RH"))
    assert "uphill lie" in rh and "above the player's feet" in rh and "start it left" in rh
    assert "below the player's feet" in " ".join(slope_facts(Hud(slope_side="right", slope_side_degrees=4), "RH"))
    lh = " ".join(slope_facts(hud, "LH"))
    assert "tilted 3 degrees sideways" in lh and "feet" not in lh  # undocumented for lefties
    assert slope_facts(Hud(slope_updown=0.8, slope_side="left", slope_side_degrees=1.3), "RH") == []


def _round_entry(n, sp, *, name="Dan", hole=0, end=(5, 200), surfaces=(18, 1), result=0, hole_result=3,
                 holed=False, to_pin=50.0, sid=None):
    """A currentRound.dat swing entry (see tests/test_round_file.py)."""
    def p(x, z):
        return {"x": x, "y": 1.0, "z": z}
    return {"ShotID": sid or f"{name}-{hole}-{n}-{sp}", "RoundID": 7, "CourseKey": "test_links_gsp",
            "PlayerName": name, "Hole": hole, "HoleShot": n, "ShotResult": result, "HoleResult": hole_result,
            "StartingPOS": p(0, 0), "EndingPOS": p(*end), "StartingSurface": surfaces[0],
            "EndingSurface": surfaces[1], "DistanceToPin": to_pin, "BallSpeed": sp,
            "GhostData": {"sp": sp, "el": 12.0, "az": 0.5, "ts": 3000.0, "sa": 2.0, "cy": 200.0},
            "activeShot": {"tdTime": 6.5, "sd": {"isPutt": False, "isHoled": holed,
                                                 "pos": [p(0, 0), p(2, 100), p(4, 180)], "tdpoint": p(4, 180),
                                                 "path": []}}}


def _file_engine(tmp_path, frames):
    from commentator.sources.gspro_files import RoundFileWatch
    reads = iter(frames)
    count = [0]

    class Screen:
        async def read_hud_async(self, parts):
            count[0] += 1
            return next(reads)

    cfg = Config(log_dir=str(tmp_path))
    e = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
               live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, screen=Screen())
    e._round_watch, e._round_watch_shared = RoundFileWatch(str(tmp_path)), True   # (not moved to GSPro's folder)
    return e, count


async def _watching(e):
    while True:
        await e._refresh_round_file()
        await asyncio.sleep(0.02)


async def test_the_ball_at_rest_is_gspros_round_files_with_no_screen_follow(tmp_path):
    from commentator import round_file
    path = tmp_path / "currentRound.dat"
    older = _round_entry(1, 150.2, name="Dan", hole=0)   # an earlier ball at this speed: not this shot
    path.write_text(json.dumps([older]))
    frames = [Hud(player_text="P", shot_number=2, lie="fairway", tiles={"carry (game)": "1.0"})] * 50
    e, reads = _file_engine(tmp_path, frames)
    watcher = asyncio.create_task(_watching(e))
    await asyncio.sleep(0.1)
    impact = time.monotonic()

    async def gspro_writes():
        await asyncio.sleep(0.4)
        path.write_text(json.dumps([older, _round_entry(2, 150.0, name="Dan", hole=0, surfaces=(18, 1))]))
    writer = asyncio.create_task(gspro_writes())
    try:
        after, landed, track, timing = await e._wait_for_file(
            Hud(player_text="P", shot_number=2, lie="tee"), "[t]", False,
            player="Dan Smith", ball_speed=150.3, impact=impact, unit="yards")
    finally:
        watcher.cancel()
        await writer
    took = time.monotonic() - impact
    want = round_file.tracks([_round_entry(2, 150.0, surfaces=(18, 1))])[0]
    assert track is not None and track.shot_number == 2 and landed
    assert took < 1.0 and reads[0] == 0   # GSPro's write ends it; the screen isn't read
    assert after.lie == "rough"
    assert after.tiles == {"carry (game)": f"{want.carry_yards:.1f}", "total length": f"{want.total_yards:.1f}"}
    assert timing["file"] - impact < 0.7


async def test_a_round_file_gspro_has_yet_to_write_is_waited_for(tmp_path):
    # No currentRound.dat yet (GSPro writes it first at a round's first stroke): not "gone", waited for.
    path = tmp_path / "currentRound.dat"
    e, reads = _file_engine(tmp_path, [])

    async def gspro_writes():
        await asyncio.sleep(0.4)
        path.write_text(json.dumps([_round_entry(1, 150.0, surfaces=(18, 2))]))
    writer = asyncio.create_task(gspro_writes())
    try:
        after, landed, track, _ = await e._wait_for_file(
            Hud(player_text="P", shot_number=1, lie="tee"), "[t]", False,
            player="Dan Smith", ball_speed=150.0, impact=time.monotonic() - 0.1, unit="yards")
    finally:
        await writer
    assert track is not None and landed and after.lie == "fairway" and reads[0] == 0
    # A shot with no ball speed can't be told in the file: nothing is waited for.
    t0 = time.monotonic()
    after, landed, track, _ = await e._wait_for_file(
        Hud(player_text="P", shot_number=2, lie="fairway"), "[t]", False,
        player="Dan Smith", ball_speed=None, impact=t0, unit="yards")
    assert track is None and not landed and after == Hud() and time.monotonic() - t0 < 0.2
    # Nor from a GSPro that writes no round file (before 3.59).
    e.gspro.version = "3.1.6"
    t0 = time.monotonic()
    after, landed, track, _ = await e._wait_for_file(
        Hud(player_text="P", shot_number=2, lie="fairway"), "[t]", False,
        player="Dan Smith", ball_speed=120.0, impact=t0, unit="yards")
    assert track is None and not landed and time.monotonic() - t0 < 0.2


async def test_gspros_round_file_tells_a_holed_putt_from_one_conceded_inside_the_gimme_circle(tmp_path):
    # No log slot for the player: the banner alone would call both a make.
    path = tmp_path / "currentRound.dat"
    e, _ = _file_engine(tmp_path, [])
    putt = dict(_round_entry(2, 8.0, sid="p", end=(5, 300), surfaces=(5, 5), to_pin=0.5), HoleResult=0)
    gimme = dict(putt, ShotID="g", HoleResult=7)
    path.write_text(json.dumps([putt, gimme]))
    # Written after the watch began, as GSPro's would be: a file's time comes from a coarser clock than
    # time.time(), so one written a moment after the watch can read as written before it, and the first
    # read of such a file counts nothing in it as struck since.
    os.utime(path, (time.time() + 1, time.time() + 1))
    t = await e._file_hole_end("Dan Smith", 8.1, 0.0, 1)
    assert t is not None and not t.in_cup
    made = _round_entry(2, 8.0, sid="p", end=(5, 300), surfaces=(5, 5), to_pin=0.0, holed=True)
    path.write_text(json.dumps([dict(made, HoleResult=0), dict(made, ShotID="g", HoleResult=7)]))
    os.utime(path, (time.time() + 5, time.time() + 5))
    t = await e._file_hole_end("Dan Smith", 8.1, 0.0, 1)
    assert t is not None and t.in_cup
    # A putt that stopped short (the hole conceded after it, with no entry) isn't a drop.
    path.write_text(json.dumps([putt]))
    os.utime(path, (time.time() + 10, time.time() + 10))
    assert await e._file_hole_end("Dan Smith", 8.1, 0.0, 1) is None
    # With no screen to read, a putt still rolling is waited for: GSPro writes it at rest.
    path.unlink()

    async def gspro_writes():   # the putt at rest, then its drop by a rewrite of its own
        await asyncio.sleep(0.3)
        path.write_text(json.dumps([dict(putt, ShotID="q")]))
        await asyncio.sleep(0.02)
        path.write_text(json.dumps([dict(putt, ShotID="q"), dict(gimme, ShotID="q2")]))
    writer = asyncio.create_task(gspro_writes())
    t = await e._file_hole_end("Dan Smith", 8.1, 0.0, 2, wait=2.0)
    await writer
    assert t is not None and t.shot_id == "q" and not t.in_cup


async def test_a_shot_fed_in_flight_gets_its_gimme_once_gspros_round_file_has_it_at_rest(tmp_path):
    # No screen, no log slot: the reaction has gone before the ball stops; the record still gets the tap-in.
    path = tmp_path / "currentRound.dat"
    e, _ = _file_engine(tmp_path, [])
    sid = e.store.record_shot(player="Dan Smith", hole="Hole 1", shot=Shot(ball_speed=90.0), before=Hud(shot_number=2),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
    approach = dict(_round_entry(2, 90.0, sid="a", surfaces=(2, 5), to_pin=0.6), HoleResult=0)

    async def gspro_writes():
        await asyncio.sleep(0.2)
        path.write_text(json.dumps([approach, dict(approach, ShotID="a2", HoleResult=7)]))
    writer = asyncio.create_task(gspro_writes())
    await e._late_file_end(sid, "[t]", None, "Dan Smith", 90.2, 0.0, 1)
    await writer
    assert sid in e._conceded_ids and e._gimme_ids.get(sid) is not None
    # A scramble's putt at rest short of the hole, conceded once the team picks it after a teammate's:
    # GSPro's drop comes well after the stroke, and the round file's watcher records it.
    putt_id = e.store.record_shot(player="Dan Smith", hole="Hole 1", shot=Shot(ball_speed=8.0, putter=True),
                                  before=Hud(shot_number=3), after=Hud(), tags=[], carry_game_yards=None,
                                  total_yards=None, offline_yards=None)
    putt = dict(_round_entry(3, 8.0, sid="p", surfaces=(5, 5), to_pin=0.4), HoleResult=0)
    path.write_text(json.dumps([approach, dict(approach, ShotID="a2", HoleResult=7), putt]))
    os.utime(path, (time.time() + 1, time.time() + 1))
    await e._late_file_end(putt_id, "[t]", None, "Dan Smith", 8.1, 0.0, 2, putt=True)
    assert putt_id not in e._conceded_ids and "p" in e._file_ends_due
    path.write_text(json.dumps([approach, dict(approach, ShotID="a2", HoleResult=7), putt,
                                dict(putt, ShotID="p2", HoleResult=7)]))
    os.utime(path, (time.time() + 2, time.time() + 2))
    await e._refresh_round_file()
    e._settle_file_ends()   # (as the watcher does on each new read)
    assert putt_id in e._conceded_ids and not e._file_ends_due


async def test_a_late_watch_records_a_putts_miss_once_the_hole_goes_on_from_where_it_stopped(tmp_path):
    # Alternate shot: the log can't credit the putt, and it stopped short. The partner's putt from where
    # it lay says it missed; another stroke on the hole from elsewhere (a teammate's in a scramble) doesn't.
    path = tmp_path / "currentRound.dat"
    e, _ = _file_engine(tmp_path, [])
    results = []
    e._record_result = lambda *a, **k: results.append(a)
    putt = dict(_round_entry(3, 8.0, sid="p", end=(5, 300), surfaces=(5, 5), to_pin=2.0), HoleResult=0)

    def write(entries, at):
        path.write_text(json.dumps(entries))
        os.utime(path, (time.time() + at, time.time() + at))
    write([putt], 1)
    await e._late_file_end(1, "[t]", None, "Dan Smith", 8.1, 0.0, 1, putt=True)
    assert results == [] and "p" in e._file_ends_due
    beside = dict(_round_entry(3, 7.0, name="Al", sid="s", surfaces=(5, 5), to_pin=1.0), HoleResult=0)
    # (nor one written before it, from a spot it then stopped on: another side's)
    earlier = dict(_round_entry(6, 3.0, name="Al", sid="o", surfaces=(5, 5), to_pin=0.0, holed=True),
                   StartingPOS=putt["EndingPOS"])
    write([earlier, putt, beside], 2)
    await e._refresh_round_file()
    e._settle_file_ends()
    assert results == [] and "p" in e._file_ends_due
    on = dict(_round_entry(4, 3.0, name="Al", sid="n", surfaces=(5, 5), to_pin=0.0, holed=True),
              StartingPOS=putt["EndingPOS"])
    write([earlier, putt, beside, on], 3)
    await e._refresh_round_file()
    e._settle_file_ends()
    assert [r[:2] for r in results] == [(1, "missed")] and not e._file_ends_due


async def test_a_late_watch_takes_no_stroke_gspro_wrote_after_the_next_shot(tmp_path):
    # The putt taken back before GSPro wrote it, and struck again: the replay's stroke isn't the first's,
    # whether it's struck while the watch is on or before it starts, or seen by the look after the banner.
    path = tmp_path / "currentRound.dat"
    e, _ = _file_engine(tmp_path, [])
    made = dict(_round_entry(3, 8.0, sid="r", surfaces=(5, 5), to_pin=0.0, holed=True), HoleResult=0)
    results = []
    e._record_result = lambda *a, **k: results.append(a)

    def write(entries, at):
        path.write_text(json.dumps(entries))
        os.utime(path, (time.time() + at, time.time() + at))

    async def replayed():
        await asyncio.sleep(0.1)
        e._impact_times[2] = time.monotonic()
        write([made, dict(made, ShotID="r2", HoleResult=7)], 1)
    replay = asyncio.create_task(replayed())
    await e._late_file_end(1, "[t]", None, "Dan Smith", 8.1, 0.0, 1, putt=True)
    await replay
    await e._late_file_end(1, "[t]", None, "Dan Smith", 8.1, 0.0, 1, putt=True)   # (started after the replay)
    assert await e._file_hole_end("Dan Smith", 8.1, 0.0, 1) is None
    await e._refresh_round_file()
    e._settle_file_ends()
    assert results == [] and not e._file_ends_due and "r" not in e._file_claims
    # A stroke GSPro wrote before the next shot was struck is still the putt's, looked for after it.
    e._impact_times.clear()
    write([dict(made, ShotID="q"), dict(made, ShotID="q2", HoleResult=7)], 2)
    await e._refresh_round_file()
    e._impact_times[2] = e._round_watch.seen_at["q"] + 0.1   # (Windows' clock ticks every ~16 ms)
    assert (await e._file_hole_end("Dan Smith", 8.1, 0.0, 1)).shot_id == "q"
    await e._late_file_end(1, "[t]", None, "Dan Smith", 8.1, 0.0, 1, putt=True)
    assert [r[1] for r in results] == ["holed"]


def test_two_shots_at_one_speed_each_take_their_own_stroke_from_gspros_round_file(tmp_path):
    from commentator import round_file
    e, _ = _file_engine(tmp_path, [])
    first, second = _round_entry(1, 150.0, sid="a"), _round_entry(2, 150.3, sid="b")
    e._file_tracks = round_file.tracks([first, second])
    e._round_watch.seen_at = {"a": 5.0, "b": 6.0}
    # Struck in turn (impact counts 1 and 2), the later handler finishing first takes the next stroke.
    assert e._file_track_of("Dan", 150.1, 1.0, claim=2).shot_id == "a"
    assert e._file_track_of("Dan", 150.1, 1.0, claim=1).shot_id == "b"
    assert e._file_track_of("Dan", 150.1, 1.0, claim=2).shot_id == "a"   # its own, again
    assert e._file_track_of("Dan", 150.1, 1.0, claim=3) is None
    # A shot the feed took from the file itself is that entry, though it was read before the impact.
    assert e._file_track_of("Dan", 150.1, 9.0, claim=4) is None
    e._file_claims.clear()
    assert e._file_track_of("Dan", 150.1, 9.0, claim=4, known="b").shot_id == "b"
    e._file_claims.clear()
    assert e._file_track_of("Al", 150.1, 9.0, claim=4, known="b") is None   # not if it's another player's


async def test_a_round_file_stroke_is_waited_for_until_another_ball_is_struck(tmp_path):
    # Dan's drive rolled on past the old follow's cap (called 177 yd; it went 197): GSPro's stroke ends the shot.
    path = tmp_path / "currentRound.dat"
    path.write_text(json.dumps([_round_entry(1, 120.0, name="Al")]))
    e, reads = _file_engine(tmp_path, [])
    watcher = asyncio.create_task(_watching(e))

    async def gspro_writes():
        await asyncio.sleep(1.2)
        path.write_text(json.dumps([_round_entry(1, 120.0, name="Al"), _round_entry(1, 150.0)]))
    try:
        await asyncio.sleep(0.05)
        writer = asyncio.create_task(gspro_writes())
        impact = time.monotonic()
        after, landed, track, timing = await e._wait_for_file(
            Hud(player_text="P", shot_number=1, lie="tee"), "[t]", False,
            player="Dan Smith", ball_speed=150.0, impact=impact, unit="yards")
        await writer
        assert track is not None and landed and timing["file"] - impact >= 1.1
        assert after.tiles["total length"] == f"{track.total_yards:.1f}"
        # No stroke ever comes: the next ball struck ends the wait, with no resting read.
        e._shot_seq = 5

        async def next_swing():
            await asyncio.sleep(0.6)
            e._shot_seq += 1
        swing = asyncio.create_task(next_swing())
        impact = time.monotonic()
        after, landed, track, _ = await e._wait_for_file(
            Hud(player_text="P", shot_number=2, lie="fairway"), "[t]", False,
            player="Dan Smith", ball_speed=99.0, impact=impact, unit="yards", seq=5)
        took = time.monotonic() - impact
        await swing
    finally:
        watcher.cancel()
    assert track is None and not landed and after == Hud() and 0.6 <= took < 1.2 and reads[0] == 0
    # GSPro writes the ball under a name that isn't this player's (a guest the screen took for him): no
    # write will make it his, so the wait ends once it's there.
    async def guest_ball():
        await asyncio.sleep(0.4)
        path.write_text(json.dumps([_round_entry(1, 120.0, name="Al"), _round_entry(1, 150.0),
                                    _round_entry(1, 131.0, name="Daniel")]))
    watcher = asyncio.create_task(_watching(e))
    writer = asyncio.create_task(guest_ball())
    try:
        impact = time.monotonic()
        after, landed, track, _ = await e._wait_for_file(
            Hud(player_text="P", shot_number=1, lie="tee"), "[t]", False,
            player="Dan Smith", ball_speed=131.0, impact=impact, unit="yards", seq=6)
        took = time.monotonic() - impact
        await writer
    finally:
        watcher.cancel()
    assert track is None and took < 1.2


def test_ocr_fast_sizes_the_detector_per_region_and_screen():
    from types import SimpleNamespace
    from PIL import Image
    from commentator.screen import Screen
    from commentator.config import ScreenConfig

    class Engine_:
        def __init__(self):
            self.text_det, self.calls = SimpleNamespace(limit_type="min", limit_side_len=736), []

        def __call__(self, arr, **kw):
            self.calls.append((self.text_det.limit_type, self.text_det.limit_side_len, kw["use_det"]))
            return SimpleNamespace(txts=(), boxes=[])

    def shaded(size):   # (an even colour has no text, so it isn't OCR'd at all)
        return Image.linear_gradient("L").resize(size).convert("RGB")

    def sizes(screen, size, parts=("player_box", "lie", "scorecard")):
        screen._ocr = Engine_()
        screen.read_hud(list(parts), image=shaded(size), other_side=False)
        return screen._ocr.calls

    s = Screen(ScreenConfig())
    lie = s.region("lie").to_pixels(3840, 2160)
    # 4K: the lie box shrunk to its 1080p size, the player box's floor, the scorecard as it always was.
    assert sizes(s, (3840, 2160)) == [("min", 320, True), ("max", round(max(lie[2:]) / 2), True),
                                      ("min", 736, True)]
    lie = s.region("lie").to_pixels(1280, 720)
    assert sizes(s, (1280, 720))[1] == ("min", round(min(lie[2:]) * 1.5), True)
    # The other players' board: shrunk to its 1620 px size on 4K, but never enlarged to it.
    board = s.region("others").to_pixels(3840, 2160)
    assert sizes(s, (3840, 2160), ("others",)) == [("max", round(max(board[2:]) * 0.75), True)]
    assert sizes(s, (1920, 1080), ("others",)) == [("min", 736, True)]
    # Off: every region at the detector's default, as before.
    assert {c[:2] for c in sizes(Screen(ScreenConfig(ocr_fast=False)), (3840, 2160))} == {("min", 736)}
    # A lone digit read without detection leaves the next read detecting again.
    s._ocr = Engine_()
    s.ocr_region(shaded((40, 40)), None, rec_only=True)
    s.ocr_region(shaded((40, 40)), "scorecard")
    assert [c[2] for c in s._ocr.calls] == [False, True]


def test_read_region_lines_cached_only_ocrs_changed_regions():
    # The setup-watcher speedup: a slot whose pixels didn't change since last poll is NOT re-OCR'd, so
    # a quick single-slot roster change reads on its own instead of re-reading all eight every poll.
    from PIL import Image
    from commentator.screen import Screen
    from commentator.config import ScreenConfig, Region

    scr = Screen(ScreenConfig(regions={"a": Region(left=0, top=0, width=50, height=50),
                                        "b": Region(left=50, top=0, width=50, height=50)}))
    calls: list[int] = []
    scr.ocr_items = lambda img: (calls.append(1), [])[1]  # count OCR calls, return no text
    img = Image.new("RGB", (100, 50), "black")
    _, cache = scr.read_region_lines_cached(["a", "b"], img, {})
    assert len(calls) == 2            # cold cache: both regions OCR'd
    _, cache = scr.read_region_lines_cached(["a", "b"], img, cache)
    assert len(calls) == 2            # same frame: nothing re-OCR'd
    img2 = img.copy()
    img2.paste((255, 255, 255), (50, 0, 100, 50))  # change region b only
    _, cache = scr.read_region_lines_cached(["a", "b"], img2, cache)
    assert len(calls) == 3            # only region b re-read


async def test_an_at_once_hud_read_grabs_every_box_before_the_ocr():
    # The club box goes soon after the swing; grabbed last, after the other boxes' OCR, it read empty
    # on a slow read. At once, every box is grabbed first, all from the moment of impact.
    from PIL import Image
    from commentator.config import Region, ScreenConfig
    from commentator.hud import OcrItem
    from commentator.screen import Screen

    def read(at_once):
        scr = Screen(ScreenConfig(regions={"tiles": Region(left=0, top=0, width=50, height=50),
                                           "club": Region(left=50, top=0, width=50, height=50)}))
        shown = {"club": True}
        scr.detect_mirror = lambda base=None: False
        scr.grab = lambda region=None: Image.new("RGB", (10, 10), "white" if shown["club"] else "black")

        def ocr(img):
            text = "Driver" if img.getpixel((0, 0)) == (255, 255, 255) else ""
            shown["club"] = False   # the OCR takes long enough for the club box to go
            return [OcrItem(text=text, x=5, y=5, h=5)] if text else []
        scr.ocr_items = ocr
        return scr.read_hud_async(["tiles", "club"], at_once=at_once)

    assert (await read(True)).club == "DR"
    assert (await read(False)).club is None


def _mini_engine(tmp_path, live_llm=None):
    cfg = Config(log_dir=str(tmp_path))
    return Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                  live_llm=live_llm or FakeLLM(cfg.llm.live), segment_llm=None, speech=None, screen=None)


def test_system_prompt_variant_follows_the_round(tmp_path):
    e = _mini_engine(tmp_path)

    class R:
        def __init__(self, is_league, ended=False, is_tournament=False):
            self.is_league, self.ended, self.is_tournament = is_league, ended, is_tournament

    assert e.system is e._system_practice              # no round -> practice (never invents stakes)
    e.round = R(is_league=True)
    assert e.system is e._system_league
    e.round = R(is_league=True, ended=True)
    assert e.system is e._system_practice              # an ENDED league round -> practice, not league
    e.round = R(is_league=False)
    assert e.system is e._system_practice
    e.round = R(is_league=False, is_tournament=True)
    assert e.system is e._system_tournament
    assert "TOURNAMENT round" in e._system_tournament and "PRACTICE round" not in e._system_tournament


async def test_compose_threads_the_given_system_prompt(tmp_path):
    # The opener/closer force their round's variant because they compose before (opener) self.round is set.
    captured = []

    class CapturingLLM(FakeLLM):
        async def complete_json(self, system, user, schema, images=None):
            captured.append(system)
            return await super().complete_json(system, user, schema, images)

    cfg = Config(log_dir=str(tmp_path))
    e = _mini_engine(tmp_path, live_llm=CapturingLLM(cfg.llm.live))
    e.round = None  # the front-loaded opener composes before the round exists
    await e._compose("opener", e.live_llm, "Player: Alex", "", [], mode="round", system=e._system_league)
    assert captured and captured[0] is e._system_league   # the explicit variant wins over the property


async def test_wait_putt_result_distinguishes_miss_from_unknown(tmp_path):
    e = _mini_engine(tmp_path)

    class G:
        outs = gim = 0
        shot = 1

        def hole_outs_of(self, idx):
            return self.outs

        def gimmies_of(self, idx):
            return self.gim

        def shot_number(self, idx):
            return self.shot

    e.gspro = G()
    e.gspro.shot = 2                                            # the stroke count advanced: a real miss
    assert await e._wait_putt_result(0, 0, 0, base_shot=1, window=0.3) == "missed"
    e.gspro.shot = 1                                            # nothing advanced in the window
    assert await e._wait_putt_result(0, 0, 0, base_shot=1, window=0.05) == "unknown"
    e.gspro.outs = 1                                            # holed out
    assert await e._wait_putt_result(0, 0, 0, base_shot=1, window=0.3) == "holed"


async def test_finish_distance_comes_from_the_log_and_never_a_stale_one(tmp_path):
    from commentator.sources.gspro_log import GsproState
    e = _mini_engine(tmp_path)
    e.gspro = GsproState()
    e.gspro.to_pin_by[0] = 180.0                                # metres to the pin at impact
    assert await e._wait_finish_yards(0, 180.0, 0.05) is None   # no new tdist yet: not this shot's
    e.gspro.to_pin_by[0] = 1.5                                  # the ball settled ~5 yards away
    assert abs(await e._wait_finish_yards(0, 180.0, 0.05) - 1.5 * 1.0936133) < 0.01
    # A scramble's pick copies the teammate's ball onto this player: not where this shot finished.
    from commentator.sources.gspro_log import LogEvent
    e.gspro.to_pin_by[1] = 120.0
    for ev in (LogEvent("select", player=0), LogEvent("tdist", to_pin=4.37, gimmie=1.22),
               LogEvent("team_copy", player=1)):
        e.gspro.apply(ev)
    assert e.gspro.to_pin_by[1] == 4.37 and await e._wait_finish_yards(1, 120.0, 0.05) is None
    assert abs(await e._wait_finish_yards(0, 1.5, 0.05) - 4.37 * 1.0936133) < 0.01   # the picked ball's own


def test_prewritten_putt_reactions_may_quote_the_putt_length_only(tmp_path):
    e = _mini_engine(tmp_path)
    data = {"reaction_lines": {"holed": "Drains it from 28 feet!", "short": "Leaves it 3 feet short.",
                               "past": "Runs it by."}}
    out = e._build_reactions(data, True, "Putt length: 28 feet 4 inches.")
    assert out["holed"] == "Drains it from 28 feet!"
    assert "short" not in out                                   # 3 feet is a guess, not a fact
    assert out["past"] == "Runs it by."
    # A decimal comma (a French booth) quotes the same length.
    out = e._build_reactions({"reaction_lines": {"holed": "Il rentre ce putt de 7,5 pieds !",
                                                 "short": "Il reste court, à 2,5 pieds."}}, True, "Putt length: 7.5 feet.")
    assert out == {"holed": "Il rentre ce putt de 7,5 pieds !"}


def test_lines_written_before_the_swing_dont_guess_the_club(tmp_path):
    # Old Head, 2026-11-12: "Josh's iron holds its line" over a driver, "the wedge climbs" over a 9-iron.
    e = _mini_engine(tmp_path)
    out = e._build_reactions({"reaction_lines": {"fairway": "The iron finds the short grass.",
                                                 "rough": "Into the rough, a tough drive."}}, False)
    assert out == {"rough": "Into the rough, a tough drive."}   # "drive" is the shot, not a club
    plan = e._build_plan({"flight_lines": {"on_target": "That wedge is climbing beautifully.",
                                           "water": "That iron is heading for the water.",
                                           "long": "This one's carrying a long way, out of the woods."}},
                         None, "150 yards", "", seen_image=False)
    assert set(plan.lines) == {"long"}
    putts = e._build_reactions({"reaction_lines": {"holed": "The putter does it again!"}}, True)
    assert putts == {"holed": "The putter does it again!"}       # on the green the club is known


async def test_a_sign_off_doesnt_open_with_a_greeting(tmp_path):
    # Old Head, 2026-11-12: the closer began "Good afternoon, and that's where Josh calls time".
    replies = [[{"speaker": "pbp", "text": "Good afternoon, and that's where Josh calls time."},
                {"speaker": "color", "text": "One under and smiling, Nigel."}]] * 2

    class SeqLLM(FakeLLM):
        async def complete_json(self, system, user, schema, images=None, cache=True):
            self.prompts.append(user)
            return LLMResult(text=json.dumps({"lines": replies[len(self.prompts) - 1]}))

    e = _mini_engine(tmp_path)
    llm = SeqLLM(e.cfg.llm.live)
    lines = await e._compose("closer", llm, "THE ROUND IS OVER.", "Josh calls time at one under.", [], mode="round")
    assert len(llm.prompts) == 2 and "greeting" in llm.prompts[1]
    assert lines[0].text == "That's where Josh calls time."      # the retry greeted too: the greeting is cut


def test_prewritten_putt_reactions_name_the_comeback_for_the_next_score(tmp_path):
    from commentator.facts import preshot_facts
    e = _mini_engine(tmp_path)
    facts = "\n".join(preshot_facts(Hud(shot_number=4, lie="green", to_pin="39 feet 3 inches"), 4))
    assert "the next putt is for bogey" in facts
    data = {"reaction_lines": {"holed": "Josh drains it for par!",
                               "past": "Josh sends it past; the comeback putt for par remains.",
                               "short": "Leaves it short, with a comeback for bogey.",
                               "gimme": "That was for par, and it slides by."}}
    out = e._build_reactions(data, True, facts)
    assert out["holed"] == "Josh drains it for par!"
    assert "past" not in out
    assert out["short"] == "Leaves it short, with a comeback for bogey."
    assert out["gimme"] == "That was for par, and it slides by."   # the putt just missed
    from commentator.facts import wrong_putt_score
    assert wrong_putt_score("The putt for par slides left.", "par", "bogey", holed=False) is None
    assert wrong_putt_score("Misses for par; a tap-in for bogey remains.", "par", "bogey", holed=False) is None
    assert wrong_putt_score("Left with a tester for par.", "par", "bogey", holed=False) == "par"
    assert wrong_putt_score("Leaves the putt for par short.", "par", "bogey", holed=False) is None
    assert wrong_putt_score("His second putt for par slides past.", "par", "bogey", holed=False) is None
    assert wrong_putt_score("Leaves himself a putt for par.", "par", "bogey", holed=False) == "par"


def test_putts_past_double_bogey_name_their_score_and_a_gimme_lag_counts_the_conceded_putt(tmp_path):
    from commentator.facts import preshot_facts, wrong_conceded_score
    # Bob's seventh on a par 4 was called "for double bogey"; nothing in the facts said triple.
    facts = "\n".join(preshot_facts(Hud(shot_number=7, lie="green", to_pin="7 feet 5 inches"), 4))
    assert "a triple bogey on the hole" in facts and "the next putt is for quadruple bogey" in facts
    # A lag for bogey that stopped in the gimme circle went down as a double, not "a two-putt bogey".
    e = _mini_engine(tmp_path)
    lag = "\n".join(preshot_facts(Hud(shot_number=5, lie="green", to_pin="40 feet 11 inches"), 4))
    out = e._build_reactions({"reaction_lines": {
        "gimme": "Excellent lag; that's conceded, leaving Bob a two-putt bogey."}}, True, lag)
    assert "gimme" not in out
    assert wrong_conceded_score("That was for bogey; he'll take the double bogey.", "bogey", "double bogey") is None
    assert wrong_conceded_score("His bogey putt dies by the cup on this par 4.", "bogey", "double bogey") is None


def test_a_prewritten_holed_putt_names_the_score_and_putt_count_it_makes(tmp_path):
    from commentator.facts import preshot_facts, putt_count_fact
    e = _mini_engine(tmp_path)
    # Drew's second putt, for bogey on a par 3: "Drew drains the bogey putt. That's a one-putt and a
    # double on the hole." And Matt's two-putt triple was "A one-putt triple bogey".
    facts = "\n".join(preshot_facts(Hud(shot_number=4, lie="green", to_pin="9 feet 2 inches"), 3)
                      + [putt_count_fact("Drew", 2)])
    out = e._build_reactions({"reaction_lines": {
        "holed": "Drew drains the bogey putt. That’s a one-putt and a double on the hole.",
        "lip_in": "It curls in for bogey, a two-putt to finish.",
        "gimme": "Lag stops close; conceded for a three-putt double bogey.",
        "holed_reply": "A one-putt to save it!"}}, True, facts)
    assert out == {"lip_in": "It curls in for bogey, a two-putt to finish.",
                   "gimme": "Lag stops close; conceded for a three-putt double bogey."}
    out = e._build_reactions({"reaction_lines": {"holed": "Drew drains it. A two-putt bogey, and level par is gone."}},
                             True, facts)
    assert out == {"holed": "Drew drains it. A two-putt bogey, and level par is gone."}
    assert "holed_reply" not in e._build_reactions({"reaction_lines": {"holed_reply": "Right in for double bogey!"}},
                                                   True, facts)
    for line in ("Drew drains it; a triple-bogey six.", "It drops for a triple-bogey.", "A two-putt double bogey five."):
        assert "holed" not in e._build_reactions({"reaction_lines": {"holed": line}}, True, facts)
    assert "holed" in e._build_reactions({"reaction_lines": {"holed": "A two-putt bogey on the par 3."}}, True, facts)
    # No score pair (par unknown), but the putt count still holds.
    out = e._build_reactions({"reaction_lines": {"holed": "What a one-putt finish!", "lip_in": "In it goes, a two-putt.",
                                                 "gimme": "Conceded, a one-putt."}},
                             True, putt_count_fact("Drew", 2))
    assert out == {"lip_in": "In it goes, a two-putt."}


def test_the_putt_count_fact_counts_this_players_putts_on_the_hole(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    r.seq = 12
    for n, lie, mull in ((1, "tee", False), (2, "pine straw", False), (3, "green", True), (3, "green", False)):
        e.state.record_shot(ShotRecord("Paul", Shot(ball_speed=5, club="PT"), "Hole 12", Hud(lie="green"), [],
                                       round_id=r.id, hole_seq=12, par=3, lie_before=lie, shot_number=n, mulligan=mull,
                                       to_pin_before="6 feet 0 inches"))
    nxt = Hud(shot_number=4, lie="green", to_pin="6 feet 0 inches")
    assert e._putt_count_facts("Paul", True, nxt) == [
        "This is Paul's 2nd putt on this hole: if it drops, that's a two-putt, and if it misses, the next putt "
        "would be the 3rd."]
    # Replaying stroke 3 before GSPro's log flags the take-back: that attempt isn't counted.
    assert "1st putt" in e._putt_count_facts("Paul", True, Hud(shot_number=3, lie="green", to_pin="6 feet 0 inches"))[0]
    assert e._putt_count_facts("Paul", False, nxt) == []
    assert e._putt_count_facts("Paul", True, Hud(shot_number=6, lie="green", to_pin="6 feet 0 inches")) == []   # strokes 4-5 unseen
    for n, lie in ((1, "tee"), (3, "green")):   # Ann's stroke 2 (maybe a putt) was never read
        e.state.record_shot(ShotRecord("Ann", Shot(ball_speed=5, club="PT"), "Hole 12", Hud(lie="green"), [],
                                       round_id=r.id, hole_seq=12, par=3, lie_before=lie, shot_number=n))
    assert e._putt_count_facts("Ann", True, nxt) == []
    e.state.record_shot(ShotRecord("Bo", Shot(ball_speed=5, club="PT"), "Hole 12", Hud(lie="green"), [],
                                   round_id=r.id, hole_seq=12, par=3, lie_before="tee", shot_number=1))
    e.state.record_shot(ShotRecord("Bo", Shot(ball_speed=5, club="PT"), "Hole 12", Hud(lie="green"), [],
                                   round_id=r.id, hole_seq=12, par=3, lie_before=None, shot_number=2))
    assert e._putt_count_facts("Bo", True, Hud(shot_number=3, lie="green", to_pin="2 feet 0 inches")) == []
    e.state.record_shot(ShotRecord("Paul", Shot(ball_speed=5, club="PT"), "Hole 12", Hud(lie="green"), [],
                                   round_id=r.id, hole_seq=12, par=3, lie_before="green", shot_number=None))
    assert e._putt_count_facts("Paul", True, Hud(shot_number=5, lie="green", to_pin="2 feet 0 inches")) == []
    r.format = "scramble"
    assert e._putt_count_facts("Paul", True, nxt) == []


def test_name_signature_tells_players_apart_and_ignores_brightness():
    from PIL import Image, ImageDraw, ImageEnhance

    from commentator.hud import NAME_DARK, name_sig_changed
    from commentator.screen import name_signature

    def cell(name):
        im = Image.new("RGB", (450, 56), (5, 22, 24))
        ImageDraw.Draw(im).text((8, 10), name, fill=(250, 250, 250), font_size=36)
        return im
    toby, wes = name_signature(cell("Toby")), name_signature(cell("Wes"))
    dim_josh = name_signature(ImageEnhance.Brightness(cell("Toby")).enhance(0.85))
    assert not name_sig_changed(toby, dim_josh)
    assert name_sig_changed(toby, wes)
    assert name_signature(Image.new("RGB", (450, 56), (8, 8, 8))) == NAME_DARK
    assert name_sig_changed(toby, NAME_DARK) and not name_sig_changed(None, toby)


def test_name_signature_ignores_the_course_above_the_name_bar():
    # Real 3450x2160 captures of Josh's cell: its top rows are the course above the bar. Sky before
    # the drive, dark grass mid-flight; that read as a new player and cut the follow short.
    from PIL import Image, ImageDraw

    from commentator.hud import name_sig_changed
    from commentator.screen import name_signature

    sky = Image.open("tests/fixtures/name_cell_sky.png").convert("RGB")
    flight = Image.open("tests/fixtures/name_cell_mid_flight.png").convert("RGB")
    assert not name_sig_changed(name_signature(sky), name_signature(flight))
    wes = sky.copy()
    ImageDraw.Draw(wes).rectangle((0, 7, 447, 55), fill=(209, 50, 38))
    ImageDraw.Draw(wes).text((10, 12), "Wes", fill=(255, 255, 255), font_size=36)
    assert name_sig_changed(name_signature(sky), name_signature(wes))

    def range_cell(scenery):   # the range's dark bar, under black or near-fill dark green scenery
        im = Image.new("RGB", (448, 56), (13, 22, 34))
        ImageDraw.Draw(im).rectangle((0, 0, 447, 6), fill=scenery)
        ImageDraw.Draw(im).text((10, 12), "Josh", fill=(255, 255, 255), font_size=36)
        return im
    assert not name_sig_changed(name_signature(range_cell((0, 0, 0))), name_signature(range_cell((20, 30, 20))))

def test_shot_wet_is_false_when_the_log_cant_be_attributed(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    cfg.source.gspro_log_truth = True
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None)
    # A splash is recorded for the active player in the log, but with no round the name can't be
    # mapped to a GSPro index, so the splash must NOT be borrowed and mis-credited to this player.
    engine.gspro.active_player = 0
    engine.gspro._wet_since_shot[0] = True
    assert engine._gspro_idx("anyone") is None
    assert engine._shot_wet("anyone") is False


async def test_lines_from_earlier_weeks_are_not_repeated(tmp_path):
    from commentator.models import Line
    from commentator.store import Store

    db = str(tmp_path / "season.db")
    week1 = Store(db)
    week1.record_lines("shot", [Line("color", "That is the kind of swing that buys the first round.")])
    week1.close()
    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(db))
    good, problems = engine._grounded(
        [Line("color", "Well, that is the kind of swing that buys the first round, Nigel."),
         Line("pbp", "A fresh line about a lovely strike.")], "Player: Tony")
    assert [l.text for l in good] == ["A fresh line about a lovely strike."]
    assert "already said this season" in problems[0]

    old = Store(db, new_session=False)   # over a year ago: it can be said again
    old.db.execute("UPDATE lines SET ts = ts - ? * 86400", (Engine.PHRASE_MEMORY_DAYS + 1,))
    old.db.commit()
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(db))
    good, problems = engine._grounded(
        [Line("color", "Well, that is the kind of swing that buys the first round, Nigel.")], "Player: Tony")
    assert len(good) == 1 and not problems


async def test_a_valid_line_survives_a_siblings_rejection(tmp_path):
    from commentator.models import Line
    from commentator.store import Store

    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(str(tmp_path / "s.db")))
    # The first line is rejected (a fabricated number); the second is valid and is kept on its own,
    # even though it addresses Nigel. (The old "drop the reply" rule was eating good standalone lines.)
    good, _ = engine._grounded(
        [Line("pbp", "That carry of 999 yards was special."),
         Line("color", "Nine feet for par, Nigel, and the champions pile up points here.")],
        "Player: Tony\nCarry: 212 yards", mode="result")
    assert [l.text for l in good] == ["Nine feet for par, Nigel, and the champions pile up points here."]


def test_penalty_jump_in_shot_number_is_called_out(tmp_path):
    from commentator.store import Store

    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(str(tmp_path / "s.db")))
    # Normal progression says nothing.
    assert engine._penalty_facts("Toby", 1) == []
    assert engine._penalty_facts("Toby", 2) == []
    # Water ball then drop: GSPro jumps 2 -> 4, so stroke 3 is the penalty.
    facts = engine._penalty_facts("Toby", 4)
    assert len(facts) == 1
    assert "penalty" in facts[0].lower()
    assert "stroke 4" in facts[0] and "4th" in facts[0]
    # A later, in-order shot on the same hole is silent again.
    assert engine._penalty_facts("Toby", 5) == []


def test_penalty_tracking_is_per_player_and_resets_each_hole(tmp_path):
    from commentator.store import Store

    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(str(tmp_path / "s.db")))
    engine._penalty_facts("Toby", 2)
    # A different player's first shot is not a jump off Toby's count.
    assert engine._penalty_facts("Wes", 1) == []
    # A new hole clears the counts, so shot 1 on the next hole is not read as a drop from Toby's 2.
    engine._last_hud_shot = {}
    assert engine._penalty_facts("Toby", 1) == []


def test_a_tee_shot_never_reads_the_last_holes_penalty_from_the_log(tmp_path):
    from commentator.store import Store

    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(str(tmp_path / "s.db")))
    # The log still has the player on the hole before, with a penalty there, until they hit here.
    engine.gspro.current_hole, engine.gspro.hole_by[0] = 13, 13
    engine.gspro._penalties[(0, 13)] = 1
    engine._gspro_idx = lambda player: 0
    assert engine._penalty_facts("Dan", 1) == []
    assert "penalty" in engine._penalty_facts("Dan", 3)[0].lower()   # mid-hole, the log's count stands


def test_a_scramble_partners_own_wet_ball_isnt_the_teams_penalty(tmp_path):
    # Kiawah's 13th: Derek's approach was wet, the team picked Dan's on the green, and "Derek's fourth is
    # for birdie" aired over stroke 3: the log's count was Derek's own ball, not the one in play.
    from commentator.hud import Hud
    from commentator.round import Round
    from commentator.store import Store

    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(str(tmp_path / "s.db")))
    engine.round = Round(league=engine.league, gspro_players=["Dan", "Derek"], course="X",
                         scheduled_format="scramble", holes=9)
    engine.gspro.current_hole, engine.gspro.hole_by[1] = 12, 12
    engine.gspro._penalties[(1, 12)] = 1
    engine.gspro._score[(1, 12)] = 3   # strokes taken: his 4th is next
    engine._gspro_idx = lambda player: 1
    assert engine._penalty_facts("Derek", 3, Hud(shot_number=3)) == []
    assert "stroke 4" in engine._penalty_facts("Derek", 4, Hud(shot_number=4))[0]   # the team's own drop


def test_a_stale_shot_1_hud_after_a_scramble_pick_takes_the_logs_stroke(tmp_path):
    from commentator.hud import Hud
    e = _mini_engine(tmp_path)
    g = e.gspro
    g.team_scores, g.pick, g.current_hole, g.hole_by[1] = True, (0, 5), 5, 5
    g.teammates = {frozenset((0, 1))}   # GSPro's copy of the picked ball linked the partners
    g._score[(1, 5)], g._pick_stroke, g.to_pin_by[1], g.lie_by[1] = 3, 1, 262.1 / 1.0936133, None   # 3: a penalty on his unpicked ball
    hud = Hud(shot_number=1, to_pin="437.8 yards", lie="rough")
    e._fix_stale_pick_hud(hud, 1)
    assert hud.shot_number == 2 and hud.to_pin.startswith("262.") and hud.lie == "rough"
    assert hud._lie_source == ("screen", "team ball")
    g.hole_scores[(2, 5)] = 8   # another side picked up: this one plays on
    hud = Hud(shot_number=1, to_pin="437.8 yards", lie="rough")
    e._fix_stale_pick_hud(hud, 1)
    assert hud.shot_number == 2
    g.teammates = {frozenset((0, 1)), frozenset((0, 3))}
    g.hole_scores[(3, 5)] = 4   # a partner linked through the picked ball's player: the team's done
    tee = Hud(shot_number=1, to_pin="437.8 yards", lie="tee")
    e._fix_stale_pick_hud(tee, 1)
    assert tee.shot_number == 1
    del g.hole_scores[(3, 5)]
    g.teammates, g.pick = {frozenset((0, 1)), frozenset((2, 3))}, (2, 5)   # a rival team's pick: not this ball
    hud = Hud(shot_number=1, to_pin="437.8 yards", lie="rough")
    e._fix_stale_pick_hud(hud, 1)
    assert hud.shot_number == 1
    g.teammates, g.pick = {frozenset((0, 1))}, (0, 5)
    g.hole_scores[(0, 5)] = 4   # the hole is over: shot 1 is the next tee, left alone
    tee = Hud(shot_number=1, to_pin="437.8 yards", lie="tee")
    e._fix_stale_pick_hud(tee, 1)
    assert tee.shot_number == 1 and tee.to_pin == "437.8 yards"


def test_a_stroke_played_on_is_not_holed(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))

    def rec(n, club="PT", player="Josh", hole="Hole 14, par 3, 158 yards", outcome=None):
        return s.record_shot(player=player, hole=hole, shot=Shot(club=club),
                             before=Hud(lie="green" if club == "PT" else "tee", shot_number=n), after=Hud(),
                             tags=[], carry_game_yards=None, total_yards=None, offline_yards=None, outcome=outcome)

    def outcome(i):
        return s.db.execute("SELECT outcome FROM shots WHERE id = ?", (i,)).fetchone()[0]

    tee = rec(1, "6I", outcome="holed", hole="par 3, 158 yards")   # stale hole-out; number read late
    other = rec(1, "DR", player="Dan")                              # another player's stroke in between
    putt = rec(2)
    assert outcome(tee) is None and outcome(other) is None
    s.set_shot_result(putt, outcome="holed")
    late = rec(1, "7I", hole="Hole 15, par 4, 400 yards")           # next hole: the putt stays holed
    assert outcome(putt) == "holed"
    # A holed result that arrives after the next stroke is already recorded.
    first = rec(2, hole="Hole 15, par 4, 400 yards")
    rec(3, hole="Hole 15, par 4, 400 yards")
    s.set_shot_result(first, outcome="holed")
    assert outcome(first) == "missed"
    # A mulligan's re-hit keeps the stroke number, so it doesn't undo the hole-out.
    s.set_shot_result(late, outcome="holed")
    ace = rec(1, "7I", hole="Hole 16, par 3, 150 yards", outcome="holed")
    rec(1, "7I", hole="Hole 16, par 3, 150 yards")
    assert outcome(ace) == "holed"


def test_a_scramble_shot_isnt_finished_from_the_next_stroke(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))

    def rec(n, club, yards):
        return s.record_shot(player="Josh", hole="Hole 1, par 4, 400 yards", shot=Shot(club=club),
                             before=Hud(lie="fairway", shot_number=n), after=Hud(), tags=[], carry_game_yards=None,
                             total_yards=None, offline_yards=None, to_pin_yards=yards, fmt="scramble")

    approach = rec(2, "8I", 150)
    rec(3, "PT", 2)   # played from the partner's ball, not where Josh's approach finished
    assert s.db.execute("SELECT finish_yards FROM shots WHERE id = ?", (approach,)).fetchone()[0] is None
    # But a picked ball conceded inside the gimme circle is its own: it finished where GSPro logged it.
    chip = rec(1, "PW", 60)
    s.db.execute("UPDATE shots SET hole = 'Hole 2, par 3, 160 yards' WHERE id = ?", (chip,))
    s.record_gimme(chip, 0.44)
    assert s.db.execute("SELECT finish_yards FROM shots WHERE id = ?", (chip,)).fetchone()[0] == 0.44


def test_a_shot_finishes_where_the_next_stroke_starts(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.store import Store

    path = str(tmp_path / "s.db")
    s = Store(path)

    def rec(n, club, lie, yards, hole="Hole 1, par 4, 400 yards", outcome=None):
        return s.record_shot(player="Josh", hole=hole, shot=Shot(club=club), before=Hud(lie=lie, shot_number=n),
                             after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None,
                             to_pin_yards=yards, gimme_yards=1.5, outcome=outcome)

    def finish(i):
        return s.db.execute("SELECT finish_yards FROM shots WHERE id = ?", (i,)).fetchone()[0]

    drive = rec(1, "DR", "tee", 400)
    approach = rec(2, "8I", "fairway", 150)
    putt = rec(3, "PT", "green", 6)
    assert finish(drive) == 150 and finish(approach) == 6 and finish(putt) is None
    tee = rec(1, "DR", "tee", 380, hole="Hole 2, par 4, 380 yards")
    dropped = rec(3, "7I", "rough", 170, hole="Hole 2, par 4, 380 yards")   # penalty between: from a drop
    assert finish(tee) is None
    s.record_gimme(dropped)
    s.db.execute("UPDATE shots SET finish_yards = NULL WHERE id = ?", (dropped,))
    s.db.commit()
    ace = rec(1, "7I", "tee", 160, hole="Hole 3, par 3, 160 yards", outcome="holed")
    s.db.execute("UPDATE shots SET finish_yards = NULL WHERE id IN (?, ?)", (drive, approach))
    s.db.commit()
    s.close()
    s = Store(path)   # older rows are filled in at startup
    assert (finish(drive), finish(approach), finish(dropped), finish(ace)) == (150, 6, 1.5, 0.0)
    pitch = rec(1, "PW", "tee", 90, hole="Hole 4, par 3, 90 yards")
    s.record_gimme(pitch, 0.6)   # GSPro logged how far it stopped: that, not the radius
    assert finish(pitch) == 0.6


def test_prediction_record_tracks_commentator_accuracy(tmp_path):
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.record_prediction("color", "putt", "make", "made", True)
    s.record_prediction("color", "putt", "make", "missed", False)
    s.record_prediction("color", "putt", "miss", "missed", True)
    assert s.prediction_record("color") == {"total": 3, "hits": 2}
    assert s.prediction_record("pbp") == {"total": 0, "hits": 0}


def test_the_booths_phrase_memory_reloads_only_lines_that_aired(tmp_path):
    from commentator.models import Line
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    old, aired, unheard = Line("pbp", "from before air times"), Line("pbp", "went out"), Line("pbp", "dropped")
    s.record_lines("shot", [old])
    s.db.execute("UPDATE lines SET ts = ts - 100")   # (logged before lines had air times: kept)
    s.record_lines("shot", [aired, unheard])
    assert len(s.spoken_lines(aired=True)) == 3   # no air time recorded anywhere yet: all count
    s.mark_aired(aired, time.time(), 1.0)
    assert s.spoken_lines(aired=True) == ["from before air times", "went out"]
    assert len(s.spoken_lines()) == 3


def test_a_call_record_is_said_as_a_rate_not_a_count():
    from commentator.engine import _rate_words

    assert _rate_words(33, 50) == "about two times in three"
    assert _rate_words(25, 50) == "half the time"
    assert (_rate_words(47, 50), _rate_words(49, 50)) == ("about nine times in ten", "almost every time")
    assert (_rate_words(0, 5), _rate_words(1, 10), _rate_words(5, 5)) == ("never", "one time in ten", "every time")


def test_player_profile_proximity_and_putting(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    for _ in range(5):   # approaches from ~150, finishing ~8 yards, started 4 deg right
        s.record_shot(player="Toby", hole="hole 1 par 4", shot=Shot(club="7I", carry=150, hla=4.0),
                      before=Hud(lie="fairway", to_pin="150 yards"), after=Hud(lie="green"), tags=[],
                      carry_game_yards=150, total_yards=155, offline_yards=2, course="X",
                      to_pin_yards=150.0, finish_yards=8.0, gimme_yards=1.3, fmt="scramble", attributed=True)
    prof = s.player_profile("Toby")
    assert prof["favorite_club"] == "7I" and prof["avg_start_dir"] == 4.0 and prof["aimed"] == 5
    ap = s.approach_proximity("Toby", 150.0)
    assert ap["n"] == 5 and abs(ap["avg_finish_yards"] - 8.0) < 0.01

    for outcome in ("holed", "holed", "missed"):   # putts from ~10 feet: 2 of 3 made
        s.record_shot(player="Toby", hole="hole 1 par 4", shot=Shot(club="PT"),
                      before=Hud(lie="green", to_pin="10 feet"), after=Hud(lie="green"), tags=[],
                      carry_game_yards=None, total_yards=None, offline_yards=None, course="X",
                      to_pin_yards=10 / 3.0, gimme_yards=1.3, fmt="scramble", attributed=True, outcome=outcome)
    # An unresolved putt (no result signal) is excluded, not counted as a miss.
    s.record_shot(player="Toby", hole="hole 1 par 4", shot=Shot(club="PT"),
                  before=Hud(lie="green", to_pin="10 feet"), after=Hud(lie="green"), tags=[],
                  carry_game_yards=None, total_yards=None, offline_yards=None, course="X",
                  to_pin_yards=10 / 3.0, gimme_yards=1.3, fmt="scramble", attributed=True, outcome=None)
    pm = s.putting_make_rate("Toby", 10.0)
    assert pm["attempts"] == 3 and pm["made"] == 2
    assert prof["favorite_club"] != "PT"   # putter excluded from "favorite club"


def test_three_putt_rate_from_distance(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    clock = [0.0]

    def putt(hole, n, feet):
        clock[0] += 1.0   # distinct, increasing ts so the lag putt sorts first (query orders by ts)
        s.record_shot(player="Toby", hole=hole, shot=Shot(club="PT", timestamp=clock[0]),
                      before=Hud(lie="green", to_pin=f"{feet} feet", shot_number=n), after=Hud(lie="green"),
                      tags=[], carry_game_yards=None, total_yards=None, offline_yards=None, course="X",
                      to_pin_yards=feet / 3.0, gimme_yards=1.3, fmt="scramble", attributed=True, outcome=None)

    # Four holes whose first putt is ~50 ft: one three-putt (50, 6, 1), three two-putts.
    putt("hole 1", 1, 50); putt("hole 1", 2, 6); putt("hole 1", 3, 1)
    for h in ("hole 2", "hole 3", "hole 4"):
        putt(h, 1, 48); putt(h, 2, 3)
    # A short-first-putt hole must not fall in the 50 ft bucket.
    putt("hole 5", 1, 8); putt("hole 5", 2, 1)

    tp = s.three_putt_rate("Toby", 50.0)
    assert tp["holes"] == 4 and tp["three_putts"] == 1
    # Grouping is per hole: the short-putt hole is counted only in its own bucket.
    assert s.three_putt_rate("Toby", 8.0)["three_putts"] == 0


def test_stat_context_split_lifetime_league_practice(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))

    def putt(made, league):
        s.record_shot(player="Toby", hole="hole 1 par 4", shot=Shot(club="PT"),
                      before=Hud(lie="green", to_pin="8 feet", shot_number=2), after=Hud(lie="green"),
                      tags=[], carry_game_yards=None, total_yards=None, offline_yards=None, course="X",
                      to_pin_yards=8 / 3.0, gimme_yards=1.3, fmt="best_ball", attributed=True,
                      outcome="holed" if made else "missed", is_league=league)

    for m in (True, True, True, True, False):      # league: 4 of 5 made
        putt(m, league=True)
    for m in (True, False, False, False, False):   # practice: 1 of 5 made
        putt(m, league=False)

    lg = s.putting_make_rate("Toby", 8.0, context="league")
    pr = s.putting_make_rate("Toby", 8.0, context="practice")
    life = s.putting_make_rate("Toby", 8.0)   # lifetime = both
    assert (lg["attempts"], lg["made"]) == (5, 4)
    assert (pr["attempts"], pr["made"]) == (5, 1)
    assert (life["attempts"], life["made"]) == (10, 5)


def test_team_broadcast_and_hole_stats(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1   # record two rounds in a PRIOR session for team "Aces"

    def put(scores, pars, gir, scr, sand, net):
        st = SideStats(holes_scored=len(scores), gross=sum(scores.values()), par=sum(pars.values()),
                       scores=scores, gir=gir, scramble=scr, sand=sand)
        s.record_round(course="Pebble", fmt="best_ball", side="Aces", team="Aces", holes=9,
                       stats=st, strokes=0, net_to_par=net, hole_number=lambda k: k, hole_pars=pars)

    put({1: 4, 2: 4, 3: 5, 4: 3, 5: 4}, {1: 4, 2: 5, 3: 4, 4: 4, 5: 4}, (3, 5), (2, 2), (1, 1), -1)
    put({1: 5, 2: 5, 3: 4, 4: 4, 5: 4}, {1: 4, 2: 5, 3: 4, 4: 4, 5: 4}, (2, 5), (1, 2), (0, 1), 2)

    s.session_id = 2   # query as "tonight" so the two rounds count as season history
    bs = s.team_broadcast_stats("Aces")
    assert bs["rounds"] == 2
    assert (bs["scr_hit"], bs["scr_tries"]) == (3, 4)
    assert (bs["sand_hit"], bs["sand_tries"]) == (1, 2)
    assert (bs["gir_hit"], bs["gir_tries"]) == (5, 10)

    hs = s.team_hole_stats("Aces")
    assert hs["holes"] == 10 and hs["birdies"] == 2
    assert hs["par4"] == (1, 8) and hs["par5"] == (-1, 2) and hs["par3"] == (0, 0)
    assert (hs["bounce_hit"], hs["bounce_tries"]) == (1, 2)
    assert (hs["closing_to_par"], hs["closing_holes"]) == (0, 6)

    ch = s.team_course_history("Aces", "Pebble")
    # Net is per nine holes: -1 over these 5-hole rounds is -1.8 per nine.
    assert ch["rounds"] == 2 and ch["best_net_to_par"] == pytest.approx(-1.8)
    assert s.team_course_history("Aces", "Augusta")["rounds"] == 0
    assert s.season_rounds("Aces")["gir_rate"] is not None


def test_player_broadcast_stats_gates_scramble_from_scrambling_and_sand(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1   # record prior-session player rounds for "Wes"

    def put(fmt, gir, fir, scr, sand):
        st = SideStats(gir=gir, fir=fir, scramble=scr, sand=sand)
        s.record_player_round(player="Wes", course="Pebble", fmt=fmt, stats=st, hole_number=lambda k: k)

    put("best_ball", (4, 9), (3, 4), (2, 3), (1, 2))   # individual ball: everything counts
    put("scramble",  (5, 9), (4, 5), (3, 4), (2, 3))   # shared ball: only GIR/FIR count

    s.session_id = 2   # query as tonight so the two rounds are season history
    bs = s.player_broadcast_stats("Wes")
    assert (bs["fir_hit"], bs["fir_tries"]) == (7, 9)     # FIR counts both formats (own tee shot)
    assert (bs["gir_hit"], bs["gir_tries"]) == (4, 9)     # scramble excluded (shared selected ball)
    assert (bs["scr_hit"], bs["scr_tries"]) == (2, 3)     # scramble excluded from scrambling
    assert (bs["sand_hit"], bs["sand_tries"]) == (1, 2)   # scramble excluded from sand saves


def test_player_hole_stats_and_putts_from_stored_scores(tmp_path):
    from commentator.round import SideStats
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    s.session_id = 1   # record as prior-session history

    def put(fmt, scores, pars, putts=0, putt_holes=0):
        st = SideStats(source="scorecard")
        st.scores = dict(scores)
        st.putts, st.putt_holes = putts, putt_holes
        s.record_player_round(player="Wes", course="X", fmt=fmt, stats=st,
                              hole_number=lambda k: k, hole_pars=pars)

    # A best-ball round: pars 4,4,3,5; scores birdie, bogey, par, birdie.
    put("best_ball", {1: 3, 2: 5, 3: 3, 4: 4}, {1: 4, 2: 4, 3: 3, 4: 5}, putts=7, putt_holes=4)
    # A scramble round must NOT feed the hole-score stats (the score isn't a single player's).
    put("scramble", {1: 2, 2: 2, 3: 2, 4: 2}, {1: 4, 2: 4, 3: 3, 4: 5}, putts=4, putt_holes=4)

    s.session_id = 2   # query as tonight so the above are season history
    hs = s.player_hole_stats("Wes")
    assert hs["holes"] == 4 and hs["birdies"] == 2          # only the best-ball round; holes 1 and 4
    assert hs["bounce_tries"] == 1 and hs["bounce_hit"] == 0  # bogey on 2, not answered by a birdie on 3
    assert hs["par4"] == (0, 2)                             # -1 and +1 over two par 4s
    assert hs["par3"] == (0, 1) and hs["par5"] == (-1, 1)
    assert hs["closing_to_par"] == 0 and hs["closing_holes"] == 3  # holes 2,3,4: +1, 0, -1
    bs = s.player_broadcast_stats("Wes")
    assert bs["putts"] == 7 and bs["putt_holes"] == 4       # scramble putts excluded


def test_shot_level_per_player_stats(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    for after in ("fairway", "fairway", "fairway", "rough", "fairway", "rough"):   # 4 of 6 fairways
        s.record_shot(player="Toby", hole="hole 1", shot=Shot(club="DR", carry=280),
                      before=Hud(lie="tee", shot_number=1), after=Hud(lie=after), tags=[],
                      carry_game_yards=280, total_yards=290, offline_yards=5, course="X",
                      to_pin_yards=400.0, gimme_yards=1.3, fmt="scramble", attributed=True)
    fw = s.fairways_hit("Toby")
    assert fw["tries"] == 6 and fw["hit"] == 4

    for _ in range(4):   # greenside bunker shots finishing ~2 yards (6 ft)
        s.record_shot(player="Toby", hole="hole 1", shot=Shot(club="SW", carry=18),
                      before=Hud(lie="sand", to_pin="18 yards", shot_number=3), after=Hud(lie="green"),
                      tags=[], carry_game_yards=18, total_yards=18, offline_yards=1, course="X",
                      to_pin_yards=18.0, finish_yards=2.0, gimme_yards=1.3, fmt="scramble", attributed=True)
    s.record_shot(player="Toby", hole="hole 2", shot=Shot(club="9I", carry=90),   # fairway bunker, excluded
                  before=Hud(lie="sand", to_pin="90 yards", shot_number=2), after=Hud(lie="green"),
                  tags=[], carry_game_yards=90, total_yards=90, offline_yards=1, course="X",
                  to_pin_yards=90.0, finish_yards=10.0, gimme_yards=1.3, fmt="scramble", attributed=True)
    rp = s.recovery_proximity("Toby", ("sand", "bunker"), max_to_pin=30)
    assert rp["n"] == 4 and abs(rp["avg_finish_yards"] - 2.0) < 0.01


def test_player_team_rounds_finds_a_player_inside_a_team_side(tmp_path):
    import json

    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    for side, players, holes in (("Josh & Corey", ["Josh Merritt", "Corey Martin"], 9),
                                 ("Josh Merritt", ["Josh Merritt"], 9),              # his own: not a team round
                                 ("Dan & Derek", ["Dan Binder", "Derek Binder"], 9),
                                 ("Josh & Matt", ["Josh Merritt", "Matt Ferri"], 3)):  # too short to count
        s.db.execute("INSERT INTO rounds (session_id, ended_at, date, course, format, side, holes, gross, players, "
                     "complete) VALUES (?,?,?,?,?,?,?,?,?,1)", (s.session_id, 0.0, "2026-11-11", "Bethpage Black",
                                                                "scramble", side, holes, 31, json.dumps(players)))
    s.db.commit()
    assert [r["side"] for r in s.player_team_rounds("Josh Merritt")] == ["Josh & Corey"]


def test_hole_scoring_collects_gross_scores_across_rounds(tmp_path):
    import json

    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    for scores in ({"3": 3, "4": 5}, {"3": 4}, {"3": 2}):
        s.db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, scores) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (s.session_id, 0.0, "2026-10-07", "Pinehurst", "Toby", 9, json.dumps(scores)))
    s.db.commit()
    assert sorted(s.hole_scoring("Pinehurst", 3)) == [2, 3, 4]   # for "most birdied this hole"
    assert s.hole_scoring("Pinehurst", 4) == [5]
    assert s.hole_scoring("Other", 3) == [] and s.hole_scoring("Pinehurst", None) == []


def test_putt_distance_is_always_stated_in_feet():
    from commentator.facts import preshot_facts

    # GSPro shows a long putt in yards; the booth must still speak feet, not "17 yards".
    facts = preshot_facts(Hud(lie="green", to_pin="17 yards", shot_number=2), hole_par=4)
    assert any("feet from the hole" in f for f in facts)
    assert not any("yards" in f for f in facts)
    # A HUD feet reading is kept in feet.
    facts = preshot_facts(Hud(lie="green", to_pin="9 feet", shot_number=2), hole_par=4)
    assert any("9 feet from the hole" in f for f in facts)
    # A full shot keeps the yardage phrasing.
    facts = preshot_facts(Hud(lie="fairway", to_pin="150 yards", shot_number=2), hole_par=4)
    assert any("150 yards" in f for f in facts)


def test_a_chip_is_framed_as_up_and_down_not_a_holed_birdie():
    from commentator.facts import preshot_facts

    # A 23-yard third on a par 4 got "a birdie still available": only a putt gets the holed score.
    chip = " ".join(preshot_facts(Hud(lie="fairway", to_pin="23.4 yards", shot_number=3, score_to_par="+3"), 4))
    assert "birdie" not in chip and "up and down" in chip and "makes a par" in chip
    putt = " ".join(preshot_facts(Hud(lie="green", to_pin="9 feet", shot_number=3, score_to_par="+3"), 4))
    assert "If this putt is holed it's a birdie on the hole, which moves the round from +3 to +2" in putt
    par_putt = " ".join(preshot_facts(Hud(lie="green", to_pin="4 feet", shot_number=4, score_to_par="+1"), 4))
    assert "which keeps the round at +1" in par_putt


def test_a_lead_or_deficit_the_standing_doesnt_give_is_rejected():
    # Riviera, 2026-11-14: "one behind" for the leader, and a one-shot lead called a "two-shot buffer".
    from commentator.grounding import wrong_margin

    facts = "On the card after 15 holes: Corey Martin leads by 1 shot; Josh Merritt is 1 back."
    assert wrong_margin("Corey's double leaves him one behind.", facts) == "one behind"
    assert wrong_margin("Corey has a two-shot buffer now.", facts) == "two-shot buffer"
    assert wrong_margin("Josh is one ahead.", facts) == "one ahead"            # head to head, he trails
    assert wrong_margin("Corey leads by a shot, Josh one back.", facts) is None
    assert wrong_margin("Corey holds a one-shot lead over Josh.", facts) is None
    assert wrong_margin("Josh needs to get one back.", facts) is None          # a stroke recovered
    assert wrong_margin("Two back-to-back pars.", facts) is None
    assert wrong_margin("It lands two behind the flag.", facts) is None
    assert wrong_margin("He brought that one back into play.", facts) is None
    assert wrong_margin("A lovely one-shot hole.", facts) is None
    assert wrong_margin("Josh has the two-shot lead.", facts) == "two-shot lead"
    comeback = facts + " Comeback: Corey Martin was 3 shots off the lead earlier in this round."
    assert wrong_margin("Corey was three back, and now leads by one.", comeback) is None
    assert wrong_margin("Corey now leads by three.", comeback) == "leads by three"   # that was then
    assert wrong_margin("Josh is three back.", comeback) == "three back"
    assert wrong_margin("Corey was three back, but he leads by three.", comeback) == "leads by three"
    assert wrong_margin("Corey leads by two.", "Josh is +4 through 15 holes.") == "leads by two"   # no standing
    week = "Aces are 2 shots behind Duffers: net -3 over the last hole ties."   # the league's week-gap fact
    assert wrong_margin("Aces are two shots behind Duffers.", week) is None
    card = "On the card after 8 holes: Aces leads by 1 shot; Birdies is 1 back. " + week
    assert wrong_margin("Aces are two shots behind Duffers.", card) is None   # the week's board, not the card
    assert wrong_margin("Aces are one behind Birdies.", card) == "one behind"
    assert wrong_margin("Aces have a two-shot deficit to Duffers.", card) is None
    assert wrong_margin("Aces sit two back against Duffers.", card) is None
    # The week's gap isn't the card's: Aces lead Birdies by one, whatever they trail Duffers by.
    assert wrong_margin("Aces have a two-shot buffer over Birdies.", card) == "two-shot buffer"
    assert wrong_margin("Aces lead Birdies by one.", card) is None
    assert wrong_margin("Birdies are one ahead of Aces.", card) == "one ahead"
    assert wrong_margin("Birdies are one behind Aces.", card) is None
    tied = "On the card after 4 holes: Mike and Sarah are tied for the lead; Tony is 2 back."
    assert wrong_margin("Tony sits two back.", tied) is None and wrong_margin("Mike is two behind.", tied)


def test_a_round_score_the_facts_dont_give_is_rejected():
    from commentator.grounding import check_line, wrong_round_score

    facts = "If this putt is holed it's a double bogey on the hole, which moves the round from +21 to +23."
    assert wrong_round_score("Drew holes the double-bogey putt, making it three over for the round.", facts)
    assert wrong_round_score("Drew holes it, moving to twenty-three over.", facts) is None
    assert wrong_round_score("Dan rolls it home for birdie, moving to five over.", "from +6 to +5") is None
    assert wrong_round_score("That's two over on the hole.", facts) is None   # the hole, not the round
    # A swing measurement isn't a round score, and a compound number is read whole.
    assert wrong_round_score("Three over for the round.", facts + " Swing path +3.5 degrees.")
    assert wrong_round_score("Forty-one over for the round.", "from +40 to +41") is None
    assert wrong_round_score("Forty-one over for the round.", "from +2 to +1")
    assert not check_line("Moving to three over for the round.", facts, "", mode="preshot").ok
    assert check_line("Moving to three over for the round.", facts, "", mode="round").ok
    # Who it moves, between the verb and the score (Bethpage, 11-16: the team was at +1 both times).
    at_one_over = "If this putt is holed it's a birdie on the hole, which moves the round from +2 to +1."
    assert wrong_round_score("A birdie for Dan and Derek, moving the team to one under.", at_one_over)
    assert wrong_round_score("It drops for par. Dan and Derek hold at one over.", "the round stays at +3")
    assert wrong_round_score("It drops for par. Dan and Derek hold at three over.", "the round stays at +3") is None
    assert wrong_round_score("That keeps Dan and Derek at one over.", at_one_over) is None


def test_parse_lines_strips_a_speaker_label_run_into_the_line():
    lines = parse_lines(json.dumps({"lines": [{"speaker": "pbp", "text": "I'm calling this one in. Nigel: Dan rolls it home."}]}),
                        ["pbp", "color"], 30, ["Nigel", "Duke"])
    assert lines[0].text == "I'm calling this one in. Dan rolls it home."


def test_a_short_iron_chip_is_not_a_mishit():
    chip = Shot(club="8I", carry=7, ball_speed=25)
    assert "mishit" not in score_shot(chip, [], Hud(lie="green"), from_yards=13)[1]
    assert "mishit" in score_shot(chip, [], Hud(lie="rough"), from_yards=150)[1]


def test_previous_shot_fact_gives_how_far_it_went_not_just_the_carry():
    from commentator.facts import history_facts

    rec = ShotRecord("Drew", Shot(club="LW", carry=2.1, units="Yards"), None,
                     Hud(to_pin="11.7 yards", tiles={"total length": "5.3"}), [], carry_game=2.1)
    prev = next(f for f in history_facts("Drew", [rec]) if "previous full shot" in f)
    assert "went 5 yards in all" in prev
    # Not seen to land: the tile may still be the last shot's 250, so no total is given.
    rec.carry_game, rec.hud.tiles["total length"] = None, "250"
    assert "in all" not in next(f for f in history_facts("Drew", [rec]) if "previous full shot" in f)


def test_gimme_circle_fact_flags_a_short_putt_just_outside(tmp_path):
    from commentator.store import Store

    cfg = Config(log_dir=str(tmp_path))
    cfg.source.gspro_log_truth = True
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(str(tmp_path / "s.db")))
    g = engine.gspro
    g.gimme_by[0], g.to_pin_by[0] = 1.33, 1.7   # ~4-foot gimme, ~5-foot putt for player index 0
    facts = engine._truth_context_facts(True, 0)
    assert facts and "gimme circle" in facts[0] and "4-foot" in facts[0]
    g.to_pin_by[0] = 10.0                        # ~30 feet: no gimme-circle comment
    assert engine._truth_context_facts(True, 0) == []
    g.to_pin_by[0] = 1.7
    assert engine._truth_context_facts(True, None) == []   # unattributable (e.g. alternate shot)


def test_a_penalty_after_a_dry_landing_says_the_ball_ran_into_the_hazard(tmp_path, monkeypatch):
    from commentator.store import Store

    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=Store(str(tmp_path / "s.db")))
    g = engine.gspro
    g.hole_by[0] = 5
    monkeypatch.setattr(g, "penalties", lambda idx: 1)
    monkeypatch.setattr(g, "shot_number", lambda idx: 3)
    rec = ShotRecord("Tony", Shot(club="7I"), None, Hud(), [])
    engine._fire_rows[7] = (1, rec, 0, 5)
    g._fire_info[7] = {"hazard": (1.0, 2.0, 3.0)}
    assert "ran on into the penalty area" in " ".join(engine._penalty_facts_from_truth(0))
    rec.tags.append("in_water")          # it splashed: the usual penalty fact only
    engine._narrated_pen.clear()
    assert "ran on" not in " ".join(engine._penalty_facts_from_truth(0))


async def test_a_shot_notes_when_gspro_logged_its_ball_stopping(tmp_path):
    from commentator.store import Store

    cfg = Config(log_dir=str(tmp_path))
    store = Store(str(tmp_path / "s.db"))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, store=store)
    row = lambda: store.db.execute("INSERT INTO shots (session_id, ts, is_putt) VALUES (?, ?, 1)",
                                   (store.session_id, time.time())).lastrowid
    putt, other = row(), row()
    impact = time.monotonic() - 5
    engine.gspro._fire_info[7] = {}
    noting = asyncio.create_task(engine._note_rest(putt, 7, impact, wait=5.0))
    await asyncio.sleep(0.3)   # (a putt's recorded before it stops)
    engine.gspro._fire_info[7]["rest_at"] = time.monotonic() - 1.0
    await noting
    rest = store.db.execute("SELECT rest_ts FROM shots WHERE id = ?", (putt,)).fetchone()[0]
    assert abs(rest - (time.time() - 1.0)) < 0.5
    await engine._note_rest(other, 8, impact, wait=0.3)   # never logged: none
    assert store.db.execute("SELECT rest_ts FROM shots WHERE id = ?", (other,)).fetchone()[0] is None


def test_an_unaired_dry_penalty_is_forced_into_the_setup_line_and_retried(tmp_path, monkeypatch):
    engine, _ = _setup_engine(tmp_path)
    g = engine.gspro
    g.hole_by[0] = 5
    monkeypatch.setattr(g, "penalties", lambda idx: 1)
    monkeypatch.setattr(g, "shot_number", lambda idx: 3)
    rec = ShotRecord("Tony", Shot(club="Driver"), None, Hud(), [])
    engine._fire_rows[7] = (1, rec, 0, 5)
    hud = Hud(player_text="Tony", shot_number=3, lie="rough", to_pin="300 yards")
    facts = engine._penalty_facts_from_truth(0, hud)
    assert "Nobody has called this penalty yet" in " ".join(facts)
    assert hud._penalty == ((0, 5), 1, True) and engine._setup_line_rate(hud, False) == 1.0
    # Nothing aired: the next setup still carries it.
    assert engine._penalty_facts_from_truth(0, Hud(shot_number=3))
    rec.tags.append("in_water")          # the splash was called: told once, not forced
    hud = Hud(shot_number=3, to_pin="300 yards")
    assert "hasn't been mentioned" not in " ".join(engine._penalty_facts_from_truth(0, hud))
    assert not getattr(hud, "_penalty", None) and engine._setup_line_rate(hud, False) < 1.0
    assert engine._penalty_facts_from_truth(0, Hud(shot_number=3)) == []


async def test_a_penalty_counts_as_told_only_once_its_setup_line_airs(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.tts.prevoice = False
    cfg.commentary.preshot_rate = 0.0
    e = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
               live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=SpeechQueue(cfg, ConsoleTTS()),
               screen=None, rng=random.Random(0))

    async def raws(text):
        line = {"lines": [{"speaker": "pbp", "text": text}]}
        return {"line": json.dumps(line)}, "A penalty stroke was taken. This is stroke 3 on the hole: call it the 3rd."

    def event(force, text="Josh is playing his third after the penalty."):
        hud = Hud(player_text="Josh", shot_number=3, lie="rough", to_pin="151.8 yards")
        hud._penalty = ((0, 5), 1, force)
        return PreShotEvent(hud=hud, model_task=asyncio.ensure_future(raws(text)))

    await e.handle_preshot(event(force=False))    # skipped by the rate: still untold
    assert (0, 5) not in e._narrated_pen
    await e.handle_preshot(event(force=True))     # forced and queued...
    assert [l.text for l in e.state.recent_lines] == ["Josh is playing his third after the penalty."]
    e.speech.drop_queued()                        # ...but the ball was struck before it played
    task = asyncio.create_task(e.speech.run())
    try:
        await asyncio.sleep(0.05)
        assert (0, 5) not in e._narrated_pen
        await e.handle_preshot(event(True, "That penalty leaves Josh hitting three."))   # plays: told
        while not e.speech.is_idle():
            await asyncio.sleep(0.01)
        assert e._narrated_pen[(0, 5)] == 1
    finally:
        task.cancel()


def test_the_wrap_gets_the_holes_penalties_and_the_par_type_tally(tmp_path):
    from commentator.round import Round
    engine, _ = _setup_engine(tmp_path)
    r = engine.round = Round(league=engine.league, gspro_players=["Toby"], course="X", scheduled_format=None, holes=18)
    r.par = {1: 3, 2: 4, 3: 3, 4: 5}
    r.card_scores = {"Toby": {1: 2, 2: 6, 3: 2}}
    r.seq = 4
    engine._fire_rows[7] = (1, ShotRecord("Toby", Shot(club="Driver"), None, Hud(), [], round_id=r.id, hole_seq=2), 0, 12)
    engine.gspro._penalties[(0, 12)] = 1
    assert "1 penalty stroke" in " ".join(engine._hole_penalty_facts(2)) and not engine._hole_penalty_facts(3)
    tally = " ".join(engine._wrap_tally_facts())
    assert "2 under on the par 3s (2 played)" in tally and "2 over on the par 4s (1 played)" in tally
    # A pre-built branch counts the score it's written for on the hole still being played.
    branch = " ".join(engine._par_type_facts(4, (r.sides[0].key, 4, 4, 5)))
    assert "1 under on the par 5s (1 played)" in branch


def test_a_par_type_tally_the_facts_dont_give_is_rejected():
    from commentator.grounding import check_line
    fact = "Score by hole type through 6 holes: Corey is 2 under on the par 3s (2 played)."
    assert not check_line("Corey's two under on the par threes today.", "Corey made 3.", "", mode="round").ok
    assert check_line("Corey's two under on the par threes today.", fact, "", mode="round").ok
    assert not check_line("Corey's one under on the par threes today.", fact, "", mode="round").ok
    both = fact + "\nScore by hole type through 6 holes: Toby is 1 over on the par 3s (2 played)."
    assert check_line("Corey's two under on the par threes today.", both, "", mode="round").ok
    assert not check_line("Corey's one over on the par threes today.", both, "", mode="round").ok
    assert not check_line("On the par threes, Corey is two over.", both, "", mode="round").ok
    assert check_line("On the par threes, Corey is two under.", both, "", mode="round").ok
    assert not check_line("One over on the par threes for Corey.", both, "", mode="round").ok
    four = both.replace("(2 played).", "(2 played), 1 over on the par 4s (3 played).", 1)
    assert check_line("Corey is two under on the par threes and one over on the par fours.", four, "", mode="round").ok
    assert not check_line("On the par threes through two holes, Corey is one over.", both, "", mode="round").ok
    steady = four.replace("2 under on the par 3s", "even on the par 3s")
    assert check_line("Corey has held steady on the par threes, but is one over on the par fours.", steady, "",
                      mode="round").ok
    assert check_line("Even the par threes punish a loose swing.", "Corey made 3.", "", mode="round").ok
    assert check_line("On the par threes, even Corey has to be careful.", "Corey made 3.", "", mode="round").ok
    assert check_line("The par threes are even tougher today.", "Corey made 3.", "", mode="round").ok
    assert check_line("Even on the par threes, club selection matters.", fact, "", mode="round").ok
    assert not check_line("Corey's even on the par threes.", fact, "", mode="round").ok
    assert not check_line("On the par threes, Corey is even.", fact, "", mode="round").ok
    assert check_line("The par threes have been kind, but Corey is two over par for the round.",
                      fact + " Round: Corey +2.", "", mode="round").ok
    assert check_line("The par threes have been kind, but Corey is two over for the round.",
                      fact + " Round: Corey +2.", "", mode="round").ok
    assert check_line("One over on this par three, a bogey.", "Corey made 4 on the par-3 hole, 1 over par (a bogey).", "",
                      mode="round").ok


def test_connector_log_source_on_real_uneekor_messages():
    from commentator.sources.connector_log import ConnectorLogSource
    from commentator.sources.gspro_sniffer import is_shot_message

    real = open("tests/data/uneekor_eyexo2_messages.jsonl").read().splitlines()
    stamp = "2026-10-04 21:21:28,185 [10] INFO  VGPconnect.UneekorConForm [(null)] - "
    heartbeat = stamp + '{"DeviceID":"UNEEKOREYEXO2","ShotNumber":83590,"ShotDataOptions":{"IsHeartBeat":true}}'
    src = ConnectorLogSource("unused")
    assert src.new_messages(heartbeat + "\n\0\0\0") == []  # first read only sets the starting point
    log_text = "\n".join([heartbeat] + [stamp + m for m in real] + ["   ", "\0" * 50, stamp + '{"DeviceID":"broken'])
    fresh = src.new_messages(log_text)
    shots = [m for m in fresh if is_shot_message(m)]
    # new_messages is a parser: it returns every message it can read (the leading heartbeat
    # included), not a filtered-to-new slice. Deduping shots lives in events() so that a shot in a
    # lagging rollover file isn't dropped for carrying a number the heartbeats already ran past.
    assert len(fresh) == len(real) + 1 and len(shots) == 2

    s = Shot.from_gspro(shots[0])
    assert round(s.ball_speed, 1) == 133.5 and round(s.carry, 1) == 217.4 and s.club is None  # no guess from dynamic loft
    # EYE XO2 leaves SpinAxis/TotalSpin at 0 and sends back/side spin instead
    assert round(s.total_spin) == round((1656**2 + 592**2) ** 0.5) and round(s.spin_axis, 1) == -19.7
    assert Shot.from_gspro(shots[1]).club is None  # 20.9 degrees of dynamic loft says nothing reliable
    putt = {"BallData": {"Speed": 8.0, "VLA": 2.0, "BackSpin": 100, "SideSpin": 0}, "ClubData": {"Loft": 3.0}}
    assert Shot.from_gspro(putt).club is None and Shot.from_gspro(putt).is_putt
    # A real EYE XO2 putt carries a sentinel VLA (99999) that from_gspro blanks to None, and the
    # monitor can't measure a rolling ball's launch. That must still read as a putt; treating a
    # None launch as "not a putt" sent every real putt down the full-shot path (and onto the next
    # hole). A dead-straight putt that reports a literal VLA 0.0 is a putt too.
    assert Shot.from_gspro({"BallData": {"Speed": 15.1, "VLA": 99999.0, "HLA": -2.6}}).is_putt
    assert Shot.from_gspro({"BallData": {"Speed": 11.4, "VLA": 0.0}}).is_putt
    # A fast strike is not a putt; nor is a slow soft lob with a genuine high launch.
    assert not Shot.from_gspro({"BallData": {"Speed": 120.0, "VLA": 4.0}}).is_putt
    assert not Shot.from_gspro({"BallData": {"Speed": 18.0, "VLA": 55.0}}).is_putt


async def test_prepared_flight_audio_plays_immediately(tmp_path):
    from commentator.models import Line
    from commentator.tts.base import TTS, Audio

    played: list[str] = []

    class SlowTTS(TTS):
        async def synthesize(self, text, voice, instructions=None):
            await asyncio.sleep(0.2)  # a slow CPU
            return Audio(samples=text, sample_rate=1)

    async def play(audio):
        played.append(audio.samples)
        await asyncio.sleep(0.01)

    cfg = Config(log_dir=str(tmp_path))
    speech = SpeechQueue(cfg, SlowTTS(), player=play, stopper=lambda: None)
    task = asyncio.create_task(speech.run())
    audio = await speech.prepare(Line("pbp", "Needs legs."))
    speech.say([Line("color", "A long setup line still going.")])
    started = asyncio.get_running_loop().time()
    speech.say_prepared(Line("pbp", "Needs legs."), audio)
    while "Needs legs." not in played:
        await asyncio.sleep(0.005)
    assert asyncio.get_running_loop().time() - started < 0.1  # no synthesis wait at impact
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    speech.say_prepared(Line("pbp", "Too late."), Audio(samples="Too late.", sample_rate=1),
                        deadline=time.monotonic() - 0.1)   # the ball's already down
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    assert "A long setup line still going." not in played  # cut off by the call
    assert "Too late." not in played


class _SetupScreen:
    """Serves the lie/slope/others regions and records which parts were asked for."""

    def __init__(self):
        self.reads: list[list[str]] = []
        self.last_read_seconds = 0.0
        self.last_capture_seconds = 0.0

    async def read_hud_async(self, parts):
        self.reads.append(list(parts))
        hud = Hud()
        if "lie" in parts:
            hud.lie = "rough"
        if "slope" in parts:
            hud.slope_updown, hud.slope_side, hud.slope_side_degrees = 2.0, "left", 1.0
        if "others" in parts:
            from commentator.hud import OtherPlayer
            hud.others = [OtherPlayer(name="Wes", to_pin="150 yards", score_to_par="E")]
        return hud

    async def snapshot_jpeg(self):
        return None


def _setup_engine(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    screen = _SetupScreen()
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=None, screen=screen)
    return engine, screen


async def test_a_tee_setup_keeps_the_holes_minimap_even_off_air(tmp_path):
    from PIL import Image

    from commentator.round import Round

    engine, screen = _setup_engine(tmp_path)
    engine.set_commentary(False)
    screen.detect_mirror = lambda: False
    screen.region = lambda name: None
    screen.grab = lambda region: Image.open("tests/fixtures/minimap_water_long.jpg")
    engine.current_course, engine.hole_number = "Test Links", 7
    engine.round = Round(league=engine.league, gspro_players=["Toby"], course="Test Links", scheduled_format=None,
                         holes=18, start_hole=1, is_league=False)
    await engine._emit_setup(Hud(player_text="Toby 1st (E) Shot 1 400 YDS", shot_number=1, score_to_par="E",
                                 to_pin="400 yards", lie=None))
    for _ in range(100):
        if engine.store.db.execute("SELECT COUNT(*) FROM hole_images").fetchone()[0]:
            break
        await asyncio.sleep(0.02)
    row = engine.store.db.execute("SELECT course, hole, ball_x, pin_x FROM hole_images").fetchone()
    assert (row["course"], row["hole"]) == ("Test Links", 7) and row["ball_x"] and row["pin_x"]


async def test_an_empty_setup_lie_is_read_again_unless_the_player_changes(tmp_path, monkeypatch):

    patch_engine(monkeypatch, "SETUP_LIE_RETRY_SECONDS", 0)
    engine, screen = _setup_engine(tmp_path)
    lies, sigs = iter([None, None, "fairway"]), iter([(0,) * 100] * 3)
    real = screen.read_hud_async

    async def flaky(parts):
        hud = await real(parts)
        hud.lie, hud.name_sig = next(lies), next(sigs)
        return hud
    screen.read_hud_async = flaky
    hud = Hud(player_text="Josh 2nd (E) Shot 2 126 YDS", shot_number=2, score_to_par="E", to_pin="126 yards")
    await engine._emit_setup(hud)
    assert hud.lie == "fairway" and screen.reads[1:] == [["lie", "player_name"]] * 2
    assert engine._setup_lies == {("Josh", 2, "126 yards"): "fairway"}

    # Another player's name cell on the re-read: their lie isn't this shot's.
    engine, screen = _setup_engine(tmp_path / "b")
    lies, sigs = iter([None, "rough"]), iter([(0,) * 100, (1,) * 100])
    real = screen.read_hud_async
    screen.read_hud_async = flaky
    hud = Hud(player_text="Josh 2nd (E) Shot 2 126 YDS", shot_number=2, score_to_par="E", to_pin="126 yards")
    await engine._emit_setup(hud)
    assert hud.lie is None and engine._setup_lies == {}

    # Struck during the re-reads: the setup is dropped rather than aired after the shot.
    engine, screen = _setup_engine(tmp_path / "c")
    lies, sigs = iter([None, "rough"]), iter([(0,) * 100] * 2)
    real = screen.read_hud_async

    async def swung(parts):
        hud = await flaky(parts)
        if parts == ["lie", "player_name"]:
            engine._shot_seq += 1
        return hud
    screen.read_hud_async = swung
    hud = Hud(player_text="Josh 2nd (E) Shot 2 126 YDS", shot_number=2, score_to_par="E", to_pin="126 yards")
    await engine._emit_setup(hud)
    assert engine._events.empty() and engine._setup_lies == {}


async def test_tiles_hidden_through_the_follow_are_read_at_the_next_setup(tmp_path):
    engine, screen = _setup_engine(tmp_path)
    real = screen.read_hud_async
    shown = {"carry (game)": "203.4", "total length": "214.8", "offline (raw)": "6.1"}

    async def with_tiles(parts):
        hud = await real(parts)
        if "tiles" in parts:
            hud.tiles = dict(shown)
        return hud
    screen.read_hud_async = with_tiles
    # The follow caught the last shot's total before GSPro hid the HUD: unconfirmed, and replaced.
    sid = engine.store.record_shot(player="Josh", hole="Hole 1", shot=Shot(ball_speed=130, club="5I", carry=201.2),
                                   before=Hud(shot_number=1), after=Hud(), tags=[], carry_game_yards=None,
                                   total_yards=152.0, offline_yards=None)
    rec = ShotRecord("Josh", Shot(ball_speed=130, club="5I", carry=201.2), "Hole 1", Hud(), [])
    engine._shot_seq = 7
    engine._tiles_wanted = 7
    engine._tiles_due[7] = (sid, rec, None, "yards", engine._hc, set())
    setup = Hud(player_text="Corey E Shot 1 391.5 YDS", shot_number=1, score_to_par="E", to_pin="391.5 yards")
    await engine._emit_setup(setup)
    assert "tiles" in screen.reads[-1]
    row = engine.store.db.execute("SELECT carry_game_yards, total_yards, offline_yards FROM shots WHERE id = ?",
                                  (sid,)).fetchone()
    assert tuple(row) == (203.4, 214.8, 6.1) and rec.hud.tiles["total length"] == "214.8" and rec.carry_game == 203.4
    # Done: the next setup doesn't read them again.
    await engine._emit_setup(Hud(player_text="Josh E Shot 2 180 YDS", shot_number=2, score_to_par="E",
                                 to_pin="180 yards"))
    assert "tiles" not in screen.reads[-1]

    # The shot before's tiles still up: this shot's never came up, so they aren't kept for it. Its
    # follow read one panel (no offline); the setup reads both.
    engine, screen = _setup_engine(tmp_path / "b")
    real = screen.read_hud_async
    screen.read_hud_async = with_tiles
    sid = engine.store.record_shot(player="Josh", hole="Hole 1", shot=Shot(ball_speed=90, club="9I", carry=120.0),
                                   before=Hud(shot_number=2), after=Hud(), tags=[], carry_game_yards=None,
                                   total_yards=None, offline_yards=None)
    engine._shot_seq = engine._tiles_wanted = 3
    engine._tiles_due[3] = (sid, rec, (203.4, None, 214.8, None), "yards", engine._hc, set())
    await engine._emit_setup(Hud(player_text="Corey E Shot 2 150 YDS", shot_number=2, score_to_par="E",
                                 to_pin="150 yards"))
    assert engine.store.db.execute("SELECT total_yards FROM shots WHERE id = ?", (sid,)).fetchone()[0] is None


async def test_a_setup_isnt_kept_for_the_impact_read_when_a_swing_lands_during_it(tmp_path):
    engine, screen = _setup_engine(tmp_path)
    hud = Hud(player_text="Josh 2nd (E) Shot 2 126 YDS", shot_number=2, score_to_par="E", to_pin="126 yards")
    await engine._emit_setup(hud)
    assert engine._setup_at_impact(time.monotonic()).player_text == hud.player_text

    # Josh swings and Sam is up while the rest of Josh's setup is read: Sam's swing mustn't be Josh's.
    engine, screen = _setup_engine(tmp_path / "b")
    real = screen.read_hud_async

    async def swung(parts):
        engine._shot_seq += 1
        engine.gspro.active_player = 1
        return await real(parts)
    screen.read_hud_async = swung
    await engine._emit_setup(Hud(player_text="Josh 2nd (E) Shot 2 126 YDS", shot_number=2, score_to_par="E",
                                 to_pin="126 yards"))
    assert engine._setup_at_impact(time.monotonic()) is None


async def test_emit_setup_reads_the_hud_before_the_model_and_skips_others_off_the_tee(tmp_path):
    engine, screen = _setup_engine(tmp_path)
    engine.cfg.commentary.preshot_rate = 1.0
    hud = Hud(player_text="Toby 2nd (+1) Shot 2 150 YDS", shot_number=2, score_to_par="+1",
              to_pin="150 yards", lie=None)
    await engine._emit_setup(hud)

    # Lie and slope are read in one pass BEFORE the model call, so the facts include them; off the tee
    # the heavier "others" region is skipped entirely.
    assert screen.reads == [["lie", "player_name", "slope"]]
    assert hud.lie == "rough" and hud.slope_side == "left"
    assert engine._setup_lies == {("Toby", 2, "150 yards"): "rough"}   # for the impact read to trust

    event = await engine._events.get()
    assert isinstance(event, PreShotEvent) and event.model_task is not None
    raws, facts_text = await event.model_task
    assert "Player:" in facts_text and raws.get("line") and raws.get("branches")  # pre-shot calls ran
    assert engine._events.empty()  # a non-tee setup posts no round-start
    # The slope is read only here, so it's kept for the shot record, even half a reading (up/down missed).
    real = screen.read_hud_async

    async def side_only(parts):
        hud = await real(parts)
        hud.slope_updown = None
        return hud

    screen.read_hud_async = side_only
    await engine._emit_setup(Hud(player_text="Toby 3rd (+1) Shot 3 40 YDS", shot_number=3, score_to_par="+1",
                                 to_pin="40 yards"))
    impact = Hud(player_text="Toby 3rd (+1) Shot 3 40 YDS", shot_number=3, to_pin="40 yards")
    engine._use_setup_lie(impact)
    assert (impact.slope_updown, impact.slope_side, impact.slope_side_degrees) == (None, "left", 1.0)


async def test_late_in_a_league_round_the_others_are_read_only_on_air(tmp_path):
    # Late in a league round the opponents' board feeds only the stakes commentary.
    from commentator.round import Round

    engine, screen = _setup_engine(tmp_path)
    engine.round = Round(league=engine.league, gspro_players=["Toby"], course="X", scheduled_format=None, holes=9)
    engine.round.seq = 8
    hud = lambda: Hud(player_text="Toby 2nd (+1) Shot 2 150 YDS", shot_number=2, score_to_par="+1",
                      to_pin="150 yards")
    await engine._emit_setup(hud())
    engine.set_commentary(False)
    await engine._emit_setup(hud())
    assert [r[-1] for r in screen.reads] == ["others", "slope"]


def test_finish_capture_uses_the_next_shots_impact_snapshot(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot

    engine, _ = _setup_engine(tmp_path)
    store = engine.store

    def rec():
        return store.record_shot(player="Toby", hole="hole 1 par 4", shot=Shot(club="DR", carry=250),
                                 before=Hud(lie="tee", to_pin="150 yards"), after=Hud(lie="fairway"),
                                 tags=[], carry_game_yards=250, total_yards=255, offline_yards=1,
                                 course="X", to_pin_yards=150.0, fmt="scramble", attributed=True)

    # Drive stashed with its impact snapshot (ball sat on the tee, 137m to the pin). Snapshot tuple is
    # (to_pin_by, hole_by, hole_outs_by, gimmies_by, _penalties, current_hole, shot_number_by).
    sid = rec()
    engine._pending_finish[0] = (sid, engine._idx_snap(({0: 137.16}, {0: 0}, {}, {}, {}, 0, {}), 0))
    # Next shot's impact snapshot: the drive came to rest 13.716 m (~15 yd) away, same hole.
    engine._resolve_pending_finish(0, ({0: 13.716}, {0: 0}, {}, {}, {}, 0, {}))
    row = store.db.execute("SELECT finish_yards FROM shots WHERE id=?", (sid,)).fetchone()
    assert abs(row["finish_yards"] - 15.0) < 0.1          # 13.716 m converted to yards, not left as 137

    # A shot that holes out (hole advances + hole-out counter up) finishes at 0.
    sid2 = rec()
    engine._pending_finish[0] = (sid2, engine._idx_snap(({0: 30.0}, {0: 0}, {0: 0}, {}, {}, 0, {}), 0))
    engine._resolve_pending_finish(0, ({0: 350.0}, {0: 1}, {0: 1}, {}, {}, 1, {}))   # new hole, +1 hole-out
    assert store.db.execute("SELECT finish_yards FROM shots WHERE id=?", (sid2,)).fetchone()["finish_yards"] == 0.0

    # The log lagging onto a new tee: at the tee shot it still shows the last hole with the ball by the
    # cup (0.6 m, against the screen's 188.5 yards), and that hole's hole-out lands by the next shot.
    # That's not this tee shot holing out; the finish is left for the next stroke's distance instead.
    sid3 = rec()
    engine._pending_finish[0] = (sid3, {**engine._idx_snap(({0: 0.6}, {0: 0}, {0: 0}, {}, {}, 0, {}), 0),
                                        "hud_yards": 188.5})
    engine._resolve_pending_finish(0, ({0: 22.7}, {0: 1}, {0: 1}, {}, {}, 1, {}))
    assert store.db.execute("SELECT finish_yards FROM shots WHERE id=?", (sid3,)).fetchone()["finish_yards"] is None
    # The two agreeing is the normal case, and still resolves.
    sid4 = rec()
    engine._pending_finish[0] = (sid4, {**engine._idx_snap(({0: 137.16}, {0: 0}, {}, {}, {}, 0, {}), 0),
                                        "hud_yards": 150.0})
    engine._resolve_pending_finish(0, ({0: 13.716}, {0: 0}, {}, {}, {}, 0, {}))
    assert abs(store.db.execute("SELECT finish_yards FROM shots WHERE id=?", (sid4,)).fetchone()["finish_yards"] - 15.0) < 0.1


async def test_stakes_facts_fire_late_and_read_the_card(tmp_path):
    from commentator.hud import OtherPlayer
    from commentator.round import Round

    engine, _ = _setup_engine(tmp_path)
    lg = engine.league
    r = Round(league=lg, gspro_players=["MikeD", "SarahK"], course="X", scheduled_format="best_ball",
              is_league=True, holes=9)
    r.seq = 7                      # hole 7 of 9 -> 3 to play (including this one)
    engine.round = r
    hud = Hud(score_to_par="+1", others=[OtherPlayer("SarahK", "10 yards", "E")])
    facts = engine._stakes_facts(hud, "MikeD")
    assert any("3 holes to play" in f for f in facts)              # off-by-one fixed
    assert any("1 back of" in f for f in facts)                    # +1 vs E
    # Outright leader is told he leads, not that he "shares" it.
    lead = engine._stakes_facts(Hud(score_to_par="E", others=[OtherPlayer("SarahK", "10 yards", "+2")]), "MikeD")
    assert any("leads on the card" in f for f in lead) and not any("shares" in f for f in lead)


def test_score_banner_parsing():
    from commentator.hud import parse_score_banner

    assert parse_score_banner(["DBL", "BOGEY"]) == ("Double Bogey", 2)  # matches before plain BOGEY
    assert parse_score_banner(["BIRDIE"]) == ("Birdie", -1)
    assert parse_score_banner(["PAR"]) == ("Par", 0)
    assert parse_score_banner(["EAGLE"]) == ("Eagle", -2)
    assert parse_score_banner(["TRIPLE", "BOGEY"]) == ("Triple Bogey", 3)
    assert parse_score_banner(["BOGEY"]) == ("Bogey", 1)
    assert parse_score_banner(["HOLE IN ONE"]) == ("Ace", None)
    assert parse_score_banner([]) is None and parse_score_banner(["0.0", "9.7"]) is None
    # "FOR BIRDIE"/"FOR BOGEY" is the pre-shot prompt, not a result: the hole isn't over yet.
    assert parse_score_banner(["FOR", "BIRDIE"]) is None
    assert parse_score_banner(["FOR BOGEY"]) is None
    # 3.59 shows the strokes, not a name: named from the hole's par when known.
    assert parse_score_banner(["SCORE: 7"], par=4) == ("Triple Bogey", 3)
    assert parse_score_banner(["SCORE:", "3"], par=4) == ("Birdie", -1)
    assert parse_score_banner(["SCORE: 1"], par=3) == ("Ace", None)
    assert parse_score_banner(["SCORE: 9"], par=3) == ("Score 9", 6)
    assert parse_score_banner(["SCORE: 5"]) == ("Score 5", None)


def test_pick_reaction_uses_the_banner_for_putts():
    from commentator.flight_pick import FlightPlan, pick_reaction

    putt = FlightPlan(player="Toby", to_pin="10 feet", is_putt=True,
                      reactions={"holed": "drained it", "short": "left short", "past": "ran by"})
    assert pick_reaction(putt, "green", 10.0, 2.0, holed=True)[0] == "holed"   # banner up: made, ignore roll
    assert pick_reaction(putt, "green", 10.0, 9.9, holed=False)[0] == "short"  # no banner: didn't drop
    assert pick_reaction(putt, "green", 10.0, 13.0, holed=False)[0] == "past"  # no banner, ran past
    assert pick_reaction(putt, "green", 10.0, 11.0, holed=False)[0] == "past"  # a putt that just runs by is past, not short
    assert pick_reaction(putt, "green", 10.0, 9.9, holed=None)[0] == "short"   # no log/banner: never a guessed make
    assert pick_reaction(putt, "green", 17.2, 15.7, holed=None)[0] == "short"  # 51ft putt stopping 4ft short


def test_pick_reaction_takes_the_lip_lines_and_leaves_a_flagstick_to_the_model():
    from commentator.flight_pick import FlightPlan, pick_reaction

    putt = FlightPlan(player="Toby", to_pin="37 feet", is_putt=True,
                      reactions={"holed": "drained it", "short": "left short", "past": "ran by",
                                 "gimme": "great lag", "lip_out": "spun out", "lip_in": "side door"})
    assert pick_reaction(putt, "green", 12.0, 9.0, holed=False, conceded=True, cup="lip_out") == ("lip_out", "spun out")
    assert pick_reaction(putt, "green", 12.0, 13.0, holed=False, cup="lip_out") == ("lip_out", "spun out")
    assert pick_reaction(putt, "green", 12.0, 12.0, holed=True, cup="lip_in") == ("lip_in", "side door")
    plain = FlightPlan(player="Toby", to_pin="37 feet", is_putt=True,
                       reactions={"holed": "drained it", "short": "left short", "past": "ran by", "lip_out": "null"})
    assert pick_reaction(plain, "green", 12.0, 13.0, holed=False, cup="lip_out")[0] == "past"   # no usable line
    assert pick_reaction(plain, "green", 12.0, 12.0, holed=True, cup="lip_in")[0] == "holed"
    chip = FlightPlan(player="Toby", to_pin="20 yards", reactions={"green": "on the dance floor"})
    assert pick_reaction(chip, "green", 20, None, cup="flagstick") is None
    assert pick_reaction(chip, "green", 20, None, cup="lip_out") is None


def test_pick_reaction_maps_lies_and_putt_rolls():
    from commentator.flight_pick import FlightPlan, pick_reaction

    full = FlightPlan(player="Toby", to_pin="150 yards",
                      reactions={"green": "on the dance floor", "rough": "missed right", "sand": "in the trap"})
    assert pick_reaction(full, "green", 150, None) == ("green", "on the dance floor")
    assert pick_reaction(full, "sand", 150, None) == ("sand", "in the trap")
    assert pick_reaction(full, "bunker", 150, None) == ("sand", "in the trap")  # GSPro's "bunker" -> sand branch
    assert pick_reaction(full, "tee", 150, None) is None  # no branch for that lie -> model fallback
    assert pick_reaction(full, "fairway", 150, None) is None  # lie maps but no fairway line written

    putt = FlightPlan(player="Toby", to_pin="10 feet", is_putt=True,
                      reactions={"holed": "drained it", "short": "left short", "past": "ran by"})
    assert pick_reaction(putt, "green", 10.0, 9.8)[0] == "short"   # reaching the hole isn't a make
    assert pick_reaction(putt, "green", 10.0, 9.8, holed=True)[0] == "holed"   # log/banner said holed
    assert pick_reaction(putt, "green", 10.0, 6.0)[0] == "short"   # came up well short
    assert pick_reaction(putt, "green", 10.0, 13.0)[0] == "past"   # ran past
    assert pick_reaction(putt, "green", None, 9.8) is None          # no start distance -> fallback


def test_a_long_putt_in_the_gimme_circle_takes_its_gimme_line():
    from commentator.flight_pick import FlightPlan, pick_reaction
    from commentator.prompts import preshot_branch_prompt, preshot_branch_schema

    lag = FlightPlan(player="Dan", to_pin="61 feet", is_putt=True,
                     reactions={"holed": "drained it", "short": "left short", "past": "ran by", "gimme": "lag to tap-in"})
    assert pick_reaction(lag, "green", 20.3, 19.0, holed=False, conceded=True) == ("gimme", "lag to tap-in")
    assert pick_reaction(lag, "green", 20.3, 19.0, holed=False)[0] == "short"   # a plain miss: not a gimme
    short = FlightPlan(player="Dan", to_pin="8 feet", is_putt=True, reactions={"short": "left short"})
    assert pick_reaction(short, "green", 2.7, 2.5, conceded=True) is None   # no gimme line: the live call
    assert pick_reaction(short, "green", 2.7, 3.5, conceded=True) is None   # never "past, another putt"
    reacts = lambda **k: preshot_branch_schema(["pbp"], True, **k)["properties"]["reaction_lines"]["required"]
    assert "gimme" in reacts(lag=True) and "gimme" not in reacts()
    kw = dict(player="Dan", team=None, hole="Hole 1", facts=[], recent_lines=[], speaker="pbp", is_putt=True)
    assert "gimme (" in preshot_branch_prompt(**kw, lag=True)[0] and "gimme" not in preshot_branch_prompt(**kw)[0]


async def test_only_a_putt_past_the_lag_distance_asks_for_a_gimme_line(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    llm = FakeLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=llm, segment_llm=None,
                    speech=SpeechQueue(cfg, ConsoleTTS()), screen=_SetupScreen(), rng=random.Random(0))
    engine.flight_llm = llm
    for to_pin, asked in (("35 feet", True), ("25 feet", False)):
        llm.prompts.clear()
        await engine.handle_preshot(PreShotEvent(hud=Hud(player_text=f"Toby 2nd Shot 2 {to_pin}", shot_number=2,
                                                         lie="green", to_pin=to_pin)))
        branch = next(p for p in llm.prompts if "PRE-PUTT BRANCHES" in p)
        assert ("gimme (" in branch) is asked, to_pin
    assert engine._build_reactions({"reaction_lines": {"gimme": "Great lag, tap-in par."}}, True) == \
        {"gimme": "Great lag, tap-in par."}


async def test_the_branch_prompt_sees_the_last_flight_calls_and_a_shot_out_of_reach_aims_off_the_flag(tmp_path):
    from commentator.models import Line

    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    llm = FakeLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=llm, segment_llm=None,
                    speech=SpeechQueue(cfg, ConsoleTTS()), screen=_SetupScreen(), rng=random.Random(0))
    engine.flight_llm = llm
    for i in range(10):
        engine._write_transcript([Line(engine.speakers[0], f"Peeling away to the right, call {i}.")], "flight")
    engine._write_transcript([Line(engine.speakers[0], "What a strike.")], "shot")
    engine.current_par = 5
    drives = {}
    engine.store.length_norm = lambda player, club=None: drives
    for lie, to_pin, drive, far in (("tee", "426 yards", None, True), ("tee", "280 yards", None, False),
                                    ("fairway", "250 yards", None, False), ("fairway", "250 yards", 210, True),
                                    ("fairway", "225 yards", 210, False), ("deep rough", "200 yards", 210, True)):
        drives.update(n=10, avg_total=drive)   # the player's usual drive (None: too few on record)
        llm.prompts.clear()
        await engine.handle_preshot(PreShotEvent(hud=Hud(player_text=f"MikeD 1st Shot 1 {to_pin}", shot_number=1,
                                                         lie=lie, to_pin=to_pin)))
        branch = next(p for p in llm.prompts if "PRE-SHOT BRANCHES" in p)
        calls = branch.split("last mid-flight calls", 1)[1]
        assert "call 1." not in calls and "- Peeling away to the right, call 2." in calls and "call 9." in calls
        assert "What a strike" not in calls
        assert ("No flight line mentions the flag" in branch) is far, (lie, to_pin, drive)


def test_the_booth_knows_when_the_green_was_never_the_target(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None,
                    speech=SpeechQueue(cfg, ConsoleTTS()), screen=_SetupScreen(), rng=random.Random(0))
    engine.store.length_norm = lambda player, club=None: {"n": 10, "avg_total": 250}
    engine.current_par = 4
    # Clicked 60 yards out with the pin at 150: a punch out, whatever the reach.
    assert "aimed at a spot about 60 yards out" in engine._off_flag("Mike", "fairway", "150 yards", aim=(0, -67))
    assert engine._off_flag("Mike", "fairway", "150 yards", aim=(30, 339)) is None   # a draw at the flag
    assert "tree" in engine._off_flag("Mike", "fairway", "150 yards", stymie=True)
    [fact] = engine._reach_facts("Mike", "fairway", "150 yards", (0, -67), "fairway")
    assert "never the plan" in fact
    # From deep rough (0.69 of the carry) 230 out is beyond a 275-yard reach; 150 is well inside it.
    assert "out of Mike's reach" in engine._reach_facts("Mike", "deep rough", "230 yards", None, "fairway")[0]
    assert "within Mike's reach even so" in engine._reach_facts("Mike", "deep rough", "150 yards", None, "rough")[0]
    assert engine._reach_facts("Mike", "deep rough", "150 yards", None, "green") == []
    assert engine._reach_facts("Mike", "fairway", "230 yards", None, "rough") == []   # a clean lie: nothing to excuse
    assert engine._reach_facts("Mike", "deep rough", "230 yards", None, "green") == []   # it got there anyway
    assert "out of Mike's reach" in engine._reach_facts("Mike", "deep rough", "165 yards", None, "rough", 40)[0]
    # A click level with the ball, off to the side: a chip out sideways
    assert "out to the right" in engine._off_flag("Mike", "deep rough", "130 yards", aim=(200, -338))


async def test_run_loop_cancel_keeps_the_current_setups_plan(tmp_path):
    # The run loop calls _cancel_preshot() right before handle_preshot for a new setup. That must
    # not cancel the model call _emit_setup started for this same setup, or no plan gets built.
    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.commentary.preshot_rate = 0.0
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None,
                    speech=SpeechQueue(cfg, ConsoleTTS()), screen=_SetupScreen(), rng=random.Random(0))
    hud = Hud(player_text="Toby 2nd (+1) Shot 2 150 YDS", shot_number=2, score_to_par="+1", to_pin="150 yards")
    await engine._emit_setup(hud)
    event = await engine._events.get()
    engine._cancel_preshot()
    await engine.handle_preshot(event)
    assert engine.plan is not None


async def test_emit_setup_ignores_the_finished_rounds_stale_hud(tmp_path):
    # After the sign-off GSPro's HUD still showed the last green, read as a setup, and a pre-shot line
    # ("a tap-in for par on eighteen") aired after the closer. Only a new opening tee counts then.
    import time as _time
    from commentator.round import Round
    engine, screen = _setup_engine(tmp_path)
    engine.round = Round(league=engine.league, gspro_players=["Toby"], course="X", scheduled_format=None, holes=9)
    engine.round.ended = True
    engine._round_ended_at = _time.monotonic()
    await engine._emit_setup(Hud(player_text="Toby Shot 4 0 FT 2", shot_number=4, to_pin="0 feet 2 inches"))
    assert screen.reads == [] and engine._events.empty()
    engine._round_ended_at -= 1000   # long after, but nothing hit since: still the stale HUD
    await engine._emit_setup(Hud(player_text="Toby Shot 4 4349 FT 9", shot_number=4, to_pin="4349 feet 9 inches"))
    assert screen.reads == [] and engine._events.empty()
    engine.gspro.fires += 1          # GSPro logged a new shot: a setup is commentary again
    await engine._emit_setup(Hud(player_text="Toby Shot 2 150 YDS", shot_number=2, to_pin="150 yards"))
    assert isinstance(await engine._events.get(), PreShotEvent)


async def test_a_stroke_played_before_its_setup_settled_is_not_a_mulligan(tmp_path):
    # Paul putted before his setup settled; the HUD still showed that stroke as the ball rolled, and the
    # late read was called a mulligan ("Paul replays this 30-footer"). A stroke that was set up first
    # and comes back is still a mulligan.
    from commentator.round import Round
    engine, _ = _setup_engine(tmp_path)
    r = engine.round = Round(league=engine.league, gspro_players=["Toby"], course="X", scheduled_format=None,
                             holes=18)

    def swing(n):
        engine.state.record_shot(ShotRecord("Toby", Shot(ball_speed=60, club="7I"), "Hole 1",
                                            Hud(lie="green", to_pin="40 yards"), [], round_id=r.id,
                                            hole_seq=r.seq, lie_before="rough", shot_number=n,
                                            to_pin_before="40 yards"))

    swing(3)
    await engine._emit_setup(Hud(player_text="Toby 3rd (+1) Shot 3 40 YDS", shot_number=3, score_to_par="+1",
                                 to_pin="40 yards"))
    assert engine._events.empty()
    await engine._emit_setup(Hud(player_text="Toby 3rd (+1) Shot 3 40 YDS", shot_number=3, score_to_par="+1",
                                 to_pin="40.1 yards"))   # another read of it, the distance read a hair off
    assert engine._events.empty()
    hud = Hud(player_text="Toby 4th (+1) Shot 4 40 YDS", shot_number=4, score_to_par="+1", to_pin="40 yards")
    await engine._emit_setup(hud)
    await (await engine._events.get()).model_task
    swing(4)
    again = Hud(player_text="Toby 4th (+1) Shot 4 40 YDS", shot_number=4, score_to_par="+1", to_pin="40 yards")
    await engine._emit_setup(again)
    _, facts_text = await (await engine._events.get()).model_task
    assert "mulligan" in facts_text and again._mulligan
    swing(4)   # taken back again
    await engine._emit_setup(Hud(player_text="Toby 4th (+1) Shot 4 40 YDS", shot_number=4, score_to_par="+1",
                                 to_pin="40.1 yards"))
    assert isinstance(await engine._events.get(), PreShotEvent)


async def test_a_take_back_after_the_box_showed_a_partner_is_a_mulligan_and_drops_the_partners_plan(tmp_path):
    # Kiawah's 10th: Dan re-teed twice with no setup of his read between swings; the box showed Derek, so
    # Dan's setups were dropped as late reads and Derek's flight call aired over Dan's mulligans.
    from commentator.flight_pick import FlightPlan
    from commentator.round import Round
    engine, _ = _setup_engine(tmp_path)
    r = engine.round = Round(league=engine.league, gspro_players=["Toby", "Sam"], course="X",
                             scheduled_format=None, holes=18)
    engine.state.record_shot(ShotRecord("Toby", Shot(ball_speed=150, club="DR"), "Hole 1",
                                        Hud(lie="water", to_pin="200 yards"), [], round_id=r.id, hole_seq=r.seq,
                                        lie_before="rough", shot_number=1, to_pin_before="400 yards"))
    await engine._emit_setup(Hud(player_text="Sam Shot 1 400 YDS", shot_number=1, to_pin="400 yards"))
    await (await engine._events.get()).model_task
    engine.plan = FlightPlan(player="Sam", to_pin="400 yards")
    await engine._emit_setup(Hud(player_text="Toby Shot 1 400 YDS", shot_number=1, to_pin="400 yards"))
    assert not engine._events.empty() and isinstance(engine._events.get_nowait(), PreShotEvent)
    assert engine.plan is None


async def test_a_setup_still_showing_a_stroke_that_finished_the_hole_is_dropped(tmp_path):
    # Drew's 10-footer was conceded, but the next setup read still showed "Shot 6, 9 FT 9": it was called
    # a mulligan and the booth announced a replay that never happened.
    from commentator.round import Round
    engine, _ = _setup_engine(tmp_path)
    r = engine.round = Round(league=engine.league, gspro_players=["Toby"], course="X", scheduled_format=None,
                             holes=18)

    def putt(n, outcome):
        engine.state.record_shot(ShotRecord("Toby", Shot(ball_speed=5, club="PT"), "Hole 1",
                                            Hud(lie="green", to_pin="9 feet 9 inches"), [], round_id=r.id,
                                            hole_seq=r.seq, lie_before="rough", shot_number=n,
                                            to_pin_before="9 feet 9 inches", outcome=outcome))   # the test screen reads rough

    def setup():
        return Hud(player_text="Toby 6th (+1) Shot 6 9 FT 9", shot_number=6, score_to_par="+1", to_pin="9 feet 9 inches")

    putt(5, "missed")
    await engine._emit_setup(setup())
    await (await engine._events.get()).model_task
    putt(6, "conceded")
    await engine._emit_setup(setup())
    assert engine._events.empty()


async def test_emit_setup_reads_others_and_opens_the_round_on_the_tee(tmp_path):
    engine, screen = _setup_engine(tmp_path)
    hud = Hud(player_text="Toby E Shot 1 400 YDS", shot_number=1, score_to_par="E", to_pin="400 yards")
    await engine._emit_setup(hud)

    assert screen.reads == [["lie", "player_name", "slope", "others"]]
    assert [o.name for o in hud.others] == ["Wes"]
    kinds = []
    while not engine._events.empty():
        kinds.append(type(await engine._events.get()).__name__)
    assert kinds == ["RoundStartEvent", "PreShotEvent"]


async def test_a_setup_a_swing_overtook_isnt_kept_for_the_chat(tmp_path):
    import time
    engine, _ = _setup_engine(tmp_path)
    hud = lambda: Hud(player_text="Toby E Shot 2 150 YDS", shot_number=2, score_to_par="E", to_pin="150 yards")
    engine._shot_seq, engine._player = 5, lambda *_: "Toby"
    await engine._emit_setup(hud(), (4, None, time.monotonic()))   # Toby swung while it was read
    assert not engine._setups_seen
    engine, _ = _setup_engine(tmp_path)
    engine._shot_seq, engine._player = 5, lambda *_: "Toby"
    await engine._emit_setup(hud(), (5, None, time.monotonic() - 2))
    (at, brief), = engine._setups_seen
    assert abs(time.time() - 2 - at) < 0.5 and brief.startswith("Toby setting up shot 2, 150 yards to the pin")


async def test_a_setup_the_chat_knows_says_what_its_for_and_the_trouble_on_the_map(tmp_path):
    from types import SimpleNamespace

    from commentator.engine import Engine

    brief = Engine._setup_brief
    assert brief(Hud(shot_number=5, lie="Green", to_pin="4 yards"), "Toby", hole=7, par=4) \
        == "Toby setting up shot 5 on hole 7 (par 4), a 12-foot putt, for bogey"
    assert brief(Hud(shot_number=3, lie="Rough", to_pin="30 yards", club="SW"), "Toby", hole=7, par=4) \
        == "Toby setting up shot 3 on hole 7 (par 4), 30 yards to the pin, from the rough, with SW, up and down for par"
    assert brief(Hud(shot_number=2, lie="Fairway", to_pin="150 yards"), "Toby", up=True, hole=7, par=4) \
        == "Toby is up, shot 2 on hole 7 (par 4), 150 yards to the pin, from the fairway"
    engine, _ = _setup_engine(tmp_path)
    hud = Hud(player_text="Toby E Shot 2 150 YDS", shot_number=2, score_to_par="E", to_pin="150 yards", lie="Fairway")
    hud._chat_setup = entry = [0.0, "Toby setting up shot 2"]
    facts = ["Hole layout: water down the left.", "Pin: on the back left of the green.",
             "Hole layout: a bunker right, about 140 to 150 yards out."]
    read = SimpleNamespace(seconds=0.1, facts=lambda *_: facts, stymied=lambda *_: False, named=lambda *_: None,
                           hazards=lambda *_: [], strategy=lambda *_: None)

    async def minimap():
        return read
    await engine._preshot_model(hud, "Toby", [], asyncio.create_task(minimap()))
    assert entry[1] == ("Toby setting up shot 2; trouble: water down the left; "
                        "a bunker right, about 140 to 150 yards out")


def test_club_box_parsing():
    from commentator.hud import parse_club

    assert parse_club(["Driver", "CLUB", "RH"]) == {"club": "DR", "handed": "RH"}
    assert parse_club(["7 Iron", "CLUB", "LH"]) == {"club": "7I", "handed": "LH"}
    assert parse_club(["3 Wood"])["club"] == "3W" and parse_club(["4 Hybrid"])["club"] == "4H"
    assert parse_club(["Sand Wedge"])["club"] == "SW" and parse_club(["Putter"])["club"] == "PT"
    assert parse_club(["L Wedge", "CLUB", "LH"]) == {"club": "LW", "handed": "LH"}   # GSPro's short names
    assert parse_club(["P Wedge"])["club"] == "PW" and parse_club(["GWedge"])["club"] == "GW"
    assert parse_club(["CLUB"]) == {}
    assert parse_club(["5 lron", "RIGHT", "HAND"]) == {"club": "5I", "handed": "RH"}   # OCR'd capital I
    assert parse_club(["4 1ron"])["club"] == "4I"
    assert parse_club(["Driver", "RIGHT HÁND"]) == {"club": "DR", "handed": "RH"}   # OCR'd at 3584x1008


def test_driver_shown_off_the_deck_is_a_three_wood():
    from commentator.hud import deck_club

    assert deck_club("DR", 1, "tee") == "DR" and deck_club("DR", 3, "Tee") == "DR"   # a re-tee after OB
    assert deck_club("DR", 2, "fairway") == "3W" and deck_club("DR", None, "deep rough") == "3W"
    assert deck_club("DR", 2, None) == "3W" and deck_club("DR", None, None) == "DR"   # unknown: leave it
    assert deck_club("5I", 2, "fairway") == "5I"


def test_regions_adjust_to_the_screen_shape():
    from commentator.config import DEFAULT_REGIONS, Region

    top = Region(left=0.5, top=0.1, width=0.2, height=0.2, aspect=1.6)
    bottom = top.model_copy(update={"anchor": "bottom", "top": 0.7})
    middle = top.model_copy(update={"anchor": "middle", "top": 0.3})
    # At the calibration shape nothing moves.
    assert top.to_pixels(1600, 1000) == (800, 100, 320, 200)
    assert bottom.to_pixels(1600, 1000) == (800, 700, 320, 200)
    # 16:9: the HUD is drawn to the width, so panels are taller and sit farther from their edge.
    r = (1920 / 1080) / 1.6
    assert top.to_pixels(1920, 1080) == (960, round(0.1 * r * 1080), 384, round(0.2 * r * 1080))
    assert bottom.to_pixels(1920, 1080)[1] == round((1 - 0.1 * r - 0.2 * r) * 1080)
    assert middle.to_pixels(1920, 1080)[1] == round((0.5 - 0.1 * r - 0.1 * r) * 1080)
    # A region without an aspect, or in pixels, is used as written.
    assert Region(left=0.5, top=0.1, width=0.2, height=0.2).to_pixels(1920, 1080) == (960, 108, 384, 216)
    assert Region(left=5, top=10, width=20, height=20, aspect=1.6).to_pixels(1920, 1080) == (5, 10, 20, 20)
    # Wider than 16:9 GSPro draws to the height: a box is as tall and as far down as on a 16:9 screen
    # of the same height. Across, a box keeps its fractions, unless it says which side its panel is
    # pinned to; then it's the 16:9 box, that far from that side (or the middle).
    for reg in (top, bottom, middle):
        wide, std = reg.to_pixels(2560, 1080), reg.to_pixels(1920, 1080)
        assert wide[1::2] == std[1::2]
        assert wide[0::2] == (round(0.5 * 2560), round(0.2 * 2560))
    right = top.model_copy(update={"side": "right"})
    l, _, w, _ = right.to_pixels(2560, 1080)
    sl, _, sw, _ = right.to_pixels(1920, 1080)
    assert w == sw and 2560 - l - w == 1920 - sl - sw
    centre = top.model_copy(update={"side": "center"})
    l, _, w, _ = centre.to_pixels(2560, 1080)
    sl, _, sw, _ = centre.to_pixels(1920, 1080)
    assert w == sw and l + w / 2 - 1280 == sl + sw / 2 - 960
    # The player grid reflows on 21:9: five cards across, so slot 5 ends row 1 and slot 6 starts row 2.
    from commentator.config import NEW_UI_REGIONS
    slot = {i: NEW_UI_REGIONS[f"setup_slot_{i}"].to_pixels(3440, 1440) for i in range(1, 9)}
    pitch = slot[2][0] - slot[1][0]
    assert slot[5][1] == slot[1][1] and abs(slot[5][0] - slot[4][0] - pitch) <= 1
    assert abs(slot[6][0] - slot[1][0]) <= 1 and slot[6][1] > slot[1][1] + slot[1][3]
    # Every default stays on screen on a tall 4:3 and a 21:9 ultrawide.
    for w, h in ((1600, 1200), (3440, 1440), (3840, 2160)):
        for reg in DEFAULT_REGIONS.values():
            left, t, width, height = reg.to_pixels(w, h)
            assert 0 <= t and t + height <= h and height > 0


def test_hud_boxes_follow_their_panels_on_a_32x9_screen():
    """Wider than 16:9, GSPro lays its HUD out as on a 16:9 screen as tall, each panel pinned to its
    side: on 3840x1080 a box is the size it is on 1920x1080, as far from its edge (measured on GSPro
    4.x, 2026-11-15). A box as wide a share of the screen as on 16:9 took in the course beside its panel
    and lost the hole's length."""
    from commentator.config import DEFAULT_REGIONS
    from commentator.screen import _MIRROR_PROBE, mirrored_region

    hud = ("player_box", "player_name", "hole_box", "tiles", "tiles_left", "lie", "club", "minimap", "slope",
           "others")
    boxes = {n: DEFAULT_REGIONS[n] for n in hud} | {"mirror probe": _MIRROR_PROBE}
    boxes |= {f"{n} (lefty)": mirrored_region(r) for n, r in boxes.items()}
    for name, reg in boxes.items():
        l, t, w, h = reg.to_pixels(3840, 1080)
        sl, st, sw, sh = reg.to_pixels(1920, 1080)
        assert abs(w - sw) <= 1 and (t, h) == (st, sh), name
        gap, sgap = (l, sl) if reg.side == "left" else (3840 - l - w, 1920 - sl - sw)
        assert abs(gap - sgap) <= 1, name


def test_mixtape_16x9_frames_read_with_the_16x10_defaults():
    pytest.importorskip("rapidocr")
    frame = "data/screens/mix_h1_second_shot_hud_t0064.png"
    if not os.path.isfile(frame):
        pytest.skip("GSPro frames not downloaded")
    from PIL import Image
    from commentator.config import ScreenConfig
    from commentator.screen import Screen

    cfg = ScreenConfig()
    hud = Screen(cfg).read_hud(["player_box", "hole_box", "tiles", "lie", "slope"], Image.open(frame).convert("RGB"))
    assert (hud.shot_number, hud.par, hud.hole_length, hud.lie) == (2, 4, "359 yards", "rough")
    assert hud.tiles["total length"] == "278.2" and hud.tiles["total spin"] == "1903"
    assert (hud.slope_updown, hud.slope_side) == (4.7, "left")


def test_config_regions_merge_with_defaults():
    from commentator.config import DEFAULT_REGIONS, ScreenConfig

    cfg = ScreenConfig.model_validate({"regions": {"lie": {"left": 0.8, "top": 0.5, "width": 0.2, "height": 0.1}}})
    assert cfg.regions["lie"].left == 0.8
    assert set(cfg.regions) == set(DEFAULT_REGIONS)


def test_files_saved_by_windows_tools_load(tmp_path):
    from commentator.config import load_config

    league = tmp_path / "league.json"
    league.write_bytes(b"\xef\xbb\xbf" + b'{"teams": [{"name": "A", "players": [{"name": "Toby"}]}]}')
    assert League.load(league).players == ["Toby"]
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(b"\xef\xbb\xbf" + b"league_file: x.json\n")
    assert load_config(cfg).league_file == "x.json"


def test_dotenv_scopes_the_key_to_the_booth(tmp_path, monkeypatch):
    import os

    from commentator.dotenv import load_env

    monkeypatch.setenv("ANTHROPIC_API_KEY", "machine-wide-key")
    env = tmp_path / ".env"
    env.write_bytes(b"\xef\xbb\xbf# booth only\nANTHROPIC_API_KEY=\"sk-ant-booth\"\nEMPTY=\n")
    assert load_env(env) == ["ANTHROPIC_API_KEY"]
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-booth"
    assert load_env(tmp_path / "missing") == []


def test_pronunciations_respell_names_for_the_voice_only():
    from commentator.league import League

    lg = League({"pronunciations": {"Szabo": "Sah-bo"}, "teams": []})
    assert lg.spoken("Leo Szabo and the Szabos, Szabo's putt.") == \
        "Leo Sah-bo and the Sah-bos, Sah-bo's putt."
    assert lg.spoken("Szaboy") == "Szaboy"
    assert "pronunciations" not in lg.prompt_text()


async def test_speech_voices_the_respelled_text():
    import asyncio

    from commentator.league import League
    from commentator.models import Line
    from commentator.tts.base import TTS, Audio

    heard: list[str] = []

    class RecTTS(TTS):
        async def synthesize(self, text, voice, instructions=None):
            heard.append(text)
            return Audio(samples=None, sample_rate=1)

    async def fake_play(audio):
        pass

    speech = SpeechQueue(Config(), RecTTS(), player=fake_play)
    speech.spoken = League({"pronunciations": {"Szabo": "Sah-bo"}}).spoken
    line = Line("pbp", "Nate Szabo to putt.")
    await speech.prepare(line)
    task = asyncio.create_task(speech.run())
    speech.say([line])
    while not speech.is_idle():
        await asyncio.sleep(0.01)
    task.cancel()
    assert heard == ["Nate Sah-bo to putt."] * 2 and line.text == "Nate Szabo to putt."


async def test_commentary_off_records_shots_without_calling_a_model_or_speaking(tmp_path):
    from commentator.store import Store

    db = str(tmp_path / "season.db")
    cfg = Config(log_dir=str(tmp_path))
    cfg.commentary.enabled = False
    cfg.tts.console_simulate_duration = False
    llm = FakeLLM(cfg.llm.live)
    spoken: list = []

    async def rec_play(audio):
        spoken.append(audio)

    speech = SpeechQueue(cfg, ConsoleTTS(), player=rec_play)
    said: list = []
    speech.say = lambda lines, **kw: said.extend(lines)  # nothing may even be queued
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=ReplaySource("data/sample_shots.jsonl", speed=1e6), live_llm=llm, segment_llm=llm,
                    speech=speech, rng=random.Random(0), store=Store(db))
    assert speech.muted
    await engine.run()
    assert llm.prompts == [] and said == [] and spoken == []
    import sqlite3

    con = sqlite3.connect(db)
    shots, lines = (con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("shots", "lines"))
    con.close()
    assert shots > 0 and lines == 0


def test_no_commentary_needs_no_api_keys(monkeypatch):
    from commentator.__main__ import _build_engine

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = Config()
    cfg.source.type = "replay"
    cfg.source.replay_file = "data/sample_shots.jsonl"
    cfg.llm.live.provider = "openai"
    cfg.tts.provider = "openai"
    cfg.league_file = "data/league.example.json"
    cfg.commentary.enabled = False
    engine = _build_engine(cfg)
    assert not engine.commentary_on and engine.speech.muted


def test_commentary_on_without_api_keys_records_and_warns_on_the_overlay(monkeypatch, tmp_path):
    from commentator.__main__ import _build_engine

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = Config(log_dir=str(tmp_path), db_path=str(tmp_path / "season.db"))
    cfg.league_file = "data/league.example.json"
    cfg.llm.live.provider = cfg.tts.provider = "openai"
    cfg.screen.ocr = cfg.screen.send_images = False
    cfg.commentary.enabled = True
    engine = _build_engine(cfg)
    assert cfg.overlay.enabled and not engine.commentary_on and engine.speech.muted
    assert "OPENAI_API_KEY" in engine.health.get("commentary.unavailable").message
    engine.set_commentary(True)   # the overlay's click can't put it on air
    assert not engine.commentary_on

    cfg.commentary.enabled = False   # off in config.yaml: no overlay, no warning
    engine = _build_engine(cfg)
    assert not cfg.overlay.enabled and engine.health.get("commentary.unavailable") is None


async def test_paid_and_commentary_only_screen_reads_follow_the_on_air_switch(tmp_path):
    cfg = Config(log_dir=str(tmp_path))
    cfg.commentary.enabled = False
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
                    live_llm=None, segment_llm=None, speech=None, screen=object())
    engine._putt_read_ok = True
    made = []
    engine._make_minimap = lambda: made.append(1) or "jev"
    assert engine.minimap is None and not engine.putt_reader
    engine.set_commentary(True)
    assert engine.minimap == "jev" and engine.putt_reader
    engine.set_commentary(False)
    assert not engine.putt_reader
    engine.set_commentary(True)
    assert made == [1]

    started = asyncio.Event()

    async def jev_read():
        started.set()
        await asyncio.sleep(10)

    task = asyncio.create_task(jev_read())
    engine._minimap_tasks.add(task)
    await started.wait()
    engine.set_commentary(False)   # off air stops a Jev read in flight; the setup carries on without it
    assert await engine._await_minimap(task, is_putt=False) is None and task.cancelled()


async def test_late_putt_result_is_recorded_and_a_conceded_tap_in_gets_its_own_row(tmp_path):
    e = _mini_engine(tmp_path)

    class G:
        outs = gim = 0
        shot = 4

        def hole_outs_of(self, idx):
            return self.outs

        def gimmies_of(self, idx):
            return self.gim

        def shot_number(self, idx):
            return self.shot

    e.gspro = g = G()

    def putt(n, yd):
        return e.store.record_shot(player="Paul", hole="Hole 3", shot=Shot(ball_speed=8, club="PT"),
                                   before=Hud(lie="green", shot_number=n), after=Hud(), tags=[],
                                   carry_game_yards=None, total_yards=None, offline_yards=None,
                                   to_pin_yards=yd, gimme_yards=1.3)

    long_putt = putt(4, 12.0)
    task = asyncio.create_task(e._late_result(long_putt, 0, 0, 0, 4, "[t]", True))
    await asyncio.sleep(0.1)
    g.shot = 5                                    # the next setup, long after the reaction window
    await asyncio.wait_for(task, 2)
    second = putt(5, 2.0)
    task = asyncio.create_task(e._late_result(second, 0, 0, 0, 5, "[t]", True))
    g.gim = 1                                     # left inside the gimme: conceded
    await asyncio.wait_for(task, 2)
    rows = e.store.db.execute("SELECT shot_number, is_putt, club, outcome, player, hole FROM shots ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(4, 1, "PT", "missed", "Paul", "Hole 3"), (5, 1, "PT", "conceded", "Paul", "Hole 3"),
                    (6, 1, None, "gimme", "Paul", "Hole 3")]
    assert e.store.putting_make_rate("Paul", 5.0)["attempts"] == 1   # the tap-in isn't an attempt
    assert e.store.three_putt_rate("Paul", 36.0)["three_putts"] == 1


async def test_a_full_shot_watch_records_only_a_conceded_tap_in(tmp_path):
    e = _mini_engine(tmp_path)

    class G:
        outs = gim = 0
        shot = 1

        def hole_outs_of(self, idx):
            return self.outs

        def gimmies_of(self, idx):
            return self.gim

        def shot_number(self, idx):
            return self.shot

    e.gspro = g = G()
    sid = e.store.record_shot(player="Paul", hole="Hole 16", shot=Shot(ball_speed=100, vla=20, club="9I"),
                              before=Hud(lie="tee", shot_number=1), after=Hud(), tags=[],
                              carry_game_yards=None, total_yards=None, offline_yards=None)
    g.shot = 2                                    # an ordinary shot: no row added
    await e._late_result(sid, 0, 0, 0, 1, "[t]", False, window=0.5)
    g.shot, g.gim = 1, 1                          # stiffed inside the gimme
    await e._late_result(sid, 0, 0, 0, 1, "[t]", False, window=0.5)
    rows = e.store.db.execute("SELECT shot_number, is_putt, outcome FROM shots ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(1, 0, None), (2, 1, "gimme")]


async def test_a_tee_shot_watch_ends_when_the_log_moves_to_the_new_hole(tmp_path):
    # At the tee the log can still hold the last hole (stroke 6 there); the new hole's count restarts
    # at 2, never above 6. The watch must end there, not claim the gimme the next stroke earns.
    e = _mini_engine(tmp_path)

    class G:
        outs = gim = 0
        shot = 6
        hole_by = {0: 14}

        def hole_outs_of(self, idx):
            return self.outs

        def gimmies_of(self, idx):
            return self.gim

        def shot_number(self, idx):
            return self.shot

    e.gspro = g = G()
    sid = e.store.record_shot(player="Josh", hole="Hole 16", shot=Shot(ball_speed=100, vla=20, club="9I"),
                              before=Hud(lie="tee", shot_number=1), after=Hud(), tags=[],
                              carry_game_yards=None, total_yards=None, offline_yards=None)
    task = asyncio.create_task(e._late_result(sid, 0, 0, 0, 6, "[t]", False, window=2, base_hole=14))
    await asyncio.sleep(0.6)
    g.hole_by, g.shot = {0: 15}, 2                # the log catches up: hole 16, the chip is up
    await asyncio.sleep(0.6)
    g.gim = 1                                     # the chip finishes inside the gimme
    await task
    rows = e.store.db.execute("SELECT shot_number, is_putt, outcome FROM shots ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(1, 0, None)]
    # Still on the old hole in the log with nothing new: a tee shot into the gimme is still caught.
    g.hole_by, g.shot, g.gim = {0: 14}, 6, 0
    task = asyncio.create_task(e._late_result(sid, 0, 0, 0, 6, "[t]", False, window=2, base_hole=14))
    await asyncio.sleep(0.6)
    g.gim = 1
    await task
    assert e.store.db.execute("SELECT COUNT(*) FROM shots WHERE outcome = 'gimme'").fetchone()[0] == 1


class _SetupLog:
    outs = gim = 0
    shot = 3

    def __init__(self):
        self.setups_by = {0: 5}
        self.hole_by = {0: 12}

    def hole_outs_of(self, idx):
        return self.outs

    def gimmies_of(self, idx):
        return self.gim

    def fired_since(self, idx, fire):
        return False

    def shot_number(self, idx):
        return self.shot


async def test_a_putts_score_line_before_its_gimmie_is_not_a_miss(tmp_path):
    # GSPro logs the putt's score line, then the setup and the gimmie; the follower can read them a poll
    # apart. The stroke count advancing alone must not settle the putt as missed.
    e = _mini_engine(tmp_path)
    e.gspro = g = _SetupLog()
    task = asyncio.create_task(e._wait_putt_result(0, 0, 0, 3, window=3, poll=0.05, base_setup=5))
    await asyncio.sleep(0.1)
    g.shot = 4                                    # the putt's score line
    await asyncio.sleep(0.5)
    assert not task.done()
    g.setups_by[0], g.gim = 6, 1                  # the setup and its gimmie
    assert await asyncio.wait_for(task, 2) == "conceded"
    # A real miss: the setup comes with no gimmie.
    g.gim, g.shot, g.setups_by[0] = 0, 4, 7
    assert await e._wait_putt_result(0, 0, 0, 3, window=3, poll=0.05, base_setup=6) == "missed"
    # No setup ever follows the advance: the advance still settles it, a moment later.
    assert await e._wait_putt_result(0, 0, 0, 3, window=3, poll=0.05, base_setup=7,
                                     no_setup_after=0.2) == "missed"


async def test_a_scramble_chip_that_was_not_picked_does_not_claim_its_players_putt_gimmie(tmp_path):
    # Dan, Kiawah 12: Derek's chip was picked, so GSPro set Dan's ball up no more; the chip's watch ran
    # on and claimed the gimme Dan's putt was given a minute later (two gimme rows for one hole).
    from commentator.sources.gspro_log import GsproState, parse_events
    e = _mini_engine(tmp_path)
    e.gspro = g = GsproState()

    def feed(text):
        for ev in parse_events(text):
            g.apply(ev)
    fire = "* ------- Shot Fired! ------- *\n"
    feed(fire + "ActivePlayer: 0  currentHole: 11  strokes: 1  Previous Score: 2\n" + fire)
    chip, base = g.fires, (g.hole_outs_of(1), g.gimmies_of(1), g.shot_number(1), dict(g.setups_by).get(1, 0))
    task = asyncio.create_task(e._wait_putt_result(1, *base[:3], window=5, poll=0.05, base_hole=11,
                                                   base_setup=base[3], fire=chip))
    feed("ActivePlayer: 1  currentHole: 11  strokes: 1  Previous Score: 2\n"
         "Selecting shot for player: 0\nData for selected player: X 503.6 Y 24.8 Z 471.8\n"
         "Logging tdist: 2.85 and ActiveGameGimmieDistance: 1.22\n"
         "1503 SelectShot Updating teammate score: player 1\n"
         + fire + "ActivePlayer: 0  currentHole: 11  strokes: 1  Previous Score: 3\n"
         + fire + "ActivePlayer: 1  currentHole: 11  strokes: 1  Previous Score: 3\n"
         "Selecting shot for player: 1\nData for selected player: X 504.3 Y 24.9 Z 474.7\n"
         "Logging tdist: 0.32 and ActiveGameGimmieDistance: 1.22\n"
         "Select Shot - active user ball is within Gimmie distance\n"
         "ActivePlayer: 1  currentHole: 11  strokes: 1  Previous Score: 4\n")
    assert g.gimmies_of(1) > base[1]
    assert await asyncio.wait_for(task, 2) == "missed"
    assert not g.fired_since(1, chip - 1)   # Derek's stroke: not Dan's to settle


async def test_a_chip_watch_ends_at_its_own_setup_not_the_next_putts_gimmie(tmp_path):
    # Dan, Cabot Cliffs 13: GSPro's score didn't move on the chip (it took a stroke back), so the
    # stroke count never advanced and the chip's watch ran on and claimed the next putt's gimmie.
    e = _mini_engine(tmp_path)
    e.gspro = g = _SetupLog()
    sid = e.store.record_shot(player="Dan", hole="Hole 13", shot=Shot(ball_speed=29, vla=20, club="LW"),
                              before=Hud(lie="fairway", shot_number=3), after=Hud(), tags=[],
                              carry_game_yards=None, total_yards=None, offline_yards=None)
    task = asyncio.create_task(e._late_result(sid, 0, 0, 0, 3, "[t]", False, window=3, base_setup=5))
    await asyncio.sleep(0.1)
    g.setups_by[0] = 6                            # set up for the putt, no gimmie: the chip is settled
    await asyncio.sleep(1.5)
    g.shot, g.setups_by[0], g.gim = 4, 7, 1       # the putt finishes inside the gimme
    await asyncio.wait_for(task, 3)
    assert e.store.db.execute("SELECT COUNT(*) FROM shots WHERE outcome = 'gimme'").fetchone()[0] == 0


def test_the_recorded_lie_is_where_gspro_says_the_shot_was_played_from(tmp_path):
    e = _mini_engine(tmp_path)
    e.gspro.logs_penalty_surface = True
    full, putt = Shot(ball_speed=90, vla=25, putter=False), Shot(ball_speed=8, putter=True)
    played = {"putting": False}
    # The first stroke is off the tee, whatever the HUD read.
    assert e._played_from(Hud(lie="fairway", shot_number=1), full, played, None) == "tee"
    # GSPro's penalty surface is the truth (a ball that landed on the green and rolled into the sand).
    assert e._played_from(Hud(lie="green", shot_number=3), full, {**played, "penalty": "sand"}, "green") == "sand"
    # No penalty surface logged: not rough or sand, whatever the landing material or the HUD said.
    assert e._played_from(Hud(lie="rough", shot_number=2), full, played, "rough") == "fairway"
    assert e._played_from(Hud(lie="rough", shot_number=2), full, played, "fringe") == "fringe"
    # A re-tee after a ball in the water (York 2): the HUD's Tee at the hole's full length stands.
    york2 = "Hole 2, par 4, 417 yards"
    assert e._played_from(Hud(lie="tee", shot_number=2, to_pin="416.4 yards"), full, played, "rough", york2) == "tee"
    assert e._played_from(Hud(lie="tee", shot_number=2, to_pin="180.0 yards"), full, played, "rough", york2) == "fairway"
    assert e._played_from(Hud(lie="tee", shot_number=2, to_pin="380.8 metres"), full, played, "rough",
                          "Hole 2, par 4, 381 metres") == "tee"
    assert e._played_from(Hud(lie="sand", shot_number=4), putt, {"putting": True}, None) == "green"
    # A ball that landed short and ran onto the green: the landing material isn't where it was played.
    assert e._played_from(Hud(lie="green", shot_number=3), putt, {"putting": True}, "fairway") == "green"
    assert e._played_from(Hud(lie="green", shot_number=3), full, played, "fairway") == "fairway"
    # The reverse: landed on the green and ran off (Dan, Bethpage 4: putted from 11.2 YDS, fairway).
    assert e._played_from(Hud(lie="fairway", shot_number=4), putt, {"putting": True}, "green") == "fairway"
    assert e._played_from(Hud(lie="fringe", shot_number=2), full, played, "green") == "fringe"
    # A GSPro that doesn't log penalty surfaces (or no log for the shot): the HUD read stands.
    assert e._played_from(Hud(lie="rough", shot_number=2), full, {}, "rough") == "rough"
    e.gspro.logs_penalty_surface = False
    assert e._played_from(Hud(lie="rough", shot_number=2), full, played, "fairway") == "rough"
    # GSPro's round file has the stroke's StartingSurface: it's the lie, over the HUD's.
    assert e._played_from(Hud(lie="rough", shot_number=2), full, played, "fairway", None, "sand") == "sand"
    assert e._played_from(Hud(lie="rough", shot_number=3), putt, {"putting": True}, "fairway", None,
                          "green") == "green"


def test_the_setup_lie_is_where_gspros_round_file_has_the_ball_at_rest(tmp_path):
    from commentator import round_file
    from commentator.round import Round
    from commentator.sources.gspro_files import RoundFileWatch
    e = _mini_engine(tmp_path)
    e.round = Round(league=e.league, gspro_players=["Dan"], course="Test Links", scheduled_format=None,
                    holes=18, start_hole=1, is_league=False)
    e.hole_number = 1
    # Dan's drive landed in the fairway and ran into the sand (the log's landing material says fairway).
    entries = [_round_entry(1, 150.0, surfaces=(18, 11))]
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)
    e._round_watch = w = RoundFileWatch(str(tmp_path))
    w.entries, w.written = entries, time.time()
    assert e._file_rest_lie("Dan", 2) == "sand"
    assert e._file_rest_lie("Dan", 3) is None                # no stroke 2 in the file yet
    assert e._file_rest_lie("Sue", 2) is None                # not hers
    e.hole_number = 2
    assert e._file_rest_lie("Dan", 2) is None                # another hole's ball
    e.hole_number = 1
    e.round.format = "scramble"
    assert e._file_rest_lie("Dan", 2) is None                # the team's picked ball, not his own
    e.round.format, e.round.no_scramble = None, True
    assert e._file_rest_lie("Dan", 2) is None                # a shamble's: his partner's drive, maybe
    e.round.no_scramble = False
    # A penalty on the drive GSPro left out (the booth counts it): GSPro's 3rd is from its 2nd's ending.
    entries = [*entries, _round_entry(2, 120.0, surfaces=(11, 1))]
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)
    w.entries = entries
    e.gspro._score_shift[(0, 0)] = [{"at": 1, "n": 1}]
    e.round.slot_names = ["Dan"]
    e.cfg.source.gspro_log_truth = True
    assert e._file_rest_lie("Dan", 3) == "rough"
    e.cfg.source.gspro_log_truth = False
    w.written = e._booth_wall0 - 1                           # an earlier session's file
    assert e._file_rest_lie("Dan", 2) is None


def test_each_setups_lie_source_is_counted_for_the_round(tmp_path, caplog):
    from commentator import round_file
    from commentator.round import Round
    from commentator.sources.gspro_files import RoundFileWatch
    e = _mini_engine(tmp_path)
    e.round = r = Round(league=e.league, gspro_players=["Dan"], course="Test Links", scheduled_format=None,
                        holes=18, start_hole=1, is_league=False)
    e.hole_number = 1
    entries = [_round_entry(1, 150.0, surfaces=(18, 11))]
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)
    e._round_watch = w = RoundFileWatch(str(tmp_path))
    w.entries, w.written = entries, time.time()
    assert e._file_rest_lie_why("Dan", 2) == ("sand", "")
    assert e._file_rest_lie_why("Dan", 3) == (None, "no previous stroke yet")
    for src in [("round file", ""), ("screen", "holed"), ("GSPro's log", "penalty"), None]:
        hud = Hud(player_text="Dan", shot_number=2, to_pin="150 yds")
        if src:
            hud._lie_source = src
        e._count_lie_source(hud)
    assert r.lie_sources == {"round file": 1, "screen (holed)": 1, "GSPro's log (penalty)": 1}
    with caplog.at_level(logging.INFO):
        e._log_lie_summary(r)
    assert "3 setup lies from: 1 round file, 1 screen (holed), 1 GSPro's log (penalty)" in caplog.text


def test_a_ball_gspros_round_file_left_on_the_cart_path_takes_the_setups_lie(tmp_path):
    # Free relief from the cart path: the setup's rough is where the ball is now, not the drive's ending.
    from commentator import round_file
    from commentator.round import Round
    from commentator.sources.gspro_files import RoundFileWatch
    e = _mini_engine(tmp_path)
    e.round = Round(league=e.league, gspro_players=["Dan"], course="Test Links", scheduled_format=None,
                    holes=18, start_hole=1, is_league=False)
    e.hole_number = 1
    entries = [_round_entry(1, 150.0, surfaces=(18, 4))]
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)
    e._round_watch = w = RoundFileWatch(str(tmp_path))
    w.entries, w.written = entries, time.time()
    assert e._file_rest_lie("Dan", 2) is None


def test_the_setup_lie_from_gspros_round_file_is_not_another_players_whose_name_fits(tmp_path):
    from commentator import round_file
    from commentator.round import Round
    from commentator.sources.gspro_files import RoundFileWatch
    e = _mini_engine(tmp_path)
    e.round = Round(league=e.league, gspro_players=["Kyle Martin", "Kyle"], course="Test Links",
                    scheduled_format=None, holes=18, start_hole=1, is_league=False)
    e.hole_number = 1
    entries = [_round_entry(1, 150.0, name="Kyle Martin", surfaces=(18, 11)),
               _round_entry(1, 140.0, name="Kyle", surfaces=(18, 1))]
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)
    e._round_watch = w = RoundFileWatch(str(tmp_path))
    w.entries, w.written = entries, time.time()
    assert e._file_rest_lie("Kyle Martin", 2) == "sand" and e._file_rest_lie("Kyle", 2) == "rough"
    # A name the file has that fits two of the round's players is neither's.
    e.round = Round(league=e.league, gspro_players=["Josh Merritt", "Josh Martin"], course="Test Links",
                    scheduled_format=None, holes=18, start_hole=1, is_league=False)
    entries = [_round_entry(1, 150.0, name="Josh M.", surfaces=(18, 11))]
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)
    w.entries = entries
    assert e._file_rest_lie("Josh Martin", 2) is None and e._file_rest_lie("Josh Merritt", 2) is None


def _log_round(e, fmt=None):
    from commentator.round import Round
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=fmt, holes=18, is_league=False)
    if fmt:
        r.format = fmt
    e.round = r
    return r


def _row(e, r, fire, n, lie, hole=11, seq=12):
    sid = e.store.record_shot(player="Paul", hole=f"Hole {seq}", shot=Shot(ball_speed=150, club="DR"),
                              before=Hud(lie=lie, shot_number=n), after=Hud(lie="fairway"), tags=[],
                              carry_game_yards=None, total_yards=None, offline_yards=None)
    rec = ShotRecord("Paul", Shot(ball_speed=150, club="DR"), f"Hole {seq}", Hud(lie="fairway"), [],
                     round_id=r.id, hole_seq=seq, par=4, lie_before=lie, shot_number=n)
    e.state.record_shot(rec)
    e._fire_rows[fire] = (sid, rec, 0, hole)
    return sid, rec


def test_a_re_tee_after_water_gspro_scored_no_penalty_for_is_counted_one_on(tmp_path):
    from commentator.sources.gspro_log import parse_events
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    g = e.gspro
    for ev in parse_events(" * ------- Shot Fired! ------- *\n"
                           "Water splash effect played at position: (1262.70, 41.96, 1345.45), impact speed 8.7\n"
                           "ActivePlayer: 0  currentHole: 11  strokes: 1  Previous Score: 0\n"):
        g.apply(ev)
    _, drive = _row(e, r, g.fires, 1, "tee", hole=10)   # at impact the log still had the hole before
    drive.to_pin_before = "416 yards"
    # A drop near the water, not the tee again: GSPro scores that one.
    drop = Hud(player_text="Paul", shot_number=2, to_pin="250 yards")
    e._add_rehit_penalty(drop, "Paul")
    assert g.penalties(0) == 0
    snap = e._impact_state()[0]   # struck before the setup's read added it
    hud = Hud(player_text="Paul", shot_number=2, to_pin="416 yards", lie="tee")
    e._add_rehit_penalty(hud, "Paul")
    e._count_added_penalty(hud, "Paul")
    assert (g.penalties(0), g.shot_number(0), hud.shot_number) == (1, 3, 3)
    e._snap_added_penalty(snap, Hud(player_text="Paul", shot_number=2), "Paul")
    assert (snap[4][(0, 11)], snap[6][0]) == (1, 3)
    snap = (*e._impact_state()[0][:8], 0)   # taken before it too
    snap[4].clear(), snap[6].update({0: 2})
    e._snap_added_penalty(snap, Hud(player_text="Paul"), "Paul")   # no number read at impact
    assert (snap[4][(0, 11)], snap[6][0]) == (1, 3)
    e._add_rehit_penalty(Hud(player_text="Paul", shot_number=2, to_pin="416 yards"), "Paul")   # read again
    e._count_added_penalty(hud, "Paul")
    assert (g.penalties(0), hud.shot_number) == (1, 3)
    # The impact read that missed the box takes GSPro's number from the (copied) setup read, counted once.
    before = Hud()
    e._fill_from_setup(before, replace(hud, lie="tee"))
    e._count_added_penalty(before, "Paul")
    assert before.shot_number == 3
    # The re-tee splashes too: GSPro's shot 3 is the booth's 5.
    for ev in parse_events(" * ------- Shot Fired! ------- *\n"
                           "Water splash effect played at position: (1262.70, 41.96, 1345.45), impact speed 8.7\n"
                           "ActivePlayer: 0  currentHole: 11  strokes: 1  Previous Score: 1\n"):
        g.apply(ev)
    _, again = _row(e, r, g.fires, 3, "tee")
    again.to_pin_before = "416 yards"
    hud = Hud(player_text="Paul", shot_number=3, to_pin="416 yards", lie="tee")
    e._add_rehit_penalty(hud, "Paul")
    e._count_added_penalty(hud, "Paul")
    assert (g.penalties(0), hud.shot_number) == (2, 5)


def test_a_putt_recorded_before_its_score_line_gets_its_start_once_the_line_arrives(tmp_path):
    from commentator.sources.gspro_log import LogEvent
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    g = e.gspro
    for ev in [LogEvent("shot_fired"), LogEvent("state", player=0, hole=11, score=1, strokes=1),
               LogEvent("position", pos=(2.0, 1.0, 295.0)), LogEvent("shot_fired")]:
        g.apply(ev)
    sid, _ = _row(e, r, g.fires, 2, "green")   # the putt, recorded while the ball still rolls
    e._starts_due.add(g.fires)
    e._apply_log_corrections()
    assert e.store.db.execute("SELECT start_x FROM shots WHERE id = ?", (sid,)).fetchone()[0] is None
    g.apply(LogEvent("state", player=0, hole=11, score=2, strokes=1))
    e._apply_log_corrections()
    assert tuple(e.store.db.execute("SELECT start_x, start_y, start_z FROM shots WHERE id = ?", (sid,)).fetchone()) \
        == (2.0, 1.0, 295.0)
    assert not e._starts_due


def test_where_a_recorded_shot_went_into_a_penalty_area_is_stored_once_logged(tmp_path):
    from commentator.sources.gspro_log import LogEvent, parse_events
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    g = e.gspro
    g.apply(LogEvent("shot_fired"))
    sid, _ = _row(e, r, g.fires, 1, "tee")
    for ev in parse_events("Haz entry Point (0.0, 0.0, 0.0), Haz ball pos (5.0, 1.0, 152.0), 0\n"
                           "Haz entry Point (4.0, 1.0, 150.0), Haz ball pos (5.0, 1.0, 152.0), 0\n"
                           "Haz entry Point (4.5, 1.0, 151.0), Haz ball pos (3.0, 9.0, 140.0), 0\n"):
        g.apply(ev)
    e._apply_log_corrections()
    assert tuple(e.store.db.execute("SELECT hazard_x, hazard_y, hazard_z FROM shots WHERE id = ?", (sid,)).fetchone()) \
        == (4.0, 1.0, 150.0)


def test_a_mulligan_is_flagged_and_its_re_hit_takes_its_place(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    sid1, rec1 = _row(e, r, 7, 1, "tee")
    sid2, rec2 = _row(e, r, 8, 2, "fairway")   # the re-hit, numbered before GSPro took the first back
    e.gspro.mulligan_fires[7] = "repeat"
    e._apply_log_corrections()
    assert rec1.mulligan and not rec2.mulligan and (rec2.shot_number, rec2.lie_before) == (1, "tee")
    rows = e.store.db.execute("SELECT id, shot_number, lie_before, mulligan FROM shots ORDER BY id").fetchall()
    assert [tuple(x) for x in rows] == [(sid1, 1, "tee", 1), (sid2, 1, "tee", 0)]
    assert e.store.fairways_hit("Paul")["tries"] == 1


def test_a_tee_shots_re_hit_takes_its_place_though_the_hole_read_at_impact_was_the_last_ones(tmp_path):
    # A drive out of bounds, taken back on the next hole's tee: at both impacts GSPro still had the last
    # hole (it moves on at the hole's first score line), and only the re-hit's read caught up. Its log
    # says both were on the new hole.
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    sid1, rec1 = _row(e, r, 7, 1, "tee", hole=0)
    sid2, rec2 = _row(e, r, 8, None, "fairway", hole=1)
    e.gspro._fire_info.update({7: {"player": 0, "hole": 1}, 8: {"player": 0, "hole": 1}})
    e.gspro.mulligan_fires[7] = "repeat"
    e._apply_log_corrections()
    assert rec1.mulligan and (rec2.shot_number, rec2.lie_before) == (1, "tee")
    assert tuple(e.store.db.execute("SELECT shot_number, lie_before FROM shots WHERE id = ?", (sid2,)).fetchone()) \
        == (1, "tee")


def test_a_repeated_score_in_a_scramble_is_a_mulligan(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e, "scramble")
    _, rec1 = _row(e, r, 7, 1, "tee")
    _, rec2 = _row(e, r, 8, 2, "fairway")
    e.gspro.mulligan_fires[7] = "repeat"
    e._apply_log_corrections()
    assert rec1.mulligan and (rec2.shot_number, rec2.lie_before) == (1, "tee")


def test_a_re_hit_starts_where_the_stroke_it_replaced_did(tmp_path):
    # Bethpage 7 (scramble): GSPro's log put Derek's re-hit where his taken-back ball had stopped.
    e = _mini_engine(tmp_path)
    r = _log_round(e, "scramble")
    sid1, _ = _row(e, r, 7, 2, "rough")
    sid2, _ = _row(e, r, 8, 2, "rough")
    sid3, _ = _row(e, r, 9, 3, "deep rough")
    db = e.store.db
    for sid, x, to_pin in ((sid1, 10.0, 262.1), (sid2, 80.0, 262.1), (sid3, 80.0, 106.3)):
        db.execute("UPDATE shots SET start_x = ?, start_y = 1, start_z = 5, to_pin_yards = ? WHERE id = ?", (x, to_pin, sid))
    e.gspro.mulligan_fires[7] = "repeat"
    e._apply_log_corrections()
    assert db.execute("SELECT start_x FROM shots WHERE id = ?", (sid2,)).fetchone()[0] == 10.0
    # A re-hit set up from elsewhere (a new pick moved the ball) keeps its own spot.
    e.store.set_shot_start(sid3, 3, "deep rough", replaced=sid2)
    assert db.execute("SELECT start_x FROM shots WHERE id = ?", (sid3,)).fetchone()[0] == 80.0


def test_a_repeated_score_in_alternate_shot_flags_nothing(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e, "alternate")
    _, rec1 = _row(e, r, 7, 1, "tee")
    e.gspro.mulligan_fires[7] = "repeat"
    e._apply_log_corrections()
    assert not rec1.mulligan
    e.gspro.mulligan_fires[7] = "undo"      # an explicit take-back counts in any format, but only once
    e._apply_log_corrections()
    assert not rec1.mulligan
    # One the team colours left alone beside a pair plays their own ball: a repeat is their mulligan.
    r.colour_teams = [["Alex", "Blake"], ["Paul"]]
    _, rec2 = _row(e, r, 9, 1, "tee")
    e.gspro.mulligan_fires[9] = "repeat"
    e._apply_log_corrections()
    assert rec2.mulligan


def test_a_pick_up_reaches_the_round(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    _row(e, r, 7, 4, "rough", hole=10, seq=11)
    e.gspro.pickups.append((0, 10))
    e._apply_log_corrections()
    assert r.picked_up == {("Paul", 11)}
    side = r.sides[0]
    assert "picked up" in e._score_fact(side, 8, 4, picked=True)

    # Conceded on the tee: no stroke on the hole for the mark, so the log's slot names who, even with a
    # shot on that hole from an earlier play of it.
    e.cfg.source.gspro_log_truth, r.start_hole_assumed = True, False
    _row(e, r, 9, 1, "tee", hole=14, seq=15)
    e.gspro.tee_concedes |= {(0, 14), (0, 3)}
    e._sync_log_scores(r)
    assert r.picked_up == {("Paul", 11), ("Paul", 15), ("Paul", 4)}
    # Replayed: taken back, under the name they were renamed to since. A row-backed pick-up stays.
    r.rename_player("Paul", "Pauline")
    r.card_scores["Pauline"] = {15: 8}   # (the card read the concede before the log posted it)
    e.gspro.tee_concedes.discard((0, 14))
    e._sync_log_scores(r)
    assert r.picked_up == {("Pauline", 11), ("Pauline", 4)} and r.score_of("Pauline", 15) is None
    # Their slot's earlier holes were someone else's (they took it over on hole 5): not theirs.
    r.slot_since["Pauline"] = 5
    e.gspro.tee_concedes.add((0, 1))
    e._sync_log_scores(r)
    assert ("Pauline", 2) not in r.picked_up and ("Pauline", 4) in r.picked_up   # (held before hole 5)
    # Out of a slot with nothing to say why (a guessed one lost): no longer theirs.
    e.cfg.source.gspro_log_truth = False
    e._sync_log_scores(r)
    assert ("Pauline", 4) not in r.picked_up
    # After End Round, a round with more players than its known names isn't put on the only one.
    e.cfg.source.gspro_log_truth = True
    r2 = _log_round(e)
    r2.start_hole_assumed = False
    e.gspro.tee_concedes, e.gspro.primed_seen = {(0, 2)}, {0, 1}   # (slot 1 seen before the booth started)
    e.gspro.hole_scores[(0, 2)] = 8
    e._sync_log_scores(r2)
    assert not r2.picked_up and r2.score_of("Paul", 3) is None   # nor slot 0's score
    e.gspro.hole_scores.clear()
    e.gspro.end_round()
    e._sync_log_scores(r2)
    assert not r2.picked_up
    e.gspro.players_seen.add(0)   # (the next course's first shot, before the booth ends this round)
    e._sync_log_scores(r2)
    assert not r2.picked_up
    # Given while one player was seen, then a second shows up: kept, until the hole is replayed.
    e.gspro = type(e.gspro)()
    e.gspro.tee_concedes, e.gspro.players_seen = {(0, 2)}, {0}
    e._sync_log_scores(r2)
    assert r2.picked_up == {("Paul", 3)}
    e.gspro.hole_scores[(0, 2)] = 8
    e._sync_log_scores(r2)
    r2.card_scores["Paul"] = {3: 8}   # (the card read it too)
    e.gspro.players_seen.add(1)
    e._sync_log_scores(r2)
    assert r2.picked_up == {("Paul", 3)}
    e.gspro.tee_concedes.clear()
    e.gspro.hole_scores.clear()
    e._sync_log_scores(r2)
    assert not r2.picked_up and r2.score_of("Paul", 3) is None   # nor its capped score
    # A solo round's, once ended, stays though the next round has two players by the time it's synced.
    e.gspro = type(e.gspro)()
    e.gspro.tee_concedes, e.gspro.players_seen = {(0, 2)}, {0}
    e._sync_log_scores(r2)
    e.gspro.hole_scores[(0, 2)] = 8
    e.gspro.end_round()
    e.gspro.players_seen |= {0, 1}
    e._sync_log_scores(r2)
    assert r2.picked_up == {("Paul", 3)} and r2.score_of("Paul", 3) == 8

def test_a_round_quit_early_keeps_its_start_hole_once_the_next_has_begun(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    e.cfg.source.gspro_log_truth, r.start_hole_assumed, r.start_hole = True, False, 10
    e.gspro.tee_concedes, e.gspro.players_seen = {(0, 11)}, {0}
    e.gspro.first_hole = 9
    e.gspro.end_round()
    e.gspro.first_hole = 0   # the next round's first score line, on hole 1
    e._check_log_round()
    assert r.start_hole == 10 and r.picked_up == {("Paul", 3)}
    e._check_log_round()   # polled again while the end waits on a shot in flight
    assert r.start_hole == 10


def test_a_tee_concede_given_with_end_round_counts_for_a_player_the_file_placed(tmp_path):
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul", "Mike"], course="X", scheduled_format=None, holes=18,
              is_league=False)
    e.round = r
    e.cfg.source.gspro_log_truth, r.start_hole_assumed = True, False
    r.slot_names, r.slot_guess, r.file_slots = ["Paul", "Mike"], True, {"Paul": 0}
    e.gspro.tee_concedes, e.gspro.players_seen = {(0, 2)}, {0, 1}
    e.gspro.hole_scores[(0, 2)] = 8
    e.gspro.end_round()   # (in the same poll: the booth never saw the concede live)
    e._sync_log_scores(r)
    assert ("Paul", 3) in r.picked_up and r.score_of("Paul", 3) == 8
    # Re-synced while the round closes (a late slot correction), after the end was acted on: still the
    # ended round's.
    e._check_log_round()
    e._sync_log_scores(r)
    assert ("Paul", 3) in r.picked_up and r.score_of("Paul", 3) == 8
    # The next course shows only slot 0: slot 1 (of the ended round's three) isn't Mike's by elimination.
    e.gspro.hole_scores[(1, 2)], e.gspro.last_hole_scores[(1, 2)] = 5, 8
    e.gspro.last_players_seen, e.gspro.players_seen, e.gspro.mode = {0, 1, 2}, {0}, "course"
    e._sync_log_scores(r)
    assert r.score_of("Mike", 3) is None
    # The file then puts Mike in that slot: his, and no longer Paul's too (his own card read stands).
    r.card_scores["Paul"] = {3: 5}
    r.slot_names, r.file_slots = ["Mike", "Paul"], {"Mike": 0, "Paul": 1}
    e.gspro.last_hole_scores.pop((1, 2))   # (slot 1 hasn't finished it)
    e._sync_log_scores(r)
    assert ("Mike", 3) in r.picked_up and ("Paul", 3) not in r.picked_up
    assert r.score_of("Mike", 3) == 8 and r.score_of("Paul", 3) == 5
    # Mike's slot then lost too (its log scores dropped with it) and the hole replayed: the card's copy goes.
    r.card_scores["Mike"] = {3: 8}
    r.file_slots = {}
    e.gspro.last_tee_concedes.discard((0, 2))
    e._sync_log_scores(r)
    assert ("Mike", 3) not in r.picked_up and r.score_of("Mike", 3) is None
    # Placed by elimination against the ended round's players: Paul's file slot leaves Mike slot 1.
    e.gspro.last_tee_concedes.add((1, 4))
    r.slot_names, r.file_slots, e.gspro.last_players_seen = ["Paul", "Mike"], {"Paul": 0}, {0, 1}
    e._sync_log_scores(r)
    assert ("Mike", 5) in r.picked_up


def test_a_replayed_tee_concede_from_a_slot_held_before_is_reopened(tmp_path):
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul", "Mike"], course="X", scheduled_format=None, holes=18,
              is_league=False)
    e.round = r
    e.cfg.source.gspro_log_truth, r.start_hole_assumed = True, False
    r.slot_names = ["Paul", "Mike"]
    e.gspro.tee_concedes, e.gspro.players_seen = {(1, 2)}, {0, 1}
    e.gspro.hole_scores[(1, 2)] = 8
    e._sync_log_scores(r)
    assert ("Mike", 3) in r.picked_up and r.score_of("Mike", 3) == 8
    # Paul left after hole 4: Mike moved up to slot 0 from hole 5, keeping his slot-1 holes.
    r.slot_names, r.slot_since["Mike"], r.left["Paul"] = ["Mike"], 5, 4
    e.gspro.hole_scores = {(0, 4): 4}
    e._sync_log_scores(r)
    assert ("Mike", 3) in r.picked_up and r.score_of("Mike", 3) == 8
    e.gspro.tee_concedes.clear()   # the hole replayed
    e._sync_log_scores(r)
    assert ("Mike", 3) not in r.picked_up and r.score_of("Mike", 3) is None


def test_the_next_shot_corrects_where_the_last_one_finished(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    sid, rec = _row(e, r, 7, 1, "tee", hole=13, seq=14)
    e._last_row[0] = (sid, rec, 13, 0, 0)
    snap = ({0: 5.0}, {0: 13}, {}, {}, {}, 13, {0: 2})
    e._correct_last_finish(0, snap, "green")      # a tee shot onto the green the HUD read as fairway
    assert rec.hud.lie == "green"
    assert e.store.db.execute("SELECT lie_after FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "green"
    e._correct_last_finish(0, ({}, {0: 13}, {}, {}, {(0, 13): 1}, 13, {}), "rough")   # after a drop: no
    assert rec.hud.lie == "green"


def test_a_tee_shot_is_corrected_though_the_log_still_named_the_last_hole(tmp_path):
    # GSPro's log moves to a new hole only once its tee shot is logged, so the tee shot's snapshot
    # names the hole before (12) and the second shot's names this one (13).
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    sid, rec = _row(e, r, 7, 1, "tee", hole=13, seq=14)
    rec.hud = Hud(lie=None)                     # the screen never saw it come to rest
    e._last_row[0] = (sid, rec, 12, 0, 0)
    snap = ({0: 94.0}, {0: 13}, {}, {}, {}, 13, {0: 2})
    e._correct_last_finish(0, snap, "rough", "Hole 14", 3)             # stroke 3: a penalty came between
    assert rec.hud.lie is None
    e._correct_last_finish(0, snap, "fairway", "Hole 14", 2, "scramble")   # maybe a partner's ball
    assert rec.hud.lie is None
    picked_mate = (*snap, {0: 1})                # GSPro dropped this player's ball for a partner's
    e._correct_last_finish(0, picked_mate, "fairway", "Hole 14", 2, "scramble")
    assert rec.hud.lie is None
    e._correct_last_finish(0, (*snap, {0: 0}), "deep rough", "Hole 14", 2, "scramble")   # their own was picked
    assert rec.hud.lie == "deep rough"
    e._correct_last_finish(0, snap, "fairway", "Hole 14", 2)
    assert rec.hud.lie == "fairway"
    assert e.store.db.execute("SELECT lie_after FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "fairway"


def test_a_full_shot_inside_the_gimme_finished_on_the_green(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    sid, rec = _row(e, r, 7, 2, "fairway")
    e._record_result(sid, "conceded", "[t]", putt=False, rec=rec)
    assert rec.hud.lie == "green"
    rows = e.store.db.execute("SELECT is_putt, outcome, lie_after FROM shots ORDER BY id").fetchall()
    assert [tuple(x) for x in rows] == [(0, None, "green"), (1, "gimme", None)]
    sid2, _ = _row(e, r, 8, 2, "fairway", hole=12, seq=13)
    e._record_result(sid2, "holed", "[t]", putt=False)
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid2,)).fetchone()[0] == "holed"


def test_a_setup_replaying_the_last_swing_is_called_a_mulligan(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    r.seq = 12
    e.state.record_shot(ShotRecord("Paul", Shot(ball_speed=120, club="3H"), "Hole 12",
                                   Hud(lie="deep rough", to_pin="191.4 yards"), [], round_id=r.id, hole_seq=12,
                                   par=3, lie_before="tee", shot_number=1))
    nxt = Hud(shot_number=2, to_pin="69.2 yards")
    assert e._mulligan_facts("Paul", nxt) == [] and not getattr(nxt, "_mulligan", False)   # just the next shot
    # Just after a scramble pick the HUD still shows the tee's stroke and distance, but the lie is the
    # picked ball's: not a replay.
    stale = Hud(shot_number=1, to_pin="191.0 yards", lie="fairway")
    assert e._mulligan_facts("Paul", stale) == [] and not getattr(stale, "_mulligan", False)
    again = Hud(shot_number=1, to_pin="191.0 yards", lie="tee")
    facts = e._mulligan_facts("Paul", again)
    assert len(facts) == 1 and "mulligan" in facts[0] and "3-hybrid that finished in the deep rough" in facts[0]
    assert again._mulligan
    assert e._mulligan_facts("Paul", Hud(shot_number=1, to_pin="191.0 yards")) == []   # announced once


def test_a_taken_back_putt_that_barely_moved_is_called_a_misread(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    r.seq = 12

    def putt(speed):
        e.state.record_shot(ShotRecord("Paul", Shot(ball_speed=speed, club="PT"), "Hole 12",
                                       Hud(lie="green", to_pin="15 feet 1 inches"), [], round_id=r.id, hole_seq=12,
                                       par=4, lie_before="green", shot_number=3, to_pin_before="16 feet 0 inches"))
    putt(1.4)   # the launch monitor read Dan setting the ball down: 16 ft putt, went under a foot
    facts = e._mulligan_facts("Paul", Hud(shot_number=3, to_pin="16 feet 0 inches", lie="green"))
    assert len(facts) == 1 and "misread" in facts[0] and "not a mulligan on a bad putt" in facts[0]
    putt(5.0)   # a real (short) putt taken back is still a mulligan
    facts = e._mulligan_facts("Paul", Hud(shot_number=3, to_pin="16 feet 0 inches", lie="green"))
    assert len(facts) == 1 and "misread" not in facts[0] and "mulligan" in facts[0]


def test_a_misread_putt_seen_only_in_the_log_is_called_a_misread(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    _, rec1 = _row(e, r, 7, 3, "green")
    rec1.shot.ball_speed = 1.2
    _, rec2 = _row(e, r, 8, 3, "green")
    e.gspro.mulligan_fires[7] = "repeat"
    e._apply_log_corrections()
    facts = e._replay_facts("Paul", rec2)
    assert len(facts) == 1 and "misread" in facts[0]


def test_best_ball_is_one_ball_each_so_a_repeated_score_is_a_mulligan(tmp_path):
    # Riviera, best ball: Leo replayed his 40-yard pitch on 18 twice; GSPro only repeated the score line.
    e = _mini_engine(tmp_path)
    r = _log_round(e, "best_ball")
    _, rec1 = _row(e, r, 7, 3, "rough")
    _row(e, r, 8, 4, "rough")
    e.gspro.mulligan_fires[7] = "repeat"
    e._apply_log_corrections()
    assert rec1.mulligan


async def test_going_off_air_cuts_speech_and_model_calls_but_back_on_resumes(tmp_path):
    from commentator.speech import SpeechQueue
    from commentator.tts.console_tts import ConsoleTTS

    cfg = Config(log_dir=str(tmp_path))
    speech = SpeechQueue(cfg, ConsoleTTS())
    e = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
               live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=speech, screen=None)
    assert e.commentary_on and not speech.muted
    e.set_commentary(False)
    assert not e.commentary_on and speech.muted
    assert await e._complete("x", e.live_llm, "hi", []) == "{}"     # no model call off air
    e.set_commentary(True)
    assert e.commentary_on and not speech.muted
    await asyncio.sleep(0)


def test_overlay_pulse_cycles():
    from commentator.overlay import PULSE_SECONDS, pulse

    assert pulse(0.0) == 0.0 and abs(pulse(PULSE_SECONDS / 2) - 1.0) < 1e-9


def test_gspro_log_truth_and_ocr_default_on_but_never_for_replays(tmp_path):
    from commentator.sources.replay import ReplaySource

    cfg = Config(log_dir=str(tmp_path))
    assert cfg.source.gspro_log_truth and cfg.screen.ocr
    league = League.load("data/league.example.json")
    live = Engine(cfg=cfg, league=league, source=None, live_llm=FakeLLM(cfg.llm.live), segment_llm=None,
                  speech=None, screen=None)
    rcfg = Config(log_dir=str(tmp_path))
    rcfg.source.type = "replay"
    replay = Engine(cfg=rcfg, league=league, source=ReplaySource("data/sample_shots.jsonl"),
                    live_llm=FakeLLM(rcfg.llm.live), segment_llm=None, speech=None, screen=None)
    assert live._log_truth and live._log_rounds
    assert not replay._log_truth and not replay._log_rounds


def test_overlay_badge_follows_the_hud_on_any_screen_shape():
    from commentator.config import OverlayConfig
    from commentator.overlay import badge_geometry

    cfg = OverlayConfig()
    # The sim PC (16:10, 150% scaling, DPI-aware): unchanged from the hand-placed spot.
    assert badge_geometry(cfg, 3450, 2160) == (2053, 17, 289, 78)
    # 16:9 at any resolution: same fraction of the width, same size relative to the width.
    for w, h in ((1920, 1080), (3840, 2160)):
        x, y, bw, bh = badge_geometry(cfg, w, h)
        assert x == round(0.595 * w) and abs(bh / w - 78 / 3450) < 0.002 and abs(y / w - 17 / 3450) < 0.001
    assert badge_geometry(OverlayConfig(scale=2.0), 3450, 2160)[3] == 155


def test_a_replay_seen_only_in_the_log_is_called_a_mulligan_once(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    _, rec1 = _row(e, r, 7, 3, "fairway")
    _, rec2 = _row(e, r, 8, 3, "fairway")     # the HUD came back unchanged, so no setup was seen
    assert e._replay_facts("Paul", rec2) == []
    e.gspro.mulligan_fires[7] = "repeat"
    e._apply_log_corrections()
    facts = e._replay_facts("Paul", rec2)
    assert len(facts) == 1 and "mulligan" in facts[0] and "driver" in facts[0]
    assert e._replay_facts("Paul", rec2) == []   # announced once


def test_the_mulligan_setup_compares_where_the_swing_was_played_from(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    r.seq = 12
    e.state.record_shot(ShotRecord("Paul", Shot(ball_speed=30, club="LW"), "Hole 12",
                                   Hud(lie="sand", to_pin="11.5 yards"), [], round_id=r.id, hole_seq=12,
                                   par=5, lie_before="sand", shot_number=3, to_pin_before="15.4 yards"))
    assert e._mulligan_facts("Paul", Hud(shot_number=3, to_pin="15.4 yards"))


def test_a_scramble_pick_showing_the_last_hitters_box_again_is_not_a_mulligan(tmp_path):
    # Bethpage, 11-07: after Kyle, the team's second hitter, teed off, GSPro showed his box at the tee
    # again while the team picked a ball, and the booth announced "Kyle gets a mulligan" four times.
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Pat", "Sam"])
    r.play_scramble([["Pat", "Sam"]])
    e.round, r.seq = r, 5

    def tee(who):
        e.state.record_shot(ShotRecord(who, Shot(ball_speed=150, club="DR"), "Hole 5", Hud(lie="fairway"), [],
                                       round_id=r.id, hole_seq=5, par=4, lie_before="tee", shot_number=1,
                                       to_pin_before="405.1 yards"))
    tee("Pat")
    again = Hud(shot_number=1, to_pin="405.1 yards", lie="tee")
    assert e._mulligan_facts("Pat", again)                                 # Sam hasn't hit: a replay
    tee("Sam")
    assert e._mulligan_facts("Sam", Hud(shot_number=1, to_pin="405.1 yards", lie="tee")) == []   # the pick


def test_a_shared_balls_shot_finishes_where_the_teams_next_stroke_starts(tmp_path):
    # Bethpage, 11-07: none of the scramble's 18 tee shots got a finish (GSPro logs no position at a
    # tee), so Kyle's tee shot on the closest-to-the-pin hole, 24 yards away, had no distance.
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Pat", "Sam"])
    r.play_scramble([["Pat", "Sam"]])
    e.round = r

    def stroke(who, n, pin, picked=None, putt=False, seq=3):
        sid = e.store.record_shot(player=who, hole=f"Hole {seq}", shot=Shot(club="PT" if putt else "8I"),
                                  before=Hud(lie="green" if putt else "tee", shot_number=n), after=Hud(),
                                  tags=[], carry_game_yards=None, total_yards=None, offline_yards=None,
                                  fmt="scramble")
        rec = ShotRecord(who, Shot(club="PT" if putt else "8I"), f"Hole {seq}", Hud(), [], round_id=r.id,
                         hole_seq=seq, shot_number=n, to_pin_before=pin, shot_id=sid, picked=picked)
        e.state.record_shot(rec)
        return sid

    def finish(sid):
        return e.store.db.execute("SELECT finish_yards FROM shots WHERE id = ?", (sid,)).fetchone()[0]

    kyle, mike = stroke("Pat", 1, "160 yards", picked=True), stroke("Sam", 1, "160 yards", picked=False)
    e._team_finishes(r)
    assert finish(kyle) is None                             # the team hasn't played on yet
    stroke("Sam", 2, "71 feet 11 inches", putt=True)
    e._team_finishes(r)
    assert finish(kyle) == pytest.approx(71.9 / 3, abs=0.05) and finish(mike) is None   # a lifted ball: unknown


def test_an_alternate_shot_finish_is_where_the_partner_played_from_not_the_holes_end(tmp_path):
    # Wentworth, 11-08: Derek's 7-iron to 23 ft was kept as 4 ft (the gimme radius), the hole's end
    # at his own next stroke on the next tee, so the highlight said he stuffed it.
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Pat", "Sam"])
    r.play_alternate([["Pat", "Sam"]])
    e.round = r

    def stroke(who, n, pin, putt=False):
        sid = e.store.record_shot(player=who, hole="Hole 3", shot=Shot(club="PT" if putt else "7I"),
                                  before=Hud(lie="green" if putt else "fairway", shot_number=n), after=Hud(),
                                  tags=[], carry_game_yards=None, total_yards=None, offline_yards=None,
                                  fmt="alternate")
        e.state.record_shot(ShotRecord(who, Shot(club="PT" if putt else "7I"), "Hole 3", Hud(), [],
                                       round_id=r.id, hole_seq=3, shot_number=n, to_pin_before=pin, shot_id=sid))
        return sid

    approach = stroke("Pat", 2, "166 yards")
    e.store.set_shot_result(approach, finish_yards=1.33)    # as the per-player chain left it
    stroke("Sam", 3, "23 feet 1 inches", putt=True)
    e._team_finishes(r)
    got = e.store.db.execute("SELECT finish_yards FROM shots WHERE id = ?", (approach,)).fetchone()[0]
    assert got == pytest.approx(23.1 / 3, abs=0.05)


def test_alternate_shot_takes_its_scores_from_gspros_log(tmp_path):
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    r = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format="alternate", holes=9,
              start_hole=1, is_league=False, slot_names=["Pat", "Sam"])
    r.format, r.teams = "alternate", {"Pat & Sam": ["Pat", "Sam"]}
    r.sides = r._build_sides()
    e.round = r
    e.gspro.first_hole, e.gspro.hole_scores = 0, {(1, 0): 5}   # the partner who holed out carries the score
    e._sync_log_scores(r)
    assert r.log_scores == {"Sam": {1: 5}} and r.card_score(r.sides[0], 1) == 5
    assert e._gspro_idx("Sam") is None   # its shots still aren't the log's per-player ones


def test_bunkers_become_a_theme_after_the_second(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    r.start_hole_assumed, r.start_hole = False, 1

    def sand(seq, mull=False):
        e.state.record_shot(ShotRecord("Paul", Shot(ball_speed=100, club="7I"), f"Hole {seq}", Hud(lie="sand"), [],
                                       round_id=r.id, hole_seq=seq, shot_number=2, mulligan=mull))
    sand(2)
    assert e._bunker_facts("Paul") == []
    sand(4, mull=True)                        # a taken-back swing doesn't count
    assert e._bunker_facts("Paul") == []
    sand(5)
    f = e._bunker_facts("Paul")
    assert len(f) == 1 and "bunker 2 times" in f[0] and "holes 2, 5" in f[0]
    sand(6)
    assert "recurring theme" in e._bunker_facts("Paul")[0]


def test_altitude_is_a_fact_only_at_a_high_course(tmp_path):
    e = _mini_engine(tmp_path)
    e.current_course = "Denver CC"
    assert e._altitude_facts() == []            # no bounce logged yet: unknown
    e.gspro.altitude_ft = 1200
    assert e._altitude_facts() == []            # below the threshold
    e.gspro.altitude_ft = 5280
    f = e._altitude_facts()
    assert len(f) == 1 and "5,280 feet" in f[0] and "%" not in f[0]
    e.cfg.commentary.course_altitude_ft["Denver CC"] = 0   # config's altitude beats the logged one
    assert e._altitude_facts() == []
    e.cfg.commentary.course_altitude_ft = {"Denver CC": 5280}
    r = _log_round(e)
    r.course = "Pebble Beach"                  # the round's course, not the screen's stale name
    e.gspro.altitude_ft = 0
    assert e._altitude_facts() == []


def test_putt_facts_leave_out_face_path_and_start_line():
    from commentator.facts import shot_facts
    f = " ".join(shot_facts(Shot(club="PT", ball_speed=6, hla=2.5)))
    assert "right" not in f and "don't comment on the putter face" in f


def test_grounding_reads_deep_rough_as_rough_and_news_may_mention_scenery():
    from commentator.grounding import check_line

    deep = "Player: Tony\nClub: driver. Carry: 240 yards.\nThe ball is now in the deep rough."
    assert check_line("Tony's in the rough off the tee.", deep, "").ok
    assert not check_line("Tony finds the fairway.", deep, "").ok
    # A news aside talks about the wider golf world: its own water and trees aren't guesses about this hole.
    news = "News: a pro found the water three times on the 17th at Sawgrass."
    assert check_line("Three balls in the water on seventeen, Duke.", news, "", mode="news").ok


def test_hole_watch_needs_a_banner_to_hold_before_it_changes_hole():
    from commentator.engine import HoleWatch

    h = HoleWatch()
    assert h.changed("par 4 340 yards")                 # the first sighting counts at once
    assert not h.changed("par 4 340 yards")
    assert not h.changed("par 3 158 yards")             # one poll isn't enough
    assert not h.changed("par 3 158 yards", busy=True)  # nor while a shot is still being called
    assert h.changed("par 3 158 yards")
    # "158" read as "58" while the camera follows the ball: a lost digit needs to hold far longer.
    assert not any(h.changed("par 3 58 yards") for _ in range(5))
    assert not h.changed("par 3 158 yards")
    assert not h.changed(None)


def test_hole_change_is_checked_against_the_course_card(tmp_path):
    from commentator.course_card import CourseCard
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Josh"], course="Cabot Cliffs", scheduled_format=None,
              holes=9, start_hole=10, is_league=False)
    r.course_card = CourseCard(name="Cabot Cliffs", index={},
                               par={10: 5, 11: 4, 12: 3, 13: 4, 14: 3, 15: 5, 16: 3, 17: 4, 18: 5})
    e.round, e.hole_number = r, 14
    # Mid-hole-14 the banner misread "par 3, 58 yards": hole 15 is a par 5, so not a new hole.
    assert e._hole_on_card(Hud(par=3, hole_length="58 yards")) == 0
    assert e._hole_on_card(Hud(par=5, hole_length="526 yards")) == 15
    # A skipped hole the banner's number names, if its par agrees.
    assert e._hole_on_card(Hud(par=3, hole_length="122 yards", hole_number=16)) == 16
    assert e._hole_on_card(Hud(par=3, hole_length="122 yards", hole_number=12)) == 0
    e.hole_number = 18
    assert e._hole_on_card(Hud(par=4, hole_length="400 yards")) is None   # past the card
    e.round.course_card = None
    e.hole_number = 14
    assert e._hole_on_card(Hud(par=3, hole_length="58 yards")) is None


async def test_the_hud_watch_reads_nothing_while_gspros_window_isnt_up(tmp_path):
    from commentator.models import HoleChangeEvent
    e = _mini_engine(tmp_path)
    e.cfg.screen.hud_poll_seconds = 0

    class Screen:
        gone, looks, reads, blind = True, 0, 0, 0
        last_read_seconds = last_capture_seconds = 0.0

        def gspro_gone(self):
            self.looks += 1
            if self.looks > 20:
                self.gone = False   # GSPro's window comes up
            return self.gone

        async def read_hud_async(self, parts):
            self.blind += self.gone   # (an assert here would only be logged by the watch)
            self.reads += 1
            return Hud(par=4, hole_length="340 yards", hole_number=1)

    e.screen = Screen()
    task = asyncio.create_task(e._watch_hud())
    events = []
    for _ in range(500):
        while not e._events.empty():
            events.append(e._events.get_nowait())
        if any(isinstance(x, HoleChangeEvent) for x in events):
            break
        await asyncio.sleep(0.01)
    task.cancel()
    assert e.screen.blind == 0 and e.screen.looks > 20 and e.screen.reads >= 1   # read again once it's back
    assert [x.current for x in events if isinstance(x, HoleChangeEvent)] == ["Hole 1, par 4, 340 yards"]


async def test_a_banner_that_flips_back_with_no_shot_undoes_the_hole_change(tmp_path):
    from commentator.models import HoleChangeEvent
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    e.cfg.screen.hud_poll_seconds = 0
    e.round = Round(league=e.league, gspro_players=["Dan"], course="Test Links", scheduled_format=None,
                    holes=18, start_hole=1, is_league=False)   # mid-round: an unread number counts on
    banners = [(4, "340 yards", 13)] * 3 + [(4, "40 yards", None)] * 10 + [(4, "340 yards", 13)] * 3

    class Screen:
        i = 0
        last_read_seconds = last_capture_seconds = 0.0

        async def read_hud_async(self, parts):
            par, length, number = banners[min(self.i, len(banners) - 1)]
            self.i += 1
            return Hud(par=par, hole_length=length, hole_number=number)

    e.screen = Screen()
    task = asyncio.create_task(e._watch_hud())
    events = []
    for _ in range(500):
        while not e._events.empty():
            events.append(e._events.get_nowait())
        if any(getattr(x, "correction", None) for x in events) or e.screen.i > len(banners) + 50:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    changes = [(x.current, x.correction) for x in events if isinstance(x, HoleChangeEvent)]
    assert changes == [("Hole 13, par 4, 340 yards", None), ("Hole 14, par 4, 40 yards", None),
                       ("Hole 13, par 4, 340 yards", "revert")]
    assert e.hole_number == 13


async def test_the_banner_of_a_hole_gspros_round_file_already_moved_to_isnt_the_next_one(tmp_path):
    from commentator.models import HoleChangeEvent
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    e.cfg.screen.hud_poll_seconds = 0
    e.round = Round(league=e.league, gspro_players=["Dan"], course="Test Links", scheduled_format=None,
                    holes=18, start_hole=1, is_league=False)
    banners = [(4, "340 yards", 16)] * 3

    class Screen:
        i = 0
        last_read_seconds = last_capture_seconds = 0.0

        async def read_hud_async(self, parts):
            par, length, number = banners[min(self.i, len(banners) - 1)]
            self.i += 1
            return Hud(par=par, hole_length=length, hole_number=number)

    e.screen = Screen()
    task = asyncio.create_task(e._watch_hud())

    async def reads(new):
        banners[:], e.screen.i = new, 0
        for _ in range(100):
            if e.screen.i > len(new) + 1:
                break
            await asyncio.sleep(0.01)
    await reads(banners[:])
    # GSPro's round file moved the group to 17 before its banner read (no number on it): it's 17's.
    e.hole_number, e._file_moved_to = 17, 17
    await reads([(4, "400 yards", None)] * 3)
    # The next hole's banner after it is a hole change again.
    await reads([(5, "520 yards", 18)] * 3)
    task.cancel()
    changes = []
    while not e._events.empty():
        if isinstance(x := e._events.get_nowait(), HoleChangeEvent):
            changes.append(x.current)
    assert changes == ["Hole 16, par 4, 340 yards", "Hole 18, par 5, 520 yards"] and e.hole_number == 18


async def test_a_tee_read_with_a_stray_mark_before_the_name_still_settles(tmp_path):
    # GSPro 4.0's tee box read "9 Josh E …" and "Josh E …" on alternate polls: one player's setup.
    e = _mini_engine(tmp_path)
    e.cfg.screen.hud_poll_seconds = 0
    e.cfg.commentary.preshot_settle_seconds = 0
    reads = ["9 Josh E 496.8yd 10.2 yd Tee", "Josh E 496.8yd 10.2 yd Tee"] * 4
    emitted = []

    class Screen:
        last_read_seconds = last_capture_seconds = 0.0

        async def read_hud_async(self, parts):
            text = reads.pop(0) if reads else ""
            return Hud(player_text=text or None, shot_number=1 if text else None, score_to_par="E",
                       to_pin="496.8 yards", par=5, hole_length="497 yards")

    async def emit(hud, stamp):
        emitted.append(hud.player_text)

    e.screen = Screen()
    e._emit_setup = emit
    task = asyncio.create_task(e._watch_hud())
    for _ in range(200):
        if not reads:
            break
        await asyncio.sleep(0.005)
    task.cancel()
    assert len(emitted) == 1
    from commentator.engine import _box_player
    assert _box_player("123 E 496.8yd") == "123" and _box_player("李 E 496.8yd") == "李"


async def test_an_opening_tee_on_screen_takes_gspro_off_its_courses_range(tmp_path):
    # Tee Off from a course's own range logs nothing: GSPro's log still says range at the first tee.
    from commentator.sources.gspro_log import LogEvent, parse_events
    e = _mini_engine(tmp_path)
    e.cfg.source.gspro_log_truth, e.cfg.source.type = True, "gsprolog"
    e.cfg.screen.hud_poll_seconds = e.cfg.screen.range_hud_poll_seconds = 0
    for ev in parse_events("Selected Course: yorkgc_gsp\nLoading course Practice\n"):
        e.gspro.apply(ev)
    tee = Hud(player_text="Josh E Shot 1 325.7 YDS", shot_number=1, score_to_par="E", to_pin="325.7 yards",
              course="York Golf Club", par=4, hole_length="326 yards")
    huds = []

    class Screen:
        last_read_seconds = last_capture_seconds = 0.0

        async def read_hud_async(self, parts):
            hud = huds.pop(0) if huds else Hud(player_text="QUICK CTP")
            return hud() if callable(hud) else hud

        async def snapshot_jpeg(self):
            return None

    e.screen = Screen()

    async def watch(polls):
        huds[:] = polls
        task = asyncio.create_task(e._watch_hud())
        for _ in range(200):
            if not huds:
                break
            await asyncio.sleep(0.005)
        task.cancel()

    await watch([tee] * 5)   # the tee was already up when the booth looked: nothing shows it left the range
    assert e.gspro.mode == "range"
    await watch([Hud(player_text="QUICK CTP"), tee, Hud(player_text="QUICK CTP")] * 3)   # never held
    assert e.gspro.mode == "range"
    def swung():
        e.gspro.apply(LogEvent("shot_fired"))
        return tee

    await watch([Hud(player_text="QUICK CTP"), tee, swung, tee, tee])   # in the air: its score line decides
    assert e.gspro.mode == "range"
    def range_then_swung():   # the read caught the range, then the drive fired before it finished
        e.gspro.apply(LogEvent("shot_fired"))
        return Hud(player_text="QUICK CTP")

    await watch([range_then_swung, tee, tee, tee])
    assert e.gspro.mode == "range"
    await watch([Hud(player_text="QUICK CTP"), Hud(scorecard_open=True), tee])   # one tee poll, then:
    e.gspro.end_round()                       # End Round with the tee still up: the quit round's
    await watch([tee] * 3)
    assert e.gspro.mode == "menu"
    for ev in parse_events("Selected Course: yorkgc_gsp\nLoading course Practice\n"):
        e.gspro.apply(ev)
    await watch([Hud(player_text="QUICK CTP")] * 3 + [tee] * 3)
    assert (e.gspro.mode, e.gspro.course) == ("course", "yorkgc_gsp")


async def test_the_hud_is_read_less_often_on_the_range(tmp_path):
    e = _mini_engine(tmp_path)
    e.cfg.source.gspro_log_truth, e.cfg.source.type = True, "gsprolog"
    e.cfg.screen.hud_poll_seconds, e.cfg.screen.range_hud_poll_seconds = 0.01, 3600
    e.gspro.mode = "range"
    reads = []

    class Screen:
        last_read_seconds = last_capture_seconds = 0.0

        async def read_hud_async(self, parts):
            reads.append(e.gspro.mode)
            return Hud(player_text="QUICK CTP")

    e.screen = Screen()
    task = asyncio.create_task(e._watch_hud())
    await asyncio.sleep(0.2)
    assert reads == ["range"]   # once, then not again within range_hud_poll_seconds
    e.gspro.mode = "menu"
    for _ in range(100):
        if len(reads) >= 4:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    assert reads[1:4] == ["menu"] * 3   # off the range: every poll


def test_ocr_threads_are_capped_at_the_cpu_count_and_onnxruntime_does_not_spin(monkeypatch):
    import sys
    import types

    pytest.importorskip("rapidocr")
    from rapidocr.inference_engine.onnxruntime.main import OrtInferSession

    from commentator import screen as scr
    from commentator.config import ScreenConfig

    monkeypatch.setattr(OrtInferSession, "_init_sess_opts", OrtInferSession.__dict__["_init_sess_opts"])
    made = []
    monkeypatch.setitem(sys.modules, "rapidocr", types.SimpleNamespace(RapidOCR=lambda params=None: made.append(params)))
    monkeypatch.setattr(scr.os, "cpu_count", lambda: 4)
    s = scr.Screen(ScreenConfig(ocr_threads=6))
    s._ocr_engine()
    # RapidOCR silently drops a cap above the CPU count (taking every core), so it's clamped.
    assert made == [{"EngineConfig.onnxruntime.intra_op_num_threads": 4}]
    scr._ort_no_spin()   # twice: wrapped once

    class Cfg(dict):
        enable_cpu_mem_arena = False

    opts = OrtInferSession._init_sess_opts(Cfg())
    assert opts.get_session_config_entry("session.intra_op.allow_spinning") == "0"
    assert opts.get_session_config_entry("session.inter_op.allow_spinning") == "0"


async def test_the_scorecard_title_is_read_when_the_log_says_a_hole_ended_and_every_2s_otherwise(tmp_path, monkeypatch):
    import time as real_time
    from commentator.sources.gspro_log import parse_events
    e = _mini_engine(tmp_path)
    e.cfg.screen.hud_poll_seconds = 0
    tee = Hud(player_text="Josh E Shot 1 325.7 YDS", shot_number=1, score_to_par="E", to_pin="325.7 yards",
              course="York Golf Club", par=4, hole_length="326 yards")
    polls: list[bool] = []
    script: list = []
    clock = [1000.0]

    class Clock:   # the engine's clock only: a second per HUD read
        def __getattr__(self, name):
            return getattr(real_time, name)

        def monotonic(self):
            return clock[0]

    patch_engine(monkeypatch, "time", Clock())

    class Screen:
        last_read_seconds = last_capture_seconds = 0.0

        async def read_hud_async(self, parts):
            if parts == ["scorecard"]:
                return Hud()
            clock[0] += 1.0
            polls.append("scorecard_title" in parts)
            step = script.pop(0) if script else None
            if callable(step):
                step()
            return Hud(scorecard_open=True) if step == "card" and "scorecard_title" in parts else tee

        async def snapshot_jpeg(self):
            return None

    e.screen = Screen()
    e._emit_setup = lambda hud, stamp: asyncio.sleep(0)

    async def watch(steps):
        polls.clear()
        script[:] = steps
        task = asyncio.create_task(e._watch_hud())
        for _ in range(400):
            if not script:
                break
            await asyncio.sleep(0.002)
        task.cancel()
        return polls[:len(steps)]

    # No log followed (or GSPro 3.1, whose log misses hole ends): every poll, as before.
    assert all(await watch([None] * 6))
    e._fire_log_followed = lambda: True
    e.gspro.version = "3.1.6.20"
    assert all(await watch([None] * 6))
    e.gspro.version = "4.0"
    patch_engine(monkeypatch, "SCORECARD_DUE_SECONDS", 0.0)
    assert await watch([None] * 5) == [True, False, True, False, True]

    def holed_out():
        for ev in parse_events("Real putt made and all players done - AllPlayersHoledOut\n"):
            e.gspro.apply(ev)
    patch_engine(monkeypatch, "SCORECARD_DUE_SECONDS", 60.0)
    got = await watch([None, None, holed_out] + [None] * 4)
    assert got == [True, False, True] + [True] * 4    # then the card is due: every poll
    patch_engine(monkeypatch, "SCORECARD_DUE_SECONDS", 0.0)
    # A card opened from the menu, outside any hole end, is caught and then followed every poll.
    assert await watch([None, None, "card", "card", "card", None, None]) == \
        [True, False, True, True, True, True, False]


async def test_gsprolog_hole_corrects_the_count_and_moves_the_holes_shots(tmp_path):
    from commentator.course_card import CourseCard
    from commentator.models import HoleChangeEvent
    from commentator.round import Round
    from commentator.state import ShotRecord
    e = _mini_engine(tmp_path)
    e.cfg.source.gspro_log_truth, e.cfg.source.type = True, "gsprolog"
    r = Round(league=e.league, gspro_players=["Josh"], course="Cabot Cliffs", scheduled_format=None,
              holes=9, start_hole=10, is_league=False)
    r.course_card = CourseCard(name="Cabot Cliffs", index={},
                               par={10: 5, 11: 4, 12: 3, 13: 4, 14: 3, 15: 5, 16: 3, 17: 4, 18: 5})
    e.round, e.hole_number, r.seq = r, 16, 7          # counted two holes too many, on hole 14
    r.par.update({5: 3, 6: 5, 7: 3})
    e.state.current_hole = "Hole 16, par 3, 158 yards"
    hud = Hud(par=3, hole_length="158 yards", player_text="Josh E Shot 2", shot_number=2)
    e.gspro.hole_by[0], e.gspro._score[(0, 13)] = 13, 1   # the log: hole 14 (0-based 13), one stroke
    assert e._log_hole_disagrees(hud) == 14
    assert e._log_hole_disagrees(Hud(par=3, hole_length="158 yards", player_text="Josh E Shot 3",
                                     shot_number=3)) is None   # the log's stroke count isn't this one
    assert e._log_hole_disagrees(Hud(par=5, hole_length="158 yards", player_text="Josh E Shot 2",
                                     shot_number=2)) is None   # hole 14 isn't a par 5 on the card
    rec = ShotRecord("Josh", Shot(), e.state.current_hole, Hud(), [], round_id=r.id, hole_seq=7, shot_id=None)
    e.state.record_shot(rec)
    await e.handle_hole_change(HoleChangeEvent(previous=None, current="Hole 14, par 3, 158 yards",
                                               correction="log"))
    assert r.seq == 5 and rec.hole_seq == 5 and rec.hole == "Hole 14, par 3, 158 yards"
    assert r.par == {5: 3} and e.state.current_hole == "Hole 14, par 3, 158 yards"


async def test_a_log_correction_leaves_the_finished_holes_shots_where_they_were(tmp_path):
    # Steve, Brasstown 16 -> 17: the 17th's banner length unread, so its tee shot was recorded on 16; the
    # log's hole then moved the booth on, and took all of 16's shots with it (16 left with none).
    from commentator.models import HoleChangeEvent
    from commentator.round import Round
    from commentator.state import ShotRecord
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round, e.hole_number, r.seq = r, 16, 16
    sixteen, seventeen = "Hole 16, par 4, 275 metres", "Hole 17, par 3"
    e.state.current_hole = sixteen
    recs = []
    # Ann's tee shot on 17 is recorded before Steve's last putt on 16 (handlers finish out of order),
    # and Ann's putt on 17, conceded, is in before the correction.
    for who, n, log_hole, outcome in (("Steve", 1, 16, None), ("Steve", 2, 16, None), ("Ann", 1, 17, None),
                                      ("Steve", 3, 16, "conceded"), ("Ann", 2, 17, "conceded"), ("Steve", 1, None, None)):
        sid = e.store.record_shot(player=who, hole=sixteen, shot=Shot(ball_speed=80), before=Hud(shot_number=n),
                                  after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
        rec = ShotRecord(who, Shot(), sixteen, Hud(), [], round_id=r.id, hole_seq=16, par=4, shot_id=sid)
        rec.outcome, rec.log_hole = outcome, log_hole
        e.state.record_shot(rec)
        recs.append(rec)
    gimme = e.store.record_gimme(recs[3].shot_id)   # Steve's putt conceded late: after later rows
    e._gimme_ids[recs[3].shot_id] = gimme
    # Steve's tee shot on 16: at impact the log still had 15 (finished), but its score line says 16;
    # kept on the record, since the log forgets it after a few dozen shots.
    recs[0].log_hole = None
    e.gspro._fire_info[7] = {"player": 0, "hole": 15, "score": 1}
    e._fire_rows[7] = (recs[0].shot_id, recs[0], 0, 14)
    e._apply_log_corrections()
    del e.gspro._fire_info[7], e._fire_rows[7]
    r.picked_up = {("Ann", 16), ("Steve", 16)}
    e._tee_concedes[r.id] = {("Ann", 16): (1, 15)}   # had Ann conceded 16 on the tee, it stays 16's
    await e.handle_hole_change(HoleChangeEvent(previous=None, current=seventeen, correction="log"))
    assert r.picked_up == {("Ann", 16), ("Steve", 16)}
    await e.handle_hole_change(HoleChangeEvent(previous=None, current=sixteen, correction="revert"))
    e._picked_fires[99] = recs[2].shot_id   # and a pick-up of her own on 17: that goes with her shots
    await e.handle_hole_change(HoleChangeEvent(previous=None, current=seventeen, correction="log"))
    assert r.picked_up == {("Ann", 16), ("Ann", 17), ("Steve", 16)}
    # Steve's pick-up given to his shot that moves (filed under 16, the log's 17): it goes with it.
    await e.handle_hole_change(HoleChangeEvent(previous=None, current=sixteen, correction="revert"))
    e._picked_fires[98] = recs[5].shot_id
    await e.handle_hole_change(HoleChangeEvent(previous=None, current=seventeen, correction="log"))
    assert r.picked_up == {("Ann", 16), ("Ann", 17), ("Steve", 17)}
    del e._picked_fires[98]
    r.picked_up.add(("Steve", 16))
    await e.handle_hole_change(HoleChangeEvent(previous=None, current=sixteen, correction="revert"))
    r.picked_up.discard(("Ann", 17))
    e._tee_concedes.clear()
    e._picked_fires.clear()
    await e.handle_hole_change(HoleChangeEvent(previous=None, current=seventeen, correction="log"))
    assert r.seq == 17 and [x.hole_seq for x in recs] == [16, 16, 17, 16, 17, 17]   # no log hole: moves
    assert r.picked_up == {("Ann", 17), ("Steve", 16)}   # Ann's went with her shots; Steve's 16 stayed
    assert [x.par for x in recs] == [4, 4, 3, 4, 3, 3]
    holes = dict(e.store.db.execute("SELECT id, hole FROM shots"))
    assert [holes[x.shot_id] for x in recs] == [sixteen if x.hole_seq == 16 else seventeen for x in recs]
    assert holes[gimme] == sixteen
    # Reverting a misread hole change takes every shot back, whatever the log said.
    await e.handle_hole_change(HoleChangeEvent(previous=None, current=sixteen, correction="revert"))
    assert r.seq == 16 and all(x.hole_seq == 16 for x in recs)
    assert r.picked_up == {("Ann", 16), ("Steve", 16)}
    assert set(dict(e.store.db.execute("SELECT id, hole FROM shots")).values()) == {sixteen}


def test_gspros_round_file_moves_a_shot_filed_under_another_hole_and_leaves_pickups_be(tmp_path):
    # Steve's last stroke on 16 was filed under 17 (the booth moved on early) as stroke 1; GSPro's round
    # file has it on 16 as stroke 3. Ann picked up on 16: a concession writes no stroke, so it stays.
    from commentator import round_file
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve", "Ann"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round, r.seq = r, 17
    sixteen, seventeen = "Hole 16, par 4, 275 metres", "Hole 17, par 3"
    r.picked_up = {("Ann", 16)}
    recs = []
    for n, hole, seq, sp, mull in ((1, sixteen, 16, 150.0, False), (2, sixteen, 16, 100.0, False),
                                   (1, seventeen, 17, 40.1, True), (1, seventeen, 17, 40.0, False)):
        sid = e.store.record_shot(player="Steve", hole=hole, shot=Shot(ball_speed=sp), before=Hud(shot_number=n),
                                  after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
        rec = ShotRecord("Steve", Shot(ball_speed=sp), hole, Hud(), [], round_id=r.id, hole_seq=seq, shot_number=n,
                         par=4 if seq == 16 else 3, shot_id=sid)
        rec.mulligan = mull
        e.state.record_shot(rec)
        recs.append(rec)
    entries = [_round_entry(1, 150.0, name="Steve", hole=15), _round_entry(2, 100.0, name="Steve", hole=15),
               _round_entry(3, 40.0, name="Steve", hole=15)]
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)
    from commentator.sources.gspro_files import RoundFileWatch
    e._round_watch = w = RoundFileWatch(str(tmp_path))
    w.seen_at = {t.shot_id: time.monotonic() for t in e._file_tracks}
    w.written = e._booth_wall0 - 1   # an earlier session's file: never relabels this round's shots
    written, left = e.store.apply_round_file(e._file_tracks, now=time.time())
    assert written == 2 and [t.shot_number for t in left] == [3]
    assert not e._refile_from_round_file(left)
    w.written = time.time()
    e._round_started_at = time.monotonic() + 1   # strokes read before the round started: not this round's
    assert not e._refile_from_round_file(left)
    e._round_started_at = 0.0
    # GSPro on to another round before the booth closed this one: a known other course's stroke, or
    # one of another GSPro round than the shots the follow tied to this one, isn't this round's.
    from dataclasses import replace as _re
    e.store.record_shot(player="Al", hole="Hole 1", shot=Shot(ball_speed=90.0), before=Hud(shot_number=1),
                        after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None,
                        course="Augusta National")
    r.course = "Brasstown"
    elsewhere = [_re(t, course_key="augusta_national_gsp") for t in left]
    assert not e._refile_from_round_file(elsewhere) and recs[3].hole_seq == 17
    # A course whose name starts like this one's, known by its exact key, is another too.
    e.store.record_shot(player="Al", hole="Hole 1", shot=Shot(ball_speed=90.0), before=Hud(shot_number=1),
                        after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None,
                        course="Brasstown Par 3")
    par3 = [_re(t, course_key="brasstown_par_3_gsp") for t in left]
    assert not e._file_round_test(r)(par3[0]) and e._file_round_test(r)(left[0])
    # The round's course unread at its start: the shot's own stored course tells.
    r.course = None
    e.store.db.execute("UPDATE shots SET course = 'Brasstown' WHERE id = ?", (recs[3].shot_id,))
    assert not e._refile_from_round_file(elsewhere) and recs[3].hole_seq == 17
    # GSPro's round 8 on the same course, the file replaced whole (round 7's pinned strokes gone from it).
    e._pin_file_track(e._file_tracks[0], recs[0].shot_id)
    e.store.db.execute("UPDATE shots SET record_uuid = ?", (r.uuid,))
    later = [_re(t, round_id=8, shot_id="new-" + t.shot_id) for t in left]
    e._file_tracks = later
    w.seen_at.update({t.shot_id: time.monotonic() for t in later})
    assert not e._file_round_test(r)(later[0]) and e._file_round_test(r)(left[0])
    assert e._file_round_ids() == {r.uuid: {7}}   # (the store's, too)
    assert not e._refile_from_round_file(later) and recs[3].hole_seq == 17
    e._file_pins.clear()
    e._file_tracks = round_file.tracks(entries)
    assert e._refile_from_round_file(left)
    moved = recs[3]
    assert e._file_pins == {entries[2]["ShotID"]: moved.shot_id}   # the store takes it whatever its number
    assert (moved.hole_seq, moved.hole, moved.shot_number, moved.par) == (16, sixteen, 3, 4)
    assert (recs[2].hole_seq, recs[2].hole) == (17, seventeen)   # the mulligan isn't GSPro's stroke
    row = e.store.db.execute("SELECT hole, shot_number FROM shots WHERE id = ?", (moved.shot_id,)).fetchone()
    assert tuple(row) == (sixteen, 3)
    assert r.picked_up == {("Ann", 16)} and r.seq == 17
    # The store refused the pin (another round, known since): the shot goes back where it was.
    e._drop_refused_pins(e._file_tracks)
    assert not e._file_pins and (moved.hole_seq, moved.hole, moved.shot_number, moved.par) == (17, seventeen, 1, 3)
    row = e.store.db.execute("SELECT hole, shot_number FROM shots WHERE id = ?", (moved.shot_id,)).fetchone()
    assert tuple(row) == (seventeen, 1)
    assert e._refile_from_round_file(left) and (moved.hole_seq, moved.shot_number) == (16, 3)
    written, left = e.store.apply_round_file(e._file_tracks, now=time.time(), rewrite=False)
    assert written == 1 and not left and not e._refile_from_round_file(left)


def test_gspros_round_file_ties_strokes_to_the_round_by_its_gspro_course_folder(tmp_path):
    # Wentworth by the Sea is played from GSPro's balsams_gsp folder (GSPro lists it as Balsams Panorama),
    # and the booth has shots on the real Balsams Panorama too: the stroke's key is Wentworth's folder.
    from dataclasses import replace as _re

    from commentator import round_file
    from commentator.course_card import CourseCard
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Dan"], course="Wentworth by the Sea", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round = r
    for course, sp in (("Balsams Panorama", 90.0), ("Wentworth by the Sea", 150.0)):
        e.store.record_shot(player="Dan", hole="Hole 1", shot=Shot(ball_speed=sp), before=Hud(shot_number=1),
                            after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None,
                            course=course)
    e.store.db.execute("UPDATE shots SET record_uuid = ? WHERE course = 'Wentworth by the Sea'", (r.uuid,))
    t = round_file.tracks([{**_round_entry(1, 150.0), "CourseKey": "balsams_gsp"}])
    assert not e._file_round_test(r)(t[0])   # no card: by name it's Balsams Panorama's
    assert e.store.apply_round_file(t, now=time.time(), folders=e._round_file_folders()) == (0, t)
    r.course_card = CourseCard(name="Wentworth by the Sea", par={}, index={}, folder="balsams_gsp")
    assert e._file_round_test(r)(t[0]) and e._file_round_test(r)(t[0], "Wentworth by the Sea")
    assert e._file_ours(t[0], r, "test")
    assert not e._file_round_test(r)(_re(t[0], course_key="balsams_gsp - bak"))
    assert e.store.apply_round_file(t, now=time.time(), folders=e._round_file_folders()) == (1, [])
    # Read again before the round is (a booth restart): the folder kept still ties it.
    assert e.store.apply_round_file(t, now=time.time()) == (1, [])
    assert e.store.db.execute("SELECT count(*) FROM shot_tracks").fetchone()[0] == 1
    assert not round_file.folder_is("pinevalley_gsp", "pine_valley_gsp") and round_file.folder_is("Balsams_GSP", "balsams_gsp")
    # A card a near miss found isn't sure of its folder (unless GSPro's log loaded it): by name again.
    r.course_card.name_unsure = True
    assert e._round_course_folder(r) is None and not e._file_round_test(r)(t[0])
    # Only the folder loaded as the round started confirms it, not the next course GSPro loads.
    e.cfg.source.gspro_log_truth, e.gspro.mode, e.gspro.course = True, "course", "balsams_gsp"
    assert e._round_course_folder(r) is None
    r.loaded_folder = "balsams_gsp"
    assert e._round_course_folder(r) == "balsams_gsp"
    # What GSPro loaded is the round's folder, whatever card its name found.
    r.course_card.name_unsure, r.loaded_folder = False, "balsams_v2_gsp"
    assert e._round_course_folder(r) == "balsams_v2_gsp" and not e._file_round_test(r)(t[0])
    # A round continued after a restart, GSPro's load unread: the folder kept for its record stands.
    e.cfg.source.gspro_log_truth = False
    again = Round(league=e.league, gspro_players=["Dan"], course="Wentworth by the Sea", scheduled_format=None,
                  holes=18, start_hole=1, is_league=False)
    again.uuid, again.voice_from_seq = r.uuid, 1
    e._start_round(again)
    assert again.uuid == r.uuid and again.loaded_folder == "balsams_gsp"


def test_a_shot_moved_for_a_stroke_found_to_be_another_shots_goes_back_whole(tmp_path):
    # Moved (stroke number unread, a conceded tap-in with it) for a stroke the live handler then ties to
    # another shot: it goes back to where it was, its unread number with it.
    from commentator import round_file
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round, r.seq = r, 17
    seventeen = "Hole 17, par 3"
    ids = [e.store.record_shot(player="Steve", hole=h, shot=Shot(ball_speed=sp), before=Hud(shot_number=n),
                               after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
           for n, sp, h in ((None, 40.0, seventeen), (4, 1.0, "Hole 16"), (1, 40.0, seventeen))]
    e.store.db.execute("UPDATE shots SET shot_number = NULL WHERE id = ?", (ids[0],))
    x = ShotRecord("Steve", Shot(ball_speed=40.0), seventeen, Hud(), [], round_id=r.id, hole_seq=17, par=3,
                   shot_id=ids[0])
    e.state.record_shot(x)
    t = round_file.tracks([_round_entry(1, 150.0, name="Steve", hole=15), _round_entry(2, 100.0, name="Steve", hole=15),
                           _round_entry(3, 40.0, name="Steve", hole=15)])[-1]
    e._refile_shot(x, t, 16)
    assert (x.hole_seq, x.shot_number) == (16, 3)
    e._gimme_ids[ids[0]] = ids[1]   # its tap-in conceded since, on the hole it was moved to
    e._pin_file_track(t, ids[2])
    assert (x.hole_seq, x.hole, x.shot_number, x.par) == (17, seventeen, None, 3)
    rows = e.store.db.execute(f"SELECT hole, shot_number FROM shots WHERE id IN ({ids[0]}, {ids[1]}) ORDER BY id")
    assert [tuple(row) for row in rows] == [(seventeen, None), (seventeen, None)]
    assert e._file_pins == {t.shot_id: ids[2]} and not e._file_unrefile
    # Recorded live on GSPro's stroke 1 (the screen read 3), the pin refused since: the screen's count.
    y = ShotRecord("Steve", Shot(ball_speed=40.0), seventeen, Hud(), [], round_id=r.id, hole_seq=17, par=3,
                   shot_number=1, shot_id=ids[2])
    t17 = round_file.tracks([_round_entry(1, 40.0, name="Steve", hole=16)])[0]
    e._keep_screen_stroke(y, t17, 3)
    e._pin_file_track(t17, ids[2])
    e._drop_refused_pins([t17])
    assert y.shot_number == 3 and e.store.db.execute(
        "SELECT shot_number FROM shots WHERE id = ?", (ids[2],)).fetchone()[0] == 3
    # Moved for a stroke the live handler, recording it on GSPro's number, finds is another shot's.
    e._refile_shot(x, t, 16)
    e._keep_screen_stroke(y, t, 2)
    e._pin_file_track(t, ids[2])
    assert (x.hole_seq, x.hole, x.shot_number) == (17, seventeen, None)


def test_gspros_full_name_isnt_a_league_player_known_by_the_first_alone(tmp_path):
    e = _mini_engine(tmp_path)
    e.league._aliases.update({"alex smith": "Alex Smith", "alex": "Alex Smith", "smitty": "Alex Smith"})
    assert e._file_player("Alex") == "Alex Smith" and e._file_player("SMITTY") == "Alex Smith"
    assert e._file_player("Alex Smith") == "Alex Smith" and e._file_player("Alex S.") == "Alex Smith"
    assert e._file_player("Alex Jones") is None and not e._file_names_fit("Alex Jones", "Alex Smith")
    # A player known by a short form of the roster's name: GSPro's abbreviation of it is them.
    e.league._aliases.update({"william smith": "William Smith", "bill": "William Smith", "bill smith": "William Smith"})
    assert e._file_player("Bill S.") == "William Smith" and e._file_player("Bill Jones") is None
    # An initial no alias spells out: the one player whose full name it fits, none if two do.
    e.league._aliases["alex johnson"] = "Alex Johnson"
    e.league.player_team.update({"Alex Smith": "", "Alex Johnson": "", "William Smith": ""})
    assert e._file_player("Alex J.") == "Alex Johnson" and e._file_player("Alex Q.") is None
    e.league._aliases["alex jones"] = "Alex Jones"
    e.league.player_team["Alex Jones"] = ""
    assert e._file_player("Alex J.") is None
    # A guest whose name only contains a player's ("Daniel", with Dan Smith known as "Dan") isn't him.
    e.league._aliases.update({"dan smith": "Dan Smith", "dan": "Dan Smith"})
    assert e._file_player("Dan") == "Dan Smith" and e._file_player("Daniel") is None
    assert not e._file_names_fit("Daniel", "Dan Smith")


def test_two_strokes_refiled_at_one_speed_keep_their_order(tmp_path):
    from commentator import round_file
    from commentator.round import Round
    from commentator.sources.gspro_files import RoundFileWatch
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round, r.seq = r, 17
    recs = []
    for n, sp in ((1, 150.1), (2, 150.0)):   # really his 16th's 2nd and 3rd
        sid = e.store.record_shot(player="Steve", hole="Hole 17", shot=Shot(ball_speed=sp), before=Hud(shot_number=n),
                                  after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
        rec = ShotRecord("Steve", Shot(ball_speed=sp), "Hole 17", Hud(), [], round_id=r.id, hole_seq=17,
                         shot_number=n, shot_id=sid)
        e.state.record_shot(rec)
        recs.append(rec)
    entries = [_round_entry(2, 150.0, name="Steve", hole=15), _round_entry(3, 150.1, name="Steve", hole=15)]
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)
    e._round_watch = w = RoundFileWatch(str(tmp_path))
    w.seen_at = {t.shot_id: time.monotonic() for t in e._file_tracks}
    w.written, e._round_started_at = time.time(), 0.0
    _, left = e.store.apply_round_file(e._file_tracks, now=time.time())
    assert len(left) == 2 and e._refile_from_round_file(left)
    assert [(x.hole_seq, x.shot_number) for x in recs] == [(16, 2), (16, 3)]
    assert e._file_pins == {entries[0]["ShotID"]: recs[0].shot_id, entries[1]["ShotID"]: recs[1].shot_id}


def test_a_shot_struck_after_gspro_wrote_a_stroke_isnt_refiled_as_it(tmp_path):
    # Steve's 3rd putt on 17 went unrecorded; his 4th, at nearly its speed, struck after GSPro wrote the
    # 3rd, is a later stroke: not moved to the 3rd's number.
    from commentator import round_file
    from commentator.round import Round
    from commentator.sources.gspro_files import RoundFileWatch
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round, r.seq = r, 17
    sid = e.store.record_shot(player="Steve", hole="Hole 17", shot=Shot(ball_speed=8.0, putter=True),
                              before=Hud(shot_number=4), after=Hud(), tags=[], carry_game_yards=None,
                              total_yards=None, offline_yards=None)
    now = time.monotonic()
    rec = ShotRecord("Steve", Shot(ball_speed=8.0, putter=True), "Hole 17", Hud(), [], round_id=r.id, hole_seq=17,
                     shot_number=4, shot_id=sid, impact_at=now)
    e.state.record_shot(rec)
    entry = _round_entry(3, 7.8, name="Steve", hole=16)
    entry["activeShot"]["sd"]["isPutt"] = True
    e._file_entries, e._file_tracks = [entry], round_file.tracks([entry])
    assert e._file_tracks[0].putt
    e._round_watch = w = RoundFileWatch(str(tmp_path))
    w.seen_at = {entry["ShotID"]: now - 20}
    w.written, e._round_started_at = time.time(), 0.0
    assert not e._refile_from_round_file(e._file_tracks) and rec.shot_number == 4
    w.seen_at = {entry["ShotID"]: now + 1}   # (written after it was struck: it may be the one)
    assert e._refile_from_round_file(e._file_tracks) and rec.shot_number == 3


def test_gspros_round_file_corrects_the_hole_the_group_is_on(tmp_path):
    from commentator import round_file
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round, r.seq = r, 17
    e.state.current_hole = seventeen = "Hole 17, par 3"
    rec = ShotRecord("Steve", Shot(ball_speed=40.0), seventeen, Hud(), [], round_id=r.id, hole_seq=17, shot_id=1)
    rec.impact_seq, e._shot_seq = 1, 2
    e.state.record_shot(rec)
    stroke = round_file.tracks([_round_entry(3, 40.0, name="Steve", hole=15)])[0]
    # A ball struck since (a handler finishing late): only the shot moves, not the group.
    e._file_hole_check(rec, stroke, r, 17, seventeen, "[t]")
    assert e._events.empty() and (rec.hole_seq, rec.hole) == (16, "Hole 16")
    rec.hole_seq, rec.hole, e._shot_seq = 17, seventeen, 1
    assert e._file_hole_check(rec, stroke, r, 17, seventeen, "[t]") == ("Hole 16", None, 3)   # (called there)
    ev = e._events.get_nowait()
    assert (ev.current, ev.correction, e.hole_number) == ("Hole 16", "round file", 16)
    assert e._file_moved_to is None   # (moved back: hole 16's banner was read already, not still to come)
    # A stroke that ended the hole (in the cup, a gimme, or picked up short) moves alone: the group may
    # have moved on. (A holed stroke's DistanceToPin is from where it was struck: here, 200.06 m.)
    for to_pin in (200.06, 50.0):
        rec.hole_seq, rec.hole, rec.shot_number = 17, seventeen, None
        ended = round_file.tracks([_round_entry(3, 40.0, name="Steve", hole=15, hole_result=7, holed=True,
                                                to_pin=to_pin)])[0]
        assert (ended.in_cup, ended.picked_up) == (to_pin > 100, to_pin < 100)
        e._file_hole_check(rec, ended, r, 17, seventeen, "[t]")
        assert e._events.empty() and (rec.hole_seq, rec.hole, rec.shot_number) == (16, "Hole 16", 3)
    # On the round's hole, a shot recorded before the hole was read takes GSPro's hole (the group stays).
    rec.hole, rec.shot_number = None, None
    e._file_hole_check(rec, stroke, r, 16, None, "[t]")
    assert e._events.empty() and (rec.hole_seq, rec.hole, rec.shot_number) == (16, "Hole 16", 3)
    # The next hole's banner, held back while the ball was followed, moves the group on itself (its
    # recap and all): the shot alone moves now.
    from commentator.engine import HoleWatch
    rec.hole_seq, rec.hole, e._shot_seq, r.seq, e.state.current_hole = 15, "Hole 15", 1, 15, "Hole 15"
    e._hole_watch = HoleWatch()
    e._hole_watch.current = "par 4 400"
    e._hole_watch.changed("par 3 160", busy=True)
    e._file_hole_check(rec, stroke, r, 15, "Hole 15", "[t]")
    assert e._events.empty() and (rec.hole_seq, rec.hole) == (16, "Hole 16")
    # ...and its banner, once read, gives the shot the hole's full label.
    r.seq = 16
    e._relabel_refiled(r, "Hole 16, par 3, 160 yards")
    assert rec.hole == "Hole 16, par 3, 160 yards"
    e._hole_watch, r.seq, e.state.current_hole = None, 17, seventeen
    # Nor a group the booth has no hole read for: the shot alone moves, and is stored on GSPro's.
    rec.hole_seq, rec.hole, e.state.current_hole, e._shot_seq = 17, None, None, 1
    e._file_hole_check(rec, stroke, r, 17, None, "[t]")
    assert e._events.empty() and (rec.hole_seq, rec.hole) == (16, "Hole 16")


async def test_a_hole_correction_leaves_the_shots_gspros_round_file_has_on_their_hole(tmp_path):
    from commentator import round_file
    from commentator.models import HoleChangeEvent
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round, r.seq = r, 16
    e.state.current_hole = sixteen = "Hole 16, par 4"
    recs = []
    for n, sp in ((1, 150.0), (2, 100.0)):   # his 16th's second shot was really the 17th's tee shot
        sid = e.store.record_shot(player="Steve", hole=sixteen, shot=Shot(ball_speed=sp), before=Hud(shot_number=n),
                                  after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
        rec = ShotRecord("Steve", Shot(ball_speed=sp), sixteen, Hud(), [], round_id=r.id, hole_seq=16, shot_number=n,
                         shot_id=sid)
        e.state.record_shot(rec)
        recs.append(rec)
    e._file_tracks = round_file.tracks([_round_entry(1, 150.0, name="Steve", hole=15),
                                        _round_entry(1, 100.0, name="Steve", hole=16, sid="tee17")])
    assert e.store.apply_round_file(e._file_tracks[:1], now=time.time())[0] == 1
    # The log still had him on 16 at the tee shot, but the file (pinned live, not yet stored) has it on 17.
    recs[1].log_hole, e._file_pins["tee17"] = 16, recs[1].shot_id
    await e.handle_hole_change(HoleChangeEvent(previous=None, current="Hole 17", correction="round file"))
    assert (recs[0].hole_seq, recs[0].hole) == (16, sixteen)
    assert (recs[1].hole_seq, recs[1].hole) == (17, "Hole 17")


async def test_a_log_correction_with_the_par_unread_takes_the_cards(tmp_path):
    from commentator.course_card import CourseCard
    from commentator.models import HoleChangeEvent
    from commentator.round import Round
    from commentator.state import ShotRecord
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    r.course_card = CourseCard(name="Brasstown", index={}, par={16: 4, 17: 3, 18: 5})
    e.round, e.hole_number, r.seq, e.current_par = r, 16, 16, 4
    r.par[16] = 4
    e.state.current_hole = "Hole 16, par 4, 275 metres"
    rec = ShotRecord("Steve", Shot(), e.state.current_hole, Hud(), [], round_id=r.id, hole_seq=16, par=4)
    e.state.record_shot(rec)
    await e.handle_hole_change(HoleChangeEvent(previous=None, current="Hole 17", correction="log"))
    assert (rec.hole_seq, rec.par, r.par, e.current_par) == (17, 3, {16: 4, 17: 3}, 3)
    # Nothing knows its par: unknown, not the hole before's.
    r.course_card, r.par = None, {17: 3}
    await e.handle_hole_change(HoleChangeEvent(previous=None, current="Hole 18", correction="log"))
    assert (rec.hole_seq, rec.par, r.par, e.current_par) == (18, None, {17: 3}, None)


def test_an_unnumbered_opening_banner_gets_the_start_hole(tmp_path):
    # Dan, Bethpage Black: the first banner read "par 4, 426 yards" with no "1" (and the count was reset
    # at the last round's end), so the opening hole's shots were stored without a hole number.
    from commentator.round import Round
    from commentator.state import ShotRecord
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Dan"], course="Bethpage Black", scheduled_format=None,
              holes=9, start_hole=1, is_league=False)
    e.round, e.hole_number = r, None
    e.state.current_hole = "par 4, 426 yards"
    sid = e.store.record_shot(player="Dan", hole="par 4, 426 yards", shot=Shot(ball_speed=150, vla=12, club="DR"),
                              before=Hud(lie="tee", shot_number=1), after=Hud(), tags=[],
                              carry_game_yards=None, total_yards=None, offline_yards=None)
    rec = ShotRecord("Dan", Shot(), "par 4, 426 yards", Hud(), [], round_id=r.id, hole_seq=1, shot_id=sid)
    e.state.record_shot(rec)
    e._number_start_hole(r)
    assert e.hole_number == 1 and e.state.current_hole == "Hole 1, par 4, 426 yards"
    assert rec.hole == "Hole 1, par 4, 426 yards"
    assert e.store.db.execute("SELECT hole FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "Hole 1, par 4, 426 yards"
    # A start hole that's only a guess isn't used; a numbered banner is left alone.
    e.hole_number, e.state.current_hole, r.start_hole_assumed = None, "par 4, 426 yards", True
    e._number_start_hole(r)
    assert e.hole_number is None
    e.state.current_hole, r.start_hole_assumed = "Hole 1, par 4, 426 yards", False
    e._number_start_hole(r)
    assert e.state.current_hole == "Hole 1, par 4, 426 yards"
    assert e.hole_number == 1   # a round quit and restarted on the same tee: the banner had it, the count didn't
    # Dan, Tobacco Road: menu banners counted on to "Hole 11" before the round; at its start that's replaced.
    e.hole_number, e.state.current_hole = 11, "Hole 11, par 5, 530 yards"
    e._number_start_hole(r)
    assert e.hole_number == 11
    e._number_start_hole(r, opening=True)
    assert e.hole_number == 1 and e.state.current_hole == "Hole 1, par 5, 530 yards"
    # Dan, Sheep Ranch: a round joined on its opening hole (the log's number, 1) numbers the banner too,
    # taking along the tee shot struck before it was joined (no round's yet).
    e.hole_number, e.state.current_hole = 1, "par 5, 524 yards"
    early = ShotRecord("Dan", Shot(), "par 5, 524 yards", Hud(), [], shot_id=None)
    e.state.record_shot(early)
    e._number_start_hole(r)
    assert e.state.current_hole == "par 5, 524 yards"   # the count already had it
    e._number_start_hole(r, joined=True)
    assert e.state.current_hole == "Hole 1, par 5, 524 yards" and early.hole == "Hole 1, par 5, 524 yards"


def test_a_stroke_set_up_in_yards_is_off_the_green(tmp_path):
    # GSPro shows yards off the green and feet on it; switching to putt mode off the green shows feet too.
    e = _mini_engine(tmp_path)
    off = Hud(player_text="Dan 4th (+2) Shot 4 11.2 YDS", shot_number=4, to_pin="11.2 yards", lie="green")
    assert e._set_up_in_yards(off)
    e._setup_yards[("Dan", 5)] = True             # set up in yards, then switched to putt mode: feet now
    assert e._set_up_in_yards(Hud(player_text="Dan 5th Shot 5 33 FT", shot_number=5, to_pin="33 feet", lie="green"))
    e._setup_yards[("Dan", 6)] = False            # set up on the green in feet
    assert not e._set_up_in_yards(Hud(player_text="Dan 6th Shot 6 5 FT", shot_number=6, to_pin="5 feet", lie="green"))
    assert not e._set_up_in_yards(Hud(player_text="Dan 7th Shot 7 9 FT", shot_number=7, to_pin="9 feet", lie="green"))
    assert e._off_green_lie(off) == "fringe"
    assert e._off_green_lie(Hud(lie="fairway")) == "fairway"
    assert e._off_green_lie(Hud(lie="rough")) == "fringe"   # no rough without GSPro's penalty for it


def test_the_impact_lie_is_the_one_read_at_setup(tmp_path):
    e = _mini_engine(tmp_path)
    e._setup_lies[("Josh", 2, "10.8 yards")] = "fairway"
    e._setup_slopes[("Josh", 2, "10.8 yards")] = (-4.2, "right", 3.2)
    # 3 s after the chip the lie box shows the green it landed on; the setup read the fringe-side fairway.
    hud = Hud(player_text="Josh 2nd (-1) Shot 2 10.8 YDS", shot_number=2, to_pin="10.8 yards", lie="green")
    e._use_setup_lie(hud)
    assert hud.lie == "fairway"
    assert (hud.slope_updown, hud.slope_side, hud.slope_side_degrees) == (-4.2, "right", 3.2)   # saved with the shot
    other = Hud(player_text="Sam 2nd Shot 2 8.3 YDS", shot_number=2, to_pin="8.3 yards", lie="green")
    e._use_setup_lie(other)
    assert other.lie == "green"   # no setup read for this stroke: the impact read stands
    assert other.slope_updown is None


def test_a_shot_with_no_number_on_screen_takes_the_stroke_gspro_logged_at_impact(tmp_path, monkeypatch):
    from types import SimpleNamespace

    e = _mini_engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    monkeypatch.setattr(e, "_gspro_idx", lambda player: 0 if player == "Kroll" else None)
    snap = (None, {0: 0}) + (None,) * 4 + ({0: 4, 1: 1},)
    e.hole_number = 1
    # A quick chip: the player box hidden at impact and its setup not yet read.
    hud = Hud()
    e._number_from_log(hud, "Kroll", snap)
    assert hud.shot_number == 4
    # At the next tee the log still has hole 1 (it moves on once the tee shot is logged): its count isn't this hole's.
    e.hole_number = 2
    tee = Hud()
    e._number_from_log(tee, "Kroll", snap)
    assert tee.shot_number is None
    e.hole_number = 1
    unknown = Hud()
    e._number_from_log(unknown, None, snap)
    assert unknown.shot_number is None
    e.round = SimpleNamespace(format="scramble", no_scramble=False)   # the HUD counts the team's strokes
    team = Hud()
    e._number_from_log(team, "Kroll", snap)
    assert team.shot_number is None
    e.round = None
    e.gspro.hole_scores[(0, 0)] = 3   # the log scored hole 1: its count is that hole's, not the next tee's
    done = Hud()
    e._number_from_log(done, "Kroll", snap)
    assert done.shot_number is None


def test_a_misread_shot_1_given_gspros_round_files_lie_keeps_the_logs_for_a_rejected_match(tmp_path, monkeypatch):
    e = _mini_engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    monkeypatch.setattr(e, "_gspro_idx", lambda player: 0)
    monkeypatch.setattr(e, "_file_rest_lie", lambda player, n: "sand")
    snap = (None, {0: 1}) + (None,) * 4 + ({0: 3},) + (None, 0, (None, None))
    e.hole_number = 2
    hud = Hud(shot_number=1, to_pin="19.6 yards", lie="tee")
    shot_one = e._misread_shot_one(hud, "Dan", snap, {0: "fairway"}, "Hole 2, par 4, 361 yards")
    assert (hud.shot_number, hud.lie) == (3, "sand")
    assert e._unfiled_setup(hud, hud, shot_one).lie == "fairway"


def test_an_impact_read_of_shot_1_away_from_the_tee_takes_the_stroke_gspro_logged(tmp_path, monkeypatch):
    from types import SimpleNamespace

    # Sand Valley 2nd, 11-11: Dan's third, a lob wedge from 19.6 yards, read "1" off the HUD's strip and
    # was recorded off the tee (a phantom penalty on the card) and called "for eagle".
    e = _mini_engine(tmp_path)
    e.cfg.source.gspro_log_truth = True
    monkeypatch.setattr(e, "_gspro_idx", lambda player: 0)
    e.gspro.lie_by[0] = "green"   # live: the log has moved on to where this shot finished
    lies0 = {0: "fairway"}
    snap = (None, {0: 1}) + (None,) * 4 + ({0: 3},) + (None, 0, (None, None))
    e.hole_number = 2
    label = "Hole 2, par 4, 361 yards"
    hud = Hud(shot_number=1, to_pin="19.6 yards", lie="tee")
    e._misread_shot_one(hud, "Dan", snap, lies0, label)
    assert (hud.shot_number, hud.lie) == (3, "fairway")
    # A real tee shot (the hole's length) stands, and so does one whose distance wasn't read.
    for to_pin in ("358.0 yards", None):
        tee = Hud(shot_number=1, to_pin=to_pin, lie="tee")
        e._misread_shot_one(tee, "Dan", snap, lies0, label)
        assert tee.shot_number == 1
    # At the next tee the log still counts the hole before: no count to take.
    e.hole_number = 3
    gone = Hud(shot_number=1, to_pin="19.6 yards")
    e._misread_shot_one(gone, "Dan", snap, lies0, "Hole 3, par 3, 150 yards")
    assert gone.shot_number == 1
    # A scramble counts from the team's pick as it stood at impact, not the live one (which can have
    # moved on to the next pick by the time the impact is read).
    e.hole_number = 2
    e.round = SimpleNamespace(format="scramble", no_scramble=False)
    e.gspro.pick, e.gspro._pick_stroke = (1, 1), 3
    e.gspro.teammates.add(frozenset((0, 1)))
    team = Hud(shot_number=1, to_pin="26.4 yards", lie="tee")
    e._misread_shot_one(team, "Dan", snap[:9] + (((1, 1), 2),), lies0, label)
    assert (team.shot_number, team.lie) == (3, "fairway")
    rival = Hud(shot_number=1, to_pin="26.4 yards")   # the last pick was another team's
    e._misread_shot_one(rival, "Dan", snap[:9] + (((2, 1), 4),), lies0, label)
    assert rival.shot_number == 1
    unpicked = Hud(shot_number=1, to_pin="26.4 yards")   # no pick on this hole at impact
    e._misread_shot_one(unpicked, "Dan", snap, lies0, label)
    assert unpicked.shot_number == 1
    # Steve at Brasstown's 17th: its banner's length unread, the booth was still on 16, but GSPro had
    # scored 16 (its count there, "stroke 5", wasn't this one). The HUD's 1 at the 17th tee stands.
    e.round = None
    e.gspro.hole_scores[(0, 1)] = 4
    next_tee = Hud(shot_number=1, to_pin="96.8 metres", lie="tee")
    e._misread_shot_one(next_tee, "Dan", snap, lies0, label)
    assert (next_tee.shot_number, next_tee.lie) == (1, "tee")
    # As it stood at impact: a stroke scored by the time its slow HUD read is done was still on the hole.
    finishing = Hud(shot_number=1, to_pin="19.6 yards", lie="tee")
    e._misread_shot_one(finishing, "Dan", snap + (frozenset(),), lies0, label)
    assert finishing.shot_number == 3
    next_tee = Hud(shot_number=1, to_pin="96.8 metres", lie="tee")
    e._misread_shot_one(next_tee, "Dan", snap + (frozenset({(0, 1)}),), lies0, label)
    assert next_tee.shot_number == 1
    e.gspro.hole_scores.clear()
    e.gspro.hole_scores[(1, 1)] = 4   # a scramble's hole, scored on one teammate: finished for the team
    e.gspro.teammates.add(frozenset((0, 2)))   # (the log links 1 to 2 only through 0)
    assert e._impact_state()[0][10] == {(0, 1), (1, 1), (2, 1)}
    e.round = SimpleNamespace(format="shamble", no_scramble=True)   # a shared drive, then their own balls
    assert e._impact_state()[0][10] == {(1, 1)}


def test_the_hud_buffer_reads_the_newest_address_frame_that_shows_the_player_box(monkeypatch):
    from PIL import Image

    from commentator.config import ScreenConfig
    from commentator.screen import HudBuffer, Screen

    s = Screen(ScreenConfig())
    buf = HudBuffer(s, seconds=8.0)
    box = {k: Image.new("RGB", (4, 4)) for k in ("old", "addr", "sky", "after")}
    reads = {id(box["old"]): Hud(player_text="Heiser Shot 3", shot_number=3),
             id(box["addr"]): Hud(player_text="Stefanski Shot 4", shot_number=4), id(box["sky"]): Hud(),
             id(box["after"]): Hud(player_text="Heiser Shot 4", shot_number=4)}

    def read_hud(parts, image=None, crops=None, other_side=True):
        assert not other_side and set(parts) <= set(crops)   # never a live grab
        if parts == ["player_box"]:
            return reads[id(crops["player_box"])]
        return Hud(club="PW", lie="rough")

    monkeypatch.setattr(s, "read_hud", read_hud)
    for t, k in ((1.0, "old"), (5.0, "addr"), (5.4, "sky"), (6.5, "after")):
        buf.add(t, {"player_box": box[k], "club": box[k]})
    # Struck at 6.0, with the box hidden from 5.4: the address frame before it, not the next player's after.
    hud = s.read_buffered(buf.before(6.0, since=2.0))
    assert (hud.player_text, hud.shot_number, hud.club, hud.lie) == ("Stefanski Shot 4", 4, "PW", "rough")
    assert s.read_buffered(buf.before(6.0, since=5.0)) is None   # frames from the last shot's don't count
    # Two seconds of flight view (the name cell blank) before the shot arrived: skipped without OCR,
    # back to the address frame; a name that's nobody's doesn't stop the search either.
    text, blank = Image.new("L", (96, 12), 0), Image.new("RGB", (96, 12), (120, 160, 220))
    text.paste(255, (10, 3, 80, 9))
    named = {"player_box": box["addr"], "player_name": text.convert("RGB")}
    junk = Image.new("RGB", (4, 4))
    reads[id(junk)] = Hud(player_text="Gerth Shot 1", shot_number=1)
    hidden = [{"player_box": box["sky"], "player_name": blank} for _ in range(6)]
    hud = s.read_buffered([{"player_box": junk, "player_name": text.convert("RGB")}, *hidden, named],
                          accept=lambda h: not h.player_text.startswith("Gerth"), tries=2)
    assert hud.player_text == "Stefanski Shot 4"
    buf.add(13.6, {"player_box": box["sky"]})
    assert len(buf.before(13.6)) == 2   # older than 8 s: dropped


def test_the_hud_buffer_cuts_the_name_from_the_player_box_grab(monkeypatch):
    import sys
    from types import SimpleNamespace

    from PIL import Image

    from commentator.config import ScreenConfig
    from commentator.screen import HudBuffer, Screen

    screen = Image.new("RGB", (1920, 1080), (40, 90, 40))
    screen.paste((200, 10, 10), (60, 30, 300, 50))   # something in the name cell
    grabs = []

    class Sct:
        monitors = [None, {"left": 0, "top": 0, "width": 1920, "height": 1080}]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def grab(self, box):
            grabs.append(box)
            img = screen.crop((box["left"], box["top"], box["left"] + box["width"], box["top"] + box["height"]))
            return SimpleNamespace(size=img.size, bgra=img.convert("RGBX").tobytes("raw", "BGRX"))

    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(mss=Sct))
    s = Screen(ScreenConfig(follow_window=False))
    crops = s.grab_boxes(HudBuffer.REGIONS)
    assert len(grabs) == 2 and set(crops) == {"player_box", "player_name", "club"}
    l, t, w, h = s.region("player_name").to_pixels(1920, 1080)
    assert crops["player_name"].tobytes() == screen.crop((l, t, l + w, t + h)).tobytes()


async def test_a_hidden_player_box_with_no_setup_read_takes_the_address_frame(tmp_path, monkeypatch):
    e = _mini_engine(tmp_path)
    addr = Hud(player_text="Stefanski 2nd (E) Shot 4 31.0 YDS", shot_number=4, to_pin="31.0 yards", club="SW",
               lie="rough")

    class Scr:
        def read_buffered(self, frames, accept, want_club=False):
            return addr if accept(addr) else None

    e._hud_buffer, e.screen, frames = object(), Scr(), [{"player_box": None}]
    monkeypatch.setattr(e, "_player", lambda text, hint=None: "Stefanski" if text and "Stefanski" in text else None)
    hud = Hud(player_text="诚")
    assert await e._fill_from_buffer(hud, frames)
    assert (hud.player_text, hud.shot_number, hud.to_pin, hud.club, hud.lie) == (
        addr.player_text, 4, "31.0 yards", "SW", "rough")
    # Named at impact without the club box: just the club, and only from the same player's frame.
    named = Hud(player_text="Stefanski 2nd (E) Shot 4 31.0 YDS", shot_number=4)
    assert not await e._fill_from_buffer(named, frames)
    assert named.club == "SW"
    other = Hud(player_text="Heiser Shot 2", shot_number=2)
    await e._fill_from_buffer(other, frames)
    assert other.club is None
    # Kept as the shot arrives: a shot waiting behind other work mustn't take the next player's frames,
    # and the frames before the last shot's arrival go with that one.
    from commentator.models import ShotEvent
    from commentator.screen import HudBuffer

    e._hud_buffer = buf = HudBuffer(None)
    for t in (99.0, 99.6, 100.4, 102.5):
        buf.add(t, {"t": t})
    first, second = ShotEvent(shot=Shot()), ShotEvent(shot=Shot())
    e._keep_buffer_frames(first, 100.0)
    e._keep_buffer_frames(second, 103.0)
    assert [f["t"] for f in first.buffer_frames] == [99.6, 99.0]
    assert [f["t"] for f in second.buffer_frames] == [102.5, 100.4]


def test_an_impact_read_that_missed_the_player_box_takes_the_setup_read(tmp_path):
    e = _mini_engine(tmp_path)
    setup = Hud(player_text="Stefanski 2nd (E) Shot 2 247.0 YDS", shot_number=2, to_pin="247.0 yards",
                score_to_par="E", lie="rough", elevation_yards=2.2)
    e.gspro.active_player = 1
    e._last_setup = (setup, e._shot_seq, 1, 100.0)
    got = e._setup_at_impact(101.0)
    # Monitor capture: GSPro hid the box for the flight before the impact read grabbed it.
    hud = Hud()
    e._fill_from_setup(hud, got)
    assert (hud.player_text, hud.shot_number, hud.to_pin, hud.lie, hud.elevation_yards) == (
        setup.player_text, 2, "247.0 yards", "rough", 2.2)
    read = Hud(player_text="Heiser 3rd Shot 3 120 YDS", shot_number=3)
    e._fill_from_setup(read, got)
    assert read.player_text.startswith("Heiser")   # the impact read named someone: it stands
    # OCR of the flight's backdrop, not a player box: no shot number, so the setup read stands in.
    junk = Hud(player_text="诚")
    assert e._fill_from_setup(junk, got)
    assert (junk.player_text, junk.shot_number) == (setup.player_text, 2)
    # Not this stroke's setup: read after the swing, a ball struck since, or the log has someone else up.
    assert e._setup_at_impact(99.0) is None
    e.gspro.active_player = 0
    assert e._setup_at_impact(101.0) is None
    e.gspro.active_player = 1
    e._shot_seq += 1
    assert e._setup_at_impact(101.0) is None


def test_strategy_fact_is_offered_at_most_once_a_hole(tmp_path):
    from commentator.minimap import MinimapRead
    engine, _ = _setup_engine(tmp_path)
    engine.rng.random = lambda: 0.0
    read = MinimapRead(threshold=0.7, sides=True, seen={"water_ahead": 0.9})
    hud = Hud(to_pin="140 yards", lie="fairway")
    engine.state.current_hole = "Hole 3"
    assert engine._strategy_facts(read, hud)[0].startswith("Strategy: water short")
    assert engine._strategy_facts(read, hud) == []          # same hole: once is enough
    engine.state.current_hole = "Hole 4"
    engine.rng.random = lambda: 0.99
    assert engine._strategy_facts(read, hud) == []          # and not every hole
    assert engine._strategy_facts(None, hud) == []


def test_a_scramble_ball_that_was_not_picked_keeps_its_own_finish_and_lie(tmp_path):
    e = _mini_engine(tmp_path)
    r = _log_round(e)
    sid, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    e._pending_finish[0] = (sid, e._idx_snap(({0: 300.0}, {0: 0}, {}, {}, {}, 0, {}, {}), 0))
    e._last_row[0] = (sid, rec, 0, 0, 0)
    # The partner's ball was picked: this player's next shot is from the team ball, 125 m out.
    after = ({0: 125.0}, {0: 0}, {}, {}, {}, 0, {}, {0: 1})
    e._resolve_pending_finish(0, after)
    e._correct_last_finish(0, after, "green")
    row = e.store.db.execute("SELECT finish_yards, lie_after FROM shots WHERE id = ?", (sid,)).fetchone()
    assert tuple(row) == (None, "fairway") and rec.hud.lie == "fairway"


def _pick_file(e, *balls):
    """GSPro's round file with a scramble team's tee balls: (name, ball speed, EndingSurface, metres to
    the pin, penalty), each tied to its "Shot Fired" (7, 9, ...) by its launch numbers in the log."""
    from commentator import round_file
    entries = []
    for fire, (name, sp, surface, to_pin, penalty) in zip((7, 9, 11), balls):
        entries.append(_round_entry(1, sp, name=name, surfaces=(18, surface), to_pin=to_pin, sid=name))
        if penalty:
            entries.append(_round_entry(2, 0.0, name=name, result=3, sid=f"{name}-ob"))
        e.gspro._fire_info[fire] = {"player": None, "launch": {"sp": sp, "el": 12.0, "az": 0.5, "ts": 3000.0,
                                                               "sa": 2.0}}
    e._file_entries, e._file_tracks = entries, round_file.tracks(entries)


def test_gspros_round_file_gives_each_scramble_balls_finish_and_lie(tmp_path):
    from commentator.round import Round
    from commentator.sources.gspro_log import M_TO_YD

    # Bethpage, 11-07: GSPro logs where only the picked ball lies; its round file has both balls.
    e = _mini_engine(tmp_path)
    _pick_file(e, ("Ozzy", 150.0, 3, 294 / M_TO_YD, False), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, False))
    cards = e._file_pick_cards({0: 7, 1: 9})
    assert {i: (c.name, round(c.yards), c.lie) for i, c in cards.items()} == {
        0: ("Ozzy", 294, "deep rough"), 1: ("Kyle Martin", 24, "green")}
    _pick_file(e, ("Ozzy", 150.0, 5, 3.33 / M_TO_YD, False), ("Kyle Martin", 140.0, 5, 3.3 / M_TO_YD, False))
    near = e._file_pick_cards({0: 7, 1: 9})
    assert near[0].yards > near[1].yards   # 9'11.9" and 9'10.8" both round to 3.3 yd: the CTP is to the inch
    _pick_file(e, ("Ozzy", 150.0, 3, 294 / M_TO_YD, False), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, False))
    r = Round(league=e.league, gspro_players=["Ozzy", "Kyle Martin"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Ozzy", "Kyle Martin"])
    e.round = r
    ozzy, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    kyle, rec2 = _row(e, r, 8, 1, "tee", hole=0, seq=1)
    rec2.player = "Kyle Martin"
    e._pick_cards_due.append(({0: 7, 1: 9}, {0: "Ozzy", 1: "Kyle Martin"}, cards, time.monotonic()))
    e._apply_pick_cards()
    assert e._pick_cards_due   # Kyle's ball isn't recorded yet: kept
    e._fire_rows[9] = e._fire_rows.pop(8)
    seen = []
    e._pick_ctp = lambda balls: seen.append([(who, card.name) for _, who, card in balls])
    e._apply_pick_cards()
    assert e._pick_cards_due   # nor which ball was picked
    # ...but a CTP hole's tee shots are taken already, each ball its own player's.
    assert seen == [[("Ozzy", "Ozzy"), ("Kyle Martin", "Kyle Martin")]]
    rec.picked = rec2.picked = False
    e._apply_pick_cards()
    rows = {i: tuple(e.store.db.execute("SELECT round(finish_yards), lie_after FROM shots WHERE id = ?",
                                        (i,)).fetchone()) for i in (ozzy, kyle)}
    assert rows == {ozzy: (294.0, "deep rough"), kyle: (24.0, "green")} and not e._pick_cards_due
    # The ball the team played on keeps the lie it has (GSPro's log corrects it from the next stroke).
    e.store.set_lie_after(ozzy, "rough")
    rec.picked = True
    e._pick_cards_due.append(({0: 7, 1: 9}, {0: "Ozzy", 1: "Kyle Martin"}, cards, time.monotonic()))
    e._apply_pick_cards()
    assert e.store.finish_of(ozzy)[0] == "rough" and e.store.finish_of(kyle)[0] == "green"
    # Unless the lie it has is "tee", the stale read of where it was hit from (Corey's opening drive at
    # Bethpage, 11-11).
    e.store.set_lie_after(ozzy, "tee")
    e._pick_cards_due.append(({0: 7, 1: 9}, {0: "Ozzy", 1: "Kyle Martin"}, cards, time.monotonic()))
    e._apply_pick_cards()
    assert e.store.finish_of(ozzy)[0] == "deep rough"
    # Both balls out of bounds (Dan and Derek's 5th, 11-15: played again from the tee): not where
    # either finished. (Another hole: the picks written above are done with.)
    e._pick_cards_kept.clear()
    _pick_file(e, ("Ozzy", 150.0, 1, 100.0, True), ("Kyle Martin", 140.0, 1, 90.0, True))
    cards = e._file_pick_cards({0: 7, 1: 9})
    assert [c.penalty for c in cards.values()] == [True, True]
    before = {i: e.store.db.execute("SELECT finish_yards, lie_after FROM shots WHERE id = ?", (i,)).fetchone()[:]
              for i in (ozzy, kyle)}
    rec.picked, rec2.picked = True, False
    e._pick_cards_due.append(({0: 7, 1: 9}, {0: "Ozzy", 1: "Kyle Martin"}, cards, time.monotonic()))
    e._apply_pick_cards()
    assert {i: e.store.db.execute("SELECT finish_yards, lie_after FROM shots WHERE id = ?", (i,)).fetchone()[:]
            for i in (ozzy, kyle)} == before


def test_a_pick_takes_a_ball_gspros_round_file_writes_late_and_its_ctp_goes_to_the_files_player(tmp_path):
    from commentator.round import Round
    from commentator.sources.gspro_log import M_TO_YD

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Ozzy", "Kyle Martin"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Ozzy", "Kyle Martin"])
    e.round = r
    ozzy, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    kyle, rec2 = _row(e, r, 9, 1, "tee", hole=0, seq=1)
    rec2.player, rec.picked, rec2.picked = "Kyle Martin", True, False
    _pick_file(e, ("Ozzy", 150.0, 3, 294 / M_TO_YD, False))   # Kyle's ball isn't in the file yet
    cards = e._file_pick_cards({0: 7, 1: 9})
    seen = []
    e._pick_ctp = lambda balls: seen.append([(who, card.name) for _, who, card in balls])
    # The log's name for slot 1 is the screen's misread; the file has the ball under Kyle Martin.
    e._pick_cards_due.append(({0: 7, 1: 9}, {0: "Ozzy", 1: "Kyle"}, cards, time.monotonic()))
    e._apply_pick_cards()
    assert e._pick_cards_due   # kept for Kyle's ball
    _pick_file(e, ("Ozzy", 150.0, 3, 294 / M_TO_YD, False), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, False))
    e._apply_pick_cards()
    assert not e._pick_cards_due
    assert e.store.finish_of(kyle)[0] == "green"
    assert seen[-1] == [("Ozzy", "Ozzy"), ("Kyle Martin", "Kyle Martin")]


def test_a_pick_ball_gspro_copied_at_the_hole_end_is_still_its_stroke(tmp_path):
    from commentator import round_file
    from commentator.sources.gspro_log import M_TO_YD

    e = _mini_engine(tmp_path)
    _pick_file(e, ("Ozzy", 150.0, 5, 3 / M_TO_YD, False), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, False))
    copy = {**e._file_entries[0], "ShotID": "Ozzy-copy", "HoleResult": round_file.HOLED_COPY}
    e._file_entries = [e._file_entries[0], copy, *e._file_entries[1:]]   # (written right after the stroke)
    e._file_tracks = round_file.tracks(e._file_entries)
    assert set(e._file_pick_cards({0: 7, 1: 9})) == {0, 1}


def test_a_pick_ball_gspro_writes_a_penalty_for_later_loses_its_finish_and_ctp_mark(tmp_path):
    from commentator.round import Round
    from commentator.sources.gspro_log import M_TO_YD

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Ozzy", "Kyle Martin"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Ozzy", "Kyle Martin"])
    r.format, r.ctp_holes, r.start_hole, r.start_hole_assumed = "scramble", [1], 1, False
    e.round = r
    ozzy, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    kyle, rec2 = _row(e, r, 9, 1, "tee", hole=0, seq=1)
    rec.shot_id, rec2.shot_id, rec2.player = ozzy, kyle, "Kyle Martin"
    _pick_file(e, ("Ozzy", 150.0, 5, 3 / M_TO_YD, False), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, False))
    e._pick_cards_due.append(({0: 7, 1: 9}, {0: "Ozzy", 1: "Kyle Martin"}, e._file_pick_cards({0: 7, 1: 9}),
                              time.monotonic()))
    e._apply_pick_cards()
    assert r.ctp_picks[1]["Ozzy"][0] is not None
    _pick_file(e, ("Ozzy", 150.0, 5, 3 / M_TO_YD, True), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, False))
    rec.picked, rec2.picked = False, False   # (neither: the team took a third ball)
    e._apply_pick_cards()
    assert r.ctp_picks[1]["Ozzy"][0] is None and not e._pick_cards_due
    assert e.store.finish_of(kyle)[0] == "green"
    assert e.store.db.execute("SELECT finish_yards FROM shots WHERE id = ?", (ozzy,)).fetchone()[0] is None
    # Kyle's penalty read only after the pick was written: its finish and mark are taken back.
    assert r.ctp_picks[1]["Kyle Martin"][0] is not None
    assert e.store.db.execute("SELECT finish_yards FROM shots WHERE id = ?", (kyle,)).fetchone()[0] is not None
    _pick_file(e, ("Ozzy", 150.0, 5, 3 / M_TO_YD, True), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, True))
    # (read only after a minute's pause in play: the file has a last look before the pick is let go)
    e._pick_cards_kept[:] = [(b, c, time.monotonic() - 61, f) for b, c, _, f in e._pick_cards_kept]
    e._apply_log_corrections()
    assert r.ctp_picks[1]["Kyle Martin"][0] is None and not e._pick_cards_kept
    assert e.store.finish_of(kyle)[0] == "fairway"   # nor the lie the pick gave it
    assert e.store.db.execute("SELECT finish_yards FROM shots WHERE id = ?", (kyle,)).fetchone()[0] is None


async def test_the_pick_watch_takes_each_ball_from_gspros_round_file_with_no_screen_read(tmp_path):
    from commentator.sources.gspro_log import M_TO_YD

    e = _mini_engine(tmp_path)
    e.screen = None   # nothing read off the screen
    e._apply_pick_cards = lambda: None
    _pick_file(e, ("Ozzy", 150.0, 3, 294 / M_TO_YD, False))   # Kyle's ball isn't written yet
    watch = asyncio.create_task(e._watch_picks())
    await asyncio.sleep(0)   # (it starts from the picks already shown)
    try:
        g = e.gspro
        g.pick_balls, g.pick_screen_up, g.pick_screens = {0: 7, 1: 9}, True, g.pick_screens + 1
        await asyncio.sleep(0.4)
        assert not e._pick_cards_due   # waiting on the file for every ball
        _pick_file(e, ("Ozzy", 150.0, 3, 294 / M_TO_YD, False), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, False))
        await asyncio.sleep(0.4)
    finally:
        watch.cancel()
    (balls, _, cards, _), = e._pick_cards_due
    assert balls == {0: 7, 1: 9} and {i: c.lie for i, c in cards.items()} == {0: "deep rough", 1: "green"}


def test_gspro_revealing_a_scramble_makes_the_round_one(tmp_path):
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Pat", "Sam"])
    e.round = r
    sid, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    rec.shot_id = sid
    e.gspro.teammates.add(frozenset((0, 1)))
    e.gspro.pick, e.gspro.current_hole = (1, 0), 0
    e._fire_rows[1] = (sid, rec, 0, 0)
    e.gspro._fire_info[1] = {"player": 0, "picked": False}
    e._apply_log_corrections()
    assert r.format == "scramble" and [s.gspro for s in r.sides] == [["Pat", "Sam"]]
    assert e.store.db.execute("SELECT picked FROM shots WHERE id = ?", (sid,)).fetchone()[0] == 0
    assert not r.anonymous_players()
    assert tuple(e.store.db.execute("SELECT fmt, shared_ball FROM shots WHERE id = ?", (sid,)).fetchone()) == ("scramble", 1)
    assert any("Sam's ball" in f for f in e._format_facts())


def test_a_scramble_pair_found_later_gets_its_earlier_shots_relabelled(tmp_path):
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Pat", "Sam", "Cal", "Dee"], course="X", scheduled_format=None,
              holes=9, is_league=False, slot_names=["Pat", "Sam", "Cal", "Dee"])
    e.round = r
    sid, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    rec.shot_id, rec.player = sid, "Cal"
    gimme = e.store.record_gimme(sid)
    e.gspro.teammates.add(frozenset((0, 1)))
    e._sync_scramble()
    assert r.player_format("Cal") is None   # alone until GSPro ties Cal to Dee
    e.gspro.teammates.add(frozenset((2, 3)))
    e._sync_scramble()
    assert tuple(e.store.db.execute("SELECT fmt, shared_ball FROM shots WHERE id = ?", (sid,)).fetchone()) == ("scramble", 1)
    assert e.store.db.execute("SELECT fmt FROM shots WHERE id = ?", (gimme,)).fetchone()[0] == "scramble"
    # GSPro re-pairing leaves Dee alone: her earlier shots are her own again.
    e.gspro.teammates.clear()
    e.gspro.teammates.update({frozenset((0, 1)), frozenset((0, 2))})
    rec.player = "Dee"
    e._sync_scramble()
    assert r.player_format("Dee") is None
    assert tuple(e.store.db.execute("SELECT fmt, shared_ball FROM shots WHERE id = ?", (sid,)).fetchone()) == (None, 0)
    assert e.store.db.execute("SELECT fmt FROM shots WHERE id = ?", (gimme,)).fetchone()[0] is None


def test_the_scramble_pick_fact_names_the_stroke_it_came_from(tmp_path):
    # A reaction to the last hitter's stroke 2 once read "the team picked Sam's ball" (stroke 1's
    # pick) as stroke 2's, and the booth announced a choice GSPro hadn't made.
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    e.round = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format="scramble",
                    holes=9, is_league=False, slot_names=["Pat", "Sam"])
    g = e.gspro
    g.pick, g._pick_stroke, g.current_hole = (1, 0), 1, 0
    assert e._pick_facts(2, setup=True) == ["Stroke 2 is played from Sam's ball, the team's pick from stroke 1."]
    assert e._pick_facts(3, setup=True) == []   # a stale pick is no setup fact
    assert e._pick_facts(1) == ["The team picked Sam's ball from the stroke-1 shots; stroke 2 is played from there."]
    late = e._pick_facts(2)
    assert "Stroke 2 was played from Sam's ball" in late[0] and "don't say or guess" in late[1]
    # Off the next tee the log still holds the last hole's pick (stroke 3): Duke said "They've picked
    # Josh's ball" with Corey still to hit.
    g._pick_stroke = 3
    assert len(e._pick_facts(1)) == 1 and "don't say or guess" in e._pick_facts(1)[0]
    g.pick = None
    assert len(e._pick_facts(1)) == 1 and "don't say or guess" in e._pick_facts(1)[0]
    assert e._pick_facts(1, setup=True) == []


def test_a_scramble_stroke_isnt_set_up_while_a_partner_has_the_last_still_to_play(tmp_path):
    # Bethpage, 11-11: GSPro flashed Josh's next ball (26 yards, deep rough) before Corey teed off, and
    # the booth set it up: "Josh has a demanding recovery from the deep rough".
    from commentator.round import Round
    from commentator.state import ShotRecord
    e = _mini_engine(tmp_path)
    r = e.round = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format="scramble",
                        holes=9, is_league=False, slot_names=["Pat", "Sam"])
    r.play_scramble([["Pat", "Sam"]])

    def hit(who, n):
        e.state.shots.append(ShotRecord(player=who, shot=None, hole="h", hud=None, tags=[], round_id=r.id,
                                        hole_seq=r.seq, shot_number=n))
    hit("Pat", 1)
    assert e._partner_to_play("Pat", 2) == "Sam"
    assert e._partner_to_play("Sam", 2) is None    # Sam's own stroke 1 isn't in: no grounds
    assert e._partner_to_play("Pat", 1) is None
    hit("Sam", 1)
    assert e._partner_to_play("Pat", 2) is None
    # Partners on one GSPro profile: their turns can't be told apart, so nobody's held up.
    r.sides[0].gspro = ["Pat"]
    assert e._partner_to_play("Pat", 3) is None


def test_the_hole_recap_counts_strokes_not_swings(tmp_path):
    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.state import SessionState, ShotRecord
    st = SessionState()
    def rec(player, n, carry, game=None, picked=None, mulligan=False):
        r = ShotRecord(player, Shot(club="9I", carry=carry), "8", Hud(lie="green"), [], shot_number=n,
                       carry_game=game, picked=picked)
        r.mulligan = mulligan
        st.record_shot(r)
    rec("Derek", 1, 114.6, 131.9, picked=False, mulligan=True)
    rec("Derek", 1, 114.6, 131.9, picked=True)
    rec("Dan", 1, 114.6, 128.0, picked=False)
    recap = st.hole_recap("8")
    assert len(recap) == 2 and "carried 132" in recap[0] and "stroke 1" in recap[0]
    assert "played on from this ball" in recap[0] and "not used" in recap[1]


def test_a_shamble_stores_no_scramble_picks(tmp_path):
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Pat", "Sam"])
    r.no_scramble = True   # the setup screen said shamble: partners play their own balls after the drive
    e.round = r
    sid, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    e.gspro.teammates.add(frozenset((0, 1)))
    e._fire_rows[1] = (sid, rec, 0, 0)
    e.gspro._fire_info[1] = {"player": 0, "picked": False}
    e._apply_log_corrections()
    assert e.store.db.execute("SELECT picked FROM shots WHERE id = ?", (sid,)).fetchone()[0] is None
    # Nor once a scramble follows it.
    r2 = Round(league=e.league, gspro_players=["Pat", "Sam"], course="X", scheduled_format=None, holes=9,
               is_league=False, slot_names=["Pat", "Sam"])
    e.round = r2
    r2.play_scramble([["Pat", "Sam"]])
    e._apply_log_corrections()
    assert r2.format == "scramble" and r2.id != r.id
    assert e.store.db.execute("SELECT picked FROM shots WHERE id = ?", (sid,)).fetchone()[0] is None


def test_the_opener_and_closer_greet_for_the_time_of_day():
    from datetime import datetime

    from commentator.prompts import closer_prompt, opener_prompt

    _, morning = opener_prompt(facts=["Playing: Dan"], recent_lines=[], now=datetime(2026, 10, 20, 10, 39))
    assert "Tuesday morning, 10:39" in morning and "good morning" in morning
    _, evening = closer_prompt(facts=[], recent_lines=[], now=datetime(2026, 10, 20, 19, 5))
    assert "good evening" in evening and '"tonight"' in evening


def test_tile_boxes_locate_each_value_in_the_unscaled_crop():
    from commentator.hud import OcrItem
    from commentator.screen import _tile_boxes

    # OCR'd at 2x: TOTAL LENGTH's value "168.5" centred at (200, 300), 40 tall, 120 wide.
    items = [OcrItem(text="168.5", x=200, y=300, h=40, left=140),
             OcrItem(text="TOTAL LENGTH", x=200, y=350, h=20, left=120)]
    assert _tile_boxes(items, 2.0, 400, 800) == {"total length": (63, 134, 137, 166)}


def test_putt_calls_are_rationed_and_never_back_to_back(tmp_path):
    import random
    e = _mini_engine(tmp_path)
    e.rng = random.Random(7)
    e.current_par = 4
    birdie = Hud(player_text="Josh", shot_number=2, lie="green", to_pin="10 feet")
    bogey = Hud(player_text="Josh", shot_number=4, lie="green", to_pin="20 feet")
    calls = [bool(e._prediction_facts("Josh", True, birdie)) for _ in range(300)]
    assert not any(a and b for a, b in zip(calls, calls[1:]))       # never two putts in a row
    assert 0.3 < sum(calls) / len(calls) < 0.5                      # a 10-foot birdie look: often
    others = [bool(e._prediction_facts("Josh", True, bogey)) for _ in range(300)]
    assert 0.1 < sum(others) / len(others) < 0.3                    # a 20-foot bogey putt: seldom
    makes = set()
    for _ in range(300):
        if e._prediction_facts("Josh", True, birdie):
            makes.add(birdie._prediction[1])
    assert makes == {True, False}                                    # calls go both ways


async def test_a_model_call_cut_off_by_its_deadline_or_failing_is_still_timed(tmp_path, caplog):
    cfg = Config(log_dir=str(tmp_path))

    class SlowLLM(LLMClient):
        async def complete_json(self, system, user, schema, images=None):
            if "FAIL" in user:
                raise RuntimeError("boom")
            await asyncio.sleep(5)

    llm = SlowLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"),
                    source=ReplaySource("data/flight_test.jsonl", speed=1e6), live_llm=llm, segment_llm=llm,
                    speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0))
    with caplog.at_level("INFO", logger="commentator.engine"):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(engine._complete("flight", llm, "IN FLIGHT", []), timeout=0.05)
        with pytest.raises(RuntimeError):
            await engine._complete("shot", llm, "FAIL", [])
    assert re.search(r"flight call \(.+\): cancelled after 0\.\ds", caplog.text)
    assert re.search(r"shot call \(.+\): failed after 0\.\ds: boom", caplog.text)


async def test_the_closer_skips_prompt_caching_and_other_calls_keep_it(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    from commentator.llm.anthropic_client import AnthropicClient

    cfg = Config(log_dir=str(tmp_path))
    cfg.llm.live.model = "claude-opus-5-5"
    sent = []

    class Recorder(AnthropicClient):
        async def _create(self, params):
            sent.append(params["system"][0])
            return SimpleNamespace(stop_reason="end_turn", content=[], usage=SimpleNamespace(
                input_tokens=1, output_tokens=1))

    llm = Recorder(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None, live_llm=llm,
                    segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0))
    await engine._complete("closer", llm, "hi", [])
    await engine._complete("news", llm, "hi", [])
    assert "cache_control" not in sent[0] and "cache_control" in sent[1]


async def test_each_closer_prompt_is_kept_to_rerun_on_other_models(tmp_path):
    import json as _json

    from commentator.engine import CLOSER_PROMPTS

    cfg = Config(log_dir=str(tmp_path))
    llm = FakeLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None, live_llm=llm,
                    segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0))
    await engine._complete("closer", llm, "THE ROUND IS OVER.", [], system="league booth")
    await engine._complete("segment", llm, "a wrap", [])   # only the closer is kept
    rows = [_json.loads(l) for l in (tmp_path / CLOSER_PROMPTS).read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["system"] == "league booth" and "THE ROUND IS OVER." in rows[0]["user"]
    assert rows[0]["schema"] == engine.schema and rows[0]["model"] == llm.model and "text" in rows[0]


async def test_every_prompt_is_logged_with_its_system_prompt_written_once_a_day(tmp_path):
    import json as _json
    import os as _os

    stale = tmp_path / "prompts-2000-01-01.jsonl"
    stale.write_text("{}\n")
    _os.utime(stale, (0, 0))
    cfg = Config(log_dir=str(tmp_path))
    llm = FakeLLM(cfg.llm.live)
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None, live_llm=llm,
                    segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0))
    assert not stale.exists()   # a week's worth kept
    await engine._complete("reaction", llm, "FACTS: 15 yards to the pin", [b"png" * 10])
    await engine._complete("segment", llm, "a wrap", [])

    async def broken(*a, **k):
        raise RuntimeError("overloaded")
    llm.complete_json = broken
    with pytest.raises(RuntimeError):
        await engine._complete("plan", llm, "a plan", [])

    [log] = tmp_path.glob("prompts-*.jsonl")
    rows = [_json.loads(l) for l in log.read_text().splitlines()]
    assert [r["kind"] for r in rows] == ["reaction", "segment", "plan"]
    assert "15 yards to the pin" in rows[0]["user"] and rows[0]["images"] == [30] and "text" in rows[0]
    # The system prompt and schema are in full the first time, then referenced by their hash.
    assert rows[0]["system"] == engine.system and rows[0]["schema"] == engine.schema
    assert "system" not in rows[1] and rows[1]["system_sha"] == rows[0]["system_sha"]
    assert rows[2]["outcome"] == "failed" and rows[2]["error"] == "overloaded" and "text" not in rows[2]


async def test_a_tree_hit_is_called_in_flight_as_the_ball_reaches_it(tmp_path):
    from commentator.sources.gspro_log import parse_events

    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.tts.prevoice = False
    e = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
               live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=SpeechQueue(cfg, ConsoleTTS()),
               screen=None, rng=random.Random(0))
    aired = []
    e._prevoicing = lambda: False
    e.speech.say = lambda lines, **k: aired.append((time.monotonic(), lines[0].text, k.get("deadline")))
    shot = Shot(ball_speed=59.4, vla=32.5, total_spin=9533, spin_axis=2.2, carry=60.6, units="Yards")

    def fire(*lines):
        for line in (" * ------- Shot Fired! ------- *", *lines):
            for ev in parse_events(line):
                e.gspro.apply(ev)

    # A branch 0.5 s into the flight that cost a third of the ball's speed: called just before it.
    fire(" ** Leaves hitTime, 0.50 , HitCount 1, Penalty 34.9% , Accumulated penalty 34.9% ")
    e._shot_seq += 1
    impact = time.monotonic()
    await e._tree_flight_call(e.gspro.fires, impact, shot, e._shot_seq, "[t]")
    # Voiced as it plays (no prevoicing): sent a moment ahead of the hit, never to play 2 s past it.
    assert len(aired) == 1 and aired[0][1] in TREE_CALLS and aired[0][2] == pytest.approx(impact + 2.5)
    assert e._tree_called == e._shot_seq

    # Voiced ahead: played a beat before the ball reaches the branches.
    e._prevoicing = lambda: True
    e._air_exchange = lambda items, **_: aired.append((time.monotonic(), items[0][0].text, None))
    fire(" ** Leaves hitTime, 0.50 , HitCount 1, Penalty 34.9% , Accumulated penalty 34.9% ")
    e._shot_seq += 1
    impact = time.monotonic()
    await e._tree_flight_call(e.gspro.fires, impact, shot, e._shot_seq, "[t]")
    assert len(aired) == 2 and aired[1][0] - impact >= 0.29

    # Through the leaves at no cost: nothing to call (watched from near the end of its window).
    fire(" * Leaves pas thru at hit 1")
    e._shot_seq += 1
    await e._tree_flight_call(e.gspro.fires, time.monotonic() - TREE_CALL_WATCH_SECONDS + 0.2, shot,
                              e._shot_seq, "[t]")
    assert len(aired) == 2 and e._tree_called != e._shot_seq


async def test_a_tree_on_the_line_always_gets_its_setup_line(tmp_path, caplog):
    import logging
    from commentator.models import PreShotEvent

    cfg = Config(log_dir=str(tmp_path))
    cfg.tts.console_simulate_duration = False
    cfg.tts.prevoice = False
    cfg.commentary.preshot_rate = 0.0
    e = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None,
               live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=SpeechQueue(cfg, ConsoleTTS()),
               screen=None, rng=random.Random(0))

    async def raws():
        line = {"lines": [{"speaker": "pbp", "text": "Josh has a tree right in his way here."}]}
        return {"line": json.dumps(line)}, "Hole layout: a tree stands right on the line to the pin."

    def event(stymie):
        hud = Hud(player_text="Josh", shot_number=2, lie="rough", to_pin="151.8 yards")
        if stymie:
            hud._stymie = True
        return PreShotEvent(hud=hud, model_task=asyncio.ensure_future(raws()))

    with caplog.at_level(logging.INFO, logger="commentator.engine"):
        await e.handle_preshot(event(stymie=False))
        assert "Setup line skipped" in caplog.text
        await e.handle_preshot(event(stymie=True))
    assert [l.text for l in e.state.recent_lines] == ["Josh has a tree right in his way here."]


async def test_a_setup_line_that_wont_air_is_never_written(tmp_path):
    engine, _ = _setup_engine(tmp_path)
    engine.cfg.commentary.preshot_rate = 0.0
    hud = Hud(player_text="Toby 2nd (+1) Shot 2 150 YDS", shot_number=2, score_to_par="+1",
              to_pin="150 yards", lie="rough")
    raws, _ = await engine._preshot_model(hud, "Toby", [])
    assert "line" not in raws and raws.get("branches")   # branches still written for impact
    hud._stymie = True   # a tree on the line always gets its word, so its line is written
    raws, _ = await engine._preshot_model(hud, "Toby", [])
    assert raws.get("line")


async def test_an_opener_without_its_welcome_is_written_again(tmp_path):
    replies = [
        [{"speaker": "color", "text": "Just one name on the sheet, Nigel."},
         {"speaker": "pbp", "text": "Quite the pedigree."}],
        [{"speaker": "pbp", "text": "Good afternoon and welcome to Loudon, everyone."},
         {"speaker": "color", "text": "I'll be watching those irons, Duke style."},
         {"speaker": "color", "text": "One name on the sheet, Nigel."}],
    ]

    class SeqLLM(FakeLLM):
        async def complete_json(self, system, user, schema, images=None):
            self.prompts.append(user)
            return LLMResult(text=json.dumps({"lines": replies[len(self.prompts) - 1]}))

    e = _mini_engine(tmp_path)
    llm = SeqLLM(e.cfg.llm.live)
    lines = await e._compose("opener", llm, "THE ROUND IS ABOUT TO START.", "", [], mode="round")
    assert len(llm.prompts) == 2 and "welcoming everyone" in llm.prompts[1]
    assert [l.text for l in lines] == ["Good afternoon and welcome to Loudon, everyone.",
                                       "One name on the sheet, Nigel."]   # Duke naming himself is dropped


async def test_a_long_welcome_keeps_the_opener_and_it_runs_three_lines(tmp_path):
    # At the live 18-word cap a one-sentence 19-word welcome was dropped whole, so the opener failed
    # its welcome check and was paid for twice.
    welcome = ("Good evening, everyone, and welcome to Sheep Ranch for a nine-hole practice round, "
               "with Kathy and Dylan out together.")
    reply = [{"speaker": "pbp", "text": welcome},
             {"speaker": "color", "text": "A brand new pairing, Nigel."},
             {"speaker": "pbp", "text": "Dylan leads us off on the par-five first."},
             {"speaker": "color", "text": "I like his chances of setting the tone."}]

    class OneLLM(FakeLLM):
        async def complete_json(self, system, user, schema, images=None):
            self.prompts.append(user)
            return LLMResult(text=json.dumps({"lines": reply}))

    e = _mini_engine(tmp_path)
    llm = OneLLM(e.cfg.llm.live)
    lines = await e._compose("opener", llm, "THE ROUND IS ABOUT TO START.", "", [], mode="round",
                             max_words=e.cfg.commentary.opener_max_words)
    assert len(llm.prompts) == 1
    assert [line.text for line in lines] == [welcome, "A brand new pairing, Nigel.",
                                       "Dylan leads us off on the par-five first."]


def test_a_name_run_into_what_is_theirs_is_rejected(tmp_path):
    from commentator.models import Line
    from commentator.round import Side
    e = _mini_engine(tmp_path)

    class R:
        sides = [Side(key="Josh Merritt", label="Josh Merritt", players=["Josh Merritt"], gspro=["Josh"])]
        ended = False
        is_league = False

    e.round = R()
    facts = "Josh Merritt shot 42."
    good, problems = e._grounded([Line("pbp", "And that's Josh round in 42 at Loudon.")], facts, mode="round")
    assert not good and any("needs a possessive" in p for p in problems)
    good, _ = e._grounded([Line("pbp", "And that's Josh's round in 42 at Loudon.")], facts, mode="round")
    assert good
    good, _ = e._grounded([Line("pbp", "Watch Josh drive this one, with Josh putting well.")], facts, mode="round")
    assert good


_NICKNAMES = {"teams": [{"name": "Kyle and Mike", "players": [
    {"name": "Mike Osborne", "gspro_name": "Ozzy", "nickname": "Ozzy"}, {"name": "Kyle Martin"}]}],
    "nicknames": {"David": "Dave"}}


def test_a_nickname_takes_the_first_names_place_in_a_prompt():
    from commentator.league import OnAir

    league = League(_NICKNAMES)
    on_air = OnAir(league.nicknamed(), league.players + ["David"])
    assert on_air.spoken("Playing: Mike Osborne. Mike's drive; Mike “Ozzy” Osborne again; David holes it.") == \
        'Playing: Mike "Ozzy" Osborne. Ozzy\'s drive; Mike "Ozzy" Osborne again; Dave holes it.'
    assert on_air.slip("Mike finds it.") == ("Mike", "Ozzy")
    assert on_air.slip("Mike Osborne finds it.") == ("Mike", "Ozzy")
    assert on_air.slip("Mike “Ozzy” Osborne tees off, and Ozzy finds it.") is None
    # Another Mike playing, or someone who goes by Mike: only the full name is sure to be him.
    shared = OnAir(league.nicknamed(), league.players + ["Mike"])
    assert shared.spoken("Mike Osborne and Mike") == 'Mike "Ozzy" Osborne and Mike'
    assert shared.slip("Mike finds it.") is None
    # ...but only another Mike playing (or commentating): a rostered Mike at home doesn't share it,
    # though his full name is still his own.
    home = OnAir(league.nicknamed(), league.players + ["Mike Banester"], ["Mike Osborne", "Kyle Martin"])
    assert home.spoken("Mike's drive; Mike Banester watches.") == "Ozzy's drive; Mike Banester watches."
    assert home.slip("Mike finds it.") == ("Mike", "Ozzy")
    both = OnAir({"Mike Osborne": "Ozzy", "Michael Smith": "Mike"}, [])
    assert both.spoken("Michael Smith and Mike") == 'Michael "Mike" Smith and Mike'
    assert both.slip('Michael "Mike" Smith leads, and Mike knows it.') is None
    # A first name that's a word, or a commentator's name, is only the player capitalised and his own.
    will = OnAir({"Will Smith": "Smitty", "Nigel Ross": "Rossi"}, ["Nigel"])
    assert will.spoken("A good putt will leave Will a tap-in; Nigel calls it.") == \
        "A good putt will leave Smitty a tap-in; Nigel calls it."
    assert will.slip("This will drop.") is None
    # ...and at a sentence's start, as likely the verb: "Will this drop?"
    assert will.spoken("Will this drop? Over to Will.") == "Will this drop? Over to Smitty."
    assert will.slip("Will this drop?") is None and will.slip("Over to Will.") == ("Will", "Smitty")
    # The checks know players by name, so a nickname reads as the name to them.
    assert on_air.named('Ozzy\'s two back; Mike "Ozzy" Osborne. Dave too.') == \
        "Mike Osborne's two back; Mike Osborne. David too."
    assert both.named("Mike leads") == "Mike leads"
    scott = OnAir({"Scott Jones": "Scotty", "John Davis": "J.D."}, ["Dan Scott"])
    assert scott.spoken("Dan Scott and Scott") == "Dan Scott and Scotty"
    assert scott.slip("Dan Scott leads by two.") is None
    assert scott.named("J.D. is two ahead.") == "John Davis is two ahead."
    johnny = OnAir({"Scott Jones": "Scotty", "John Scott": "Johnny"}, [])
    assert johnny.slip('John "Johnny" Scott looks ready.') is None
    big = OnAir({"Mike Osborne": "Big Mike"}, [])
    assert big.spoken("Mike Osborne, Mike and Big Mike") == 'Mike "Big Mike" Osborne, Big Mike and Big Mike'
    assert big.slip("Big Mike looks ready.") is None and big.slip("Mike looks ready.") == ("Mike", "Big Mike")


def test_a_short_name_keeps_the_full_name_plain():
    from commentator.league import OnAir
    from commentator.prompts import system_prompt

    league = League({"teams": [{"name": "Cody and David", "players": [
        {"name": "Cody Plante"}, {"name": "David Hayes", "nickname": "Dave", "nickname_in_full": False}]},
        {"name": "Kyle and Mike", "players": [{"name": "Mike Osborne", "nickname": "Ozzy"}]}]})
    assert league.plain_full_names() == {"David Hayes"}
    on_air = OnAir(league.nicknamed(), league.players, plain=league.plain_full_names())
    assert on_air.spoken('David Hayes tees off; David’s drive; David "Dave" Hayes. Mike Osborne too.') == \
        'David Hayes tees off; Dave’s drive; David Hayes. Mike "Ozzy" Osborne too.'
    assert on_air.slip("David Hayes finds the fairway, and Dave is pleased.") is None
    assert on_air.slip("David finds it.") == ("David", "Dave")
    assert on_air.slip("Mike Osborne finds it.") == ("Mike", "Ozzy")
    assert on_air.slip('David "Dave" Hayes tees off.') == ('David "Dave" Hayes', "Dave")
    assert on_air.slip('Mike "Ozzy" Osborne tees off.') is None
    assert on_air.slip("Dave Hayes tees off.") == ("Dave Hayes", "Dave")
    assert on_air.slip("“Dave” Hayes tees off.") == ("“Dave” Hayes", "Dave")
    assert on_air.named("Dave is two back.") == "David Hayes is two back."
    hayes = OnAir({"David Hayes": "Dave", "James Hayward": "Hayes"}, [], plain={"David Hayes"})
    assert hayes.named("David Hayes leads; Hayes is next.") == "David Hayes leads; James Hayward is next."
    assert hayes.named("Dave leads; Hayes is next.") == "David Hayes leads; James Hayward is next."
    guest = OnAir({"David Hayes": "Dave"}, ["Dave Hayes"], plain={"David Hayes"})
    assert guest.slip(guest.spoken("Dave Hayes chips in.")) is None
    daves = OnAir({"David Hayes": "Dave", "David Brown": "Dave"}, [], plain={"David Hayes"})
    assert daves.slip(daves.spoken("David Brown tees off.")) is None
    assert 'David Hayes goes by Dave: say David Hayes or Dave' in system_prompt(Config(), league)
    assert "inside the full name" not in system_prompt(Config(), League(_NICKNAMES))


async def test_the_booth_is_prompted_with_a_nickname_and_held_to_it(tmp_path):
    from commentator.models import Line

    cfg = Config(log_dir=str(tmp_path))
    llm = FakeLLM(cfg.llm.live)
    e = Engine(cfg=cfg, league=League(_NICKNAMES), source=None, live_llm=llm, segment_llm=None,
               speech=None, screen=None)
    await e._complete("shot", llm, "Player: Mike Osborne. Mike's tee shot.", [])
    assert llm.prompts == ['Player: Mike "Ozzy" Osborne. Ozzy\'s tee shot.']
    good, problems = e._grounded([Line("pbp", "Mike looks ready for this one.")], "Tee shot.", mode="preshot")
    assert not good and any("go by Ozzy" in p for p in problems)
    good, _ = e._grounded([Line("pbp", "Ozzy looks ready for this one.")], "Tee shot.", mode="preshot")
    assert good
    standing = "Tee shot. On the card: Kyle Martin leads by 2 shots; Mike Osborne is 2 back."
    good, problems = e._grounded([Line("pbp", "Ozzy is two ahead here.")], standing, mode="preshot")
    assert not good and any("lead or deficit" in p for p in problems)
    # A pre-written line skips grounding, so it's held to the nickname on its own.
    assert e._build_reactions({"reaction_lines": {"holed": "Mike rolls it in.", "short": "Ozzy leaves it short."}},
                              True) == {"short": "Ozzy leaves it short."}

    class R:
        roster = {"Mike Jones": None, "Ozzy": "Mike Osborne"}
        ended = True

    # A guest who shares his first name, in the round a closer (ended) or an early opener (`about`) is about.
    assert e._on_air(about=R()).spoken("Mike Jones and Mike") == "Mike Jones and Mike"
    e.round = R()
    assert e._on_air().spoken("Mike Jones and Mike") == "Mike Jones and Mike"


def test_a_great_finish_asks_for_excitement_and_names_the_score_without_a_stock_phrase():
    from commentator.engine import _great_shot_fact

    gimme = _great_shot_fact(200.0, "finished inside the 4-foot gimme circle", strokes=3, par=4)
    assert gimme.startswith("From 200 yards out, the ball finished inside the 4-foot gimme circle, which makes a birdie.")
    assert "stuffed" not in gimme and "excitement" in gimme
    assert "which makes a hole in one" in _great_shot_fact(165.0, "went in the hole", strokes=1, par=3)
    assert "which makes an eagle" in _great_shot_fact(140.0, "went in the hole", strokes=2, par=4)
    # A close approach names no score (the next-putt fact does), and an unknown start drops the distance.
    assert _great_shot_fact(180.0, "finished 6 feet from the hole").startswith("From 180 yards out, the ball finished 6 feet from the hole. ")
    assert _great_shot_fact(None, "went in the hole", strokes=3, par=4).startswith("The ball went in the hole, which makes a birdie.")


def test_a_chip_to_the_gimme_is_scaled_by_its_lie_and_distance():
    from commentator.engine import _great_shot_fact
    from commentator.interest import short_game_gimme_level

    # Dan's lob wedge on Kiawah 15: 16 yards out of the deep rough to a conceded foot.
    assert short_game_gimme_level(16.0, "deep rough") == 8
    assert short_game_gimme_level(8.0, "bunker") == 7
    assert short_game_gimme_level(60.0, "fairway") == 7
    assert short_game_gimme_level(30.0, "bunker") == 9                 # stays below a hole-out
    assert short_game_gimme_level(6.0, "fringe") is None               # a tap-in chip isn't a moment
    assert short_game_gimme_level(6.0, "fairway") is None
    assert short_game_gimme_level(20.0, "green") is None
    fact = _great_shot_fact(16.0, "finished inside the 3-foot gimme circle", 4, 4, lie="deep rough", level=8)
    assert fact.startswith("From 16 yards out of the deep rough, the ball finished inside the 3-foot gimme "
                           "circle, which makes a par.")
    assert "Excitement 8 out of 10" in fact and "exceptional" not in fact
    assert "From 60 yards off the fairway," in _great_shot_fact(60.0, "x", lie="fairway", level=7)
    # Within a foot and a half it nearly dropped: one more, still below a chip-in.
    assert short_game_gimme_level(16.0, "deep rough", finish_feet=1.2) == 9
    assert short_game_gimme_level(16.0, "rough", finish_feet=3.7) == 7


def test_every_great_shot_has_its_own_excitement_level():
    from commentator.interest import approach_gimme_level, holed_out_level, stuffed_level

    assert holed_out_level(165.0, 1, 3, 100) == 10        # an ace
    assert holed_out_level(120.0, 3, 4, 100) == 10        # an approach holed
    assert holed_out_level(30.0, 3, 5, 100) == 10         # a chip in for eagle
    assert holed_out_level(30.0, 3, 4, 100) == 9          # a chip in for birdie
    assert (approach_gimme_level(120.0), approach_gimme_level(160.0)) == (8, 9)
    assert approach_gimme_level(120.0, finish_feet=0.8) == 9
    assert (stuffed_level(12.0), stuffed_level(5.1), stuffed_level(5.6)) == (6, 8, 6)   # as it is said


def test_a_booth_left_running_overnight_starts_the_morning_in_a_new_session(tmp_path):
    import time as _time

    from commentator.hud import Hud
    from commentator.models import Shot
    from commentator.store import Store

    s = Store(str(tmp_path / "s.db"))
    night = s.session_id
    s.record_shot(player="Dan", hole="Hole 1", shot=Shot(club="DR"), before=Hud(lie="tee", shot_number=1), after=Hud(),
                  tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
    last = s.db.execute("SELECT ts FROM shots").fetchone()[0]
    assert not s.roll_session_if_idle(now=last + 3600) and s.session_id == night   # a break, same night
    assert s.roll_session_if_idle(now=last + 10 * 3600) and s.session_id != night
    assert s.db.execute("SELECT date FROM sessions WHERE id = ?", (s.session_id,)).fetchone()[0] == \
        _time.strftime("%Y-%m-%d", _time.localtime(last + 10 * 3600))


def test_a_named_shot_looks_past_a_frame_whose_club_box_was_already_hidden(monkeypatch):
    """GSPro hid the club box at the swing while the player box still showed: the newest frame reads
    no club, so an older one of the same buffer gives it; without one, the newest still comes back."""
    from PIL import Image

    from commentator.config import ScreenConfig
    from commentator.screen import Screen

    s = Screen(ScreenConfig())
    swing, addr = Image.new("RGB", (4, 4)), Image.new("RGB", (4, 4))
    monkeypatch.setattr(s, "read_hud", lambda parts, crops=None, **kw: (
        Hud(player_text="Winker Shot 1", shot_number=1) if parts == ["player_box"]
        else Hud(club="DR" if crops["club"] is addr else None, lie="tee")))
    frames = [{"player_box": swing, "club": swing}, {"player_box": addr, "club": addr}]
    assert s.read_buffered(frames).club is None
    hud = s.read_buffered(frames, want_club=True)
    assert hud.club == "DR" and hud.crops is frames[1]
    assert s.read_buffered(frames[:1], want_club=True).crops is frames[0]


def test_late_tiles_on_a_file_owned_shot_still_count_as_read_for_health(tmp_path):
    # GSPro's round file set the shot's carry and total; the screen read them too at the next setup.
    # The shot keeps the file's, but the read happened: the checkup mustn't count those tiles missing.
    e = _mini_engine(tmp_path)
    e.cfg.health.enabled = True
    sid = e.store.record_shot(player="Dan", hole="Hole 1", shot=Shot(ball_speed=150.0), before=Hud(shot_number=1),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
    rec = ShotRecord("Dan", Shot(ball_speed=150.0), "Hole 1", Hud(), [], shot_id=sid)
    hc = e._hc
    hc.tiles_missing = {t: 1 for t in e.cfg.health.required_tiles}
    e._file_shot_ids[sid] = (True, True)
    late = {"carry (game)": "210.0", "carry (raw)": "205.0", "total length": "230.0", "offline (raw)": "4.0"}
    e._tiles_due[4] = (sid, rec, None, "yds", hc, set(hc.tiles_missing))   # (the follow missed them)
    e._late_tiles[4] = dict(late)
    e._apply_late_tiles(4)
    assert {"carry (game)", "total length"} <= hc.tiles_seen
    assert not any(hc.tiles_missing.values())
    assert "carry (game)" not in rec.hud.tiles and "total length" not in rec.hud.tiles   # the file's stand
    # Another shot's miss stays: this one's late read takes back only what its own follow missed.
    hc.tiles_missing["carry (game)"] = 1
    e._file_shot_ids[sid] = (True, True)
    e._tiles_due[5] = (sid, rec, None, "yds", hc, set())
    e._late_tiles[5] = {k: str(float(v) + 1) for k, v in late.items()}
    e._apply_late_tiles(5)
    assert hc.tiles_missing["carry (game)"] == 1
    e._tiles_due[6] = (sid, rec, None, "yards", hc, set())
    e._late_tiles[6] = {"carry (raw)": "207.0"}
    assert e._apply_late_tiles(6) == 207.0   # the CARRY (raw) for the shot's carry check


def test_a_blind_shot_named_from_gspros_round_file_goes_back_whole_when_the_match_is_taken_back(tmp_path):
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round = r
    seventeen = "Hole 17, par 3"
    sid = e.store.record_shot(player="unknown", hole=seventeen, shot=Shot(ball_speed=40.0), before=Hud(shot_number=1),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
    rec = ShotRecord("unknown", Shot(ball_speed=40.0), seventeen, Hud(), [], round_id=r.id, hole_seq=17,
                     shot_number=1, par=3, shot_id=sid)
    e.state.record_shot(rec)
    e.state.record_shot(ShotRecord("Al", Shot(ball_speed=90.0), "Hole 16, par 4", Hud(), [], round_id=r.id,
                                   hole_seq=16, shot_number=1, par=4, shot_id=None))
    e.store.db.execute("UPDATE shots SET player = 'Steve', hole = 'Hole 16', shot_number = 3 WHERE id = ?", (sid,))
    e._sync_file_names()
    assert (rec.player, rec.hole_seq, rec.shot_number, rec.par) == ("Steve", 16, 3, 4)
    e._fire_rows[5] = (sid, rec, 0, 16)   # the log agreed it was Steve's: his slot taken
    # Matched to another player's stroke in one pass (the first taken back): it follows.
    e.store.db.execute("UPDATE shots SET player = 'Al', hole = ?, shot_number = 2 WHERE id = ?", (seventeen, sid))
    e._sync_file_names()
    assert (rec.player, rec.hole, rec.hole_seq, rec.shot_number, rec.par) == ("Al", seventeen, 17, 2, 3)
    assert e._fire_rows[5][2] is None and 5 in e._unnamed   # Steve's slot freed: the log's to agree again
    e.store.db.execute("UPDATE shots SET player = 'unknown', hole = ?, shot_number = 3 WHERE id = ?", (seventeen, sid))
    e._sync_file_names()   # (stroke 3: the screen's, put back by _unrefile as the pin was refused)
    assert (rec.player, rec.hole, rec.hole_seq, rec.shot_number, rec.par) == ("unknown", seventeen, 17, 3, 3)


def test_gspros_round_of_a_booth_round_comes_from_its_pins_and_a_refused_pin_is_forgotten(tmp_path):
    from commentator import round_file
    from commentator.round import Round
    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Steve"], course="Brasstown", scheduled_format=None,
              holes=18, start_hole=1, is_league=False)
    e.round = r
    sid = e.store.record_shot(player="Steve", hole="Hole 1", shot=Shot(ball_speed=150.0), before=Hud(shot_number=1),
                              after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None)
    rec = ShotRecord("Steve", Shot(ball_speed=150.0), "Hole 1", Hud(), [], shot_number=1, shot_id=sid)
    e.state.record_shot(rec)
    t = round_file.tracks([_round_entry(1, 150.0, name="Steve", hole=0)])[0]
    e.store.db.execute("UPDATE shots SET record_uuid = NULL WHERE id = ?", (sid,))
    e._pin_file_track(t, sid)   # struck before the round started: pinned with no round
    assert e._file_round_ids() == {}
    # No booth round yet: a stroke on a course the booth knows that isn't the one on screen isn't tied.
    e.store.record_shot(player="Al", hole="Hole 1", shot=Shot(ball_speed=90.0), before=Hud(shot_number=1),
                        after=Hud(), tags=[], carry_game_yards=None, total_yards=None, offline_yards=None,
                        course="Augusta National")
    e.current_course = "Brasstown"
    from dataclasses import replace as _re
    assert e._file_ours(t, None, "test") and not e._file_ours(_re(t, course_key="augusta_national_gsp"), None, "test")
    e.store.db.execute("UPDATE shots SET record_uuid = ? WHERE id = ?", (r.uuid, sid))   # the round adopted it
    assert e._file_round_ids() == {r.uuid: {7}}
    e._drop_refused_pins([t])   # the store never took it
    assert t.shot_id not in e._file_pins and e._file_round_ids() == {}


def test_a_club_gspros_round_file_corrects_after_the_live_follow_is_the_rounds_record_too(tmp_path):
    # The store corrected the screen's driver to GSPro's 3-wood after the live follow had ended: the
    # round's own record (its longest drive) goes by it, and by the screen's again if taken back.
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    rec.shot_id = sid
    e.store.db.execute("UPDATE shots SET club = '3W' WHERE id = ?", (sid,))
    e._sync_file_clubs()
    assert rec.shot.club == "3W" and not rec.shot.is_putt
    e.store.db.execute("UPDATE shots SET club = 'DR' WHERE id = ?", (sid,))
    e._sync_file_clubs()
    assert rec.shot.club == "DR"
    e.store.db.execute("UPDATE shots SET club = NULL WHERE id = ?", (sid,))   # one the screen never read
    e._sync_file_clubs()
    assert rec.shot.club is None


def test_where_gspros_round_file_has_a_drive_rest_is_the_rounds_fairway_and_drive(tmp_path):
    # The screen read the drive in the rough at 250; GSPro's round file has it in the fairway at 283:
    # the round's fairways and longest drive go by the file, not the screen.
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    rec.shot_id, rec.hud = sid, Hud(lie="rough", tiles={"total length": "250.0"})
    rec.to_pin_before = "400 yards"
    _, second = _row(e, r, 8, 2, "fairway", hole=0, seq=1)
    second.hud = Hud(lie="green")
    assert r.player_stats("Paul", e.state.shots).fir == (0, 1)
    e.store.db.execute("UPDATE shots SET lie_after = 'fairway', total_yards = 283.0, total_from_log = 2 WHERE id = ?",
                       (sid,))
    e._sync_file_clubs()
    side = r.sides[0]
    assert r.player_stats("Paul", e.state.shots).fir == (1, 1)
    assert r.side_stats(side, e.state.shots).longest_drive == 283.0
    assert rec.hud.lie == "rough"   # what the booth called stays, for its finish corrections
    # Followed live, the HUD is the file's own read; a penalty since takes it back in the store, and the
    # HUD's copy of it doesn't count: the ball has no rest, and the penalty stroke makes the next one 3rd.
    rec.hud = Hud(lie="fairway", tiles={"total length": "283.0"})
    e.store.db.execute("UPDATE shots SET lie_after = NULL, total_yards = NULL, total_from_log = 0 WHERE id = ?",
                       (sid,))
    second.shot_number = 3
    e._sync_file_clubs()
    assert r.player_stats("Paul", e.state.shots).fir == (0, 1)
    assert r.side_stats(side, e.state.shots).longest_drive != 283.0


def test_a_drive_gspros_round_file_corrects_after_the_round_is_recorded_corrects_its_stored_fairways(tmp_path):
    # The round ended with the drive read in the rough; the file has it in the fairway only afterwards.
    from commentator.round import Round
    from commentator.hud import Scorecard

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=1, is_league=False)
    r.apply_scorecard(Scorecard(holes=[1], par={1: 4}, index={1: 1}, scores={"PAUL": {1: 4}, "SCORECARD": {}}))
    e.round = r
    e.store.begin_round(r.uuid, course="X", players={"Paul": None})
    drive = None
    for n, (before, after, to_pin, putt) in enumerate((("tee", "rough", "400 yards", False),
                                                       ("rough", "green", "150 yards", False),
                                                       ("green", "green", "20 feet", True),
                                                       ("green", None, "3 feet", True)), 1):
        shot = Shot(ball_speed=150, club="PT" if putt else "DR")
        sid = e.store.record_shot(player="Paul", hole="Hole 1, par 4, 400 yards", shot=shot,
                                  before=Hud(lie=before, shot_number=n, to_pin=to_pin), after=Hud(lie=after), tags=[],
                                  carry_game_yards=None, total_yards=None, offline_yards=None, record=r.uuid,
                                  outcome="holed" if n == 4 else None)
        rec = ShotRecord("Paul", shot, "Hole 1", Hud(lie=after, to_pin=to_pin), [], round_id=r.id, hole_seq=1,
                         par=4, lie_before=before, shot_number=n, to_pin_before=to_pin)
        rec.shot_id = sid
        e.state.record_shot(rec)
        drive = drive or sid
    e._record_round_stats(r, "test")
    r.ended = True
    fir = "SELECT fir_hit, fir_tries FROM {} WHERE round_uuid = ?"
    assert [tuple(e.store.db.execute(fir.format(t), (r.uuid,)).fetchone()) for t in ("rounds", "player_rounds")] \
        == [(0, 1), (0, 1)]
    e.store.db.execute("UPDATE shots SET lie_after = 'fairway' WHERE id = ?", (drive,))
    e.store.db.execute("UPDATE shots SET lie_before = 'fairway' WHERE shot_number = 2")
    e._refresh_recorded_stats()
    assert [tuple(e.store.db.execute(fir.format(t), (r.uuid,)).fetchone()) for t in ("rounds", "player_rounds")] \
        == [(1, 1), (1, 1)]


def test_a_pick_ball_a_finish_was_known_for_keeps_it_through_a_late_penalty_and_a_near_cup_ball_isnt_holed(tmp_path):
    from commentator.round import Round
    from commentator.sources.gspro_log import M_TO_YD

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Ozzy", "Kyle Martin"], course="X", scheduled_format=None, holes=9,
              is_league=False, slot_names=["Ozzy", "Kyle Martin"])
    e.round = r
    ozzy, rec = _row(e, r, 7, 1, "tee", hole=0, seq=1)
    kyle, rec2 = _row(e, r, 9, 1, "tee", hole=0, seq=1)
    rec.shot_id, rec2.shot_id, rec2.player, rec.picked, rec2.picked = ozzy, kyle, "Kyle Martin", True, False
    e.store.db.execute("UPDATE shots SET finish_yards = 24.0 WHERE id = ?", (kyle,))   # known already
    _pick_file(e, ("Ozzy", 150.0, 5, 0.03, False), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, False))
    cards = e._file_pick_cards({0: 7, 1: 9})
    assert 0 < cards[0].yards < 0.05   # an inch from the cup: not in it
    e._pick_cards_due.append(({0: 7, 1: 9}, {0: "Ozzy", 1: "Kyle Martin"}, cards, time.monotonic()))
    e._apply_pick_cards()
    assert not e._pick_cards_due
    _pick_file(e, ("Ozzy", 150.0, 5, 0.03, False), ("Kyle Martin", 140.0, 5, 24 / M_TO_YD, True))
    e._apply_pick_cards()
    assert e.store.finish_of(kyle)[1] == 24.0   # the pick never wrote it: not the pick's to take back


def test_a_shot_gspros_round_file_makes_a_putt_after_the_live_follow_is_graded_as_one(tmp_path):
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "green", hole=0, seq=1)
    rec.shot_id = sid
    e.gspro._fire_info.update({7: {"player": 0, "hole": 0}, 8: {"player": 0, "hole": 0}})   # hit again there
    e.gspro.fires = 8
    e.store.db.execute("UPDATE shots SET club = 'PT', is_putt = 1 WHERE id = ?", (sid,))
    e._sync_file_clubs()
    assert rec.shot.is_putt and 7 in e._outcomes_due
    e._settle_outcomes()
    assert rec.outcome == "missed"


def test_a_full_shot_conceded_then_made_a_putt_by_gspros_round_file_keeps_its_concession(tmp_path):
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "fringe", hole=0, seq=1)
    rec.shot_id, rec.outcome = sid, "conceded"   # a full shot's: only its conceded putt is stored
    e.store.db.execute("UPDATE shots SET club = 'PT', is_putt = 1 WHERE id = ?", (sid,))
    e._sync_file_clubs()
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "conceded"


def test_a_miss_graded_on_a_putt_gspros_round_file_takes_back_goes_with_it(tmp_path):
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "green", hole=0, seq=1)
    rec.shot_id = sid
    e.store.db.execute("UPDATE shots SET is_putt = 1 WHERE id = ?", (sid,))
    e._sync_file_clubs()
    rec.outcome = "missed"
    e.store.db.execute("UPDATE shots SET is_putt = 0 WHERE id = ?", (sid,))   # (the store's pin released)
    e._sync_file_clubs()
    assert (rec.shot.is_putt, rec.outcome) == (False, None)


def test_a_late_miss_on_a_putt_gspros_round_file_made_a_full_shot_isnt_recorded(tmp_path):
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "rough", hole=0, seq=1)
    rec.shot_id = sid
    e._record_result(sid, "missed", "[t]", putt=True, rec=rec)   # (a watch started on the guessed putt)
    assert (rec.outcome, e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid,)).fetchone()[0]) \
        == (None, None)


def test_a_late_miss_on_a_tracked_full_shot_a_stale_record_calls_a_putt_isnt_recorded(tmp_path):
    e = _mini_engine(tmp_path)   # (no round: _sync_file_clubs has no record to put the file's call on)
    putt = Shot(ball_speed=12, club="PT", putter=True)
    sid = e.store.record_shot(player="Paul", hole="Hole 1", shot=putt, before=Hud(lie="green", shot_number=2),
                              after=Hud(lie="green"), tags=[], carry_game_yards=None, total_yards=None,
                              offline_yards=None)
    rec = ShotRecord("Paul", putt, "Hole 1", Hud(lie="green"), [], shot_id=sid)
    e.store.db.execute("INSERT INTO shot_tracks (shot_id, gspro_shot_id, was) VALUES (?, 's1', '{}')", (sid,))
    e.store.db.execute("UPDATE shots SET is_putt = 0 WHERE id = ?", (sid,))   # (the file made it a full shot)
    assert e._record_result(sid, "missed", "[t]", putt=True, rec=rec) is False
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid,)).fetchone()[0] is None


def test_a_late_miss_on_an_untracked_stroke_the_live_record_has_as_a_full_shot_isnt_recorded(tmp_path):
    e = _mini_engine(tmp_path)
    putt = Shot(ball_speed=12, club="PT", putter=True)
    sid = e.store.record_shot(player="Paul", hole="Hole 1", shot=putt, before=Hud(lie="green", shot_number=2),
                              after=Hud(lie="green"), tags=[], carry_game_yards=None, total_yards=None,
                              offline_yards=None)   # (stored as the guessed putt)
    rec = ShotRecord("Paul", Shot(ball_speed=12, club="LW", putter=False), "Hole 1", Hud(lie="green"), [],
                     shot_id=sid)
    assert e._record_result(sid, "missed", "[t]", putt=True, rec=rec) is False
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid,)).fetchone()[0] is None


def test_a_late_concession_on_a_tracked_full_shot_a_stale_record_calls_a_putt_is_a_full_shots(tmp_path):
    e = _mini_engine(tmp_path)   # (no round: _sync_file_clubs has no record to put the file's call on)
    putt = Shot(ball_speed=12, putter=True)
    sid = e.store.record_shot(player="Paul", hole="Hole 1", shot=putt, before=Hud(lie="rough", shot_number=2),
                              after=Hud(lie="rough"), tags=[], carry_game_yards=None, total_yards=None,
                              offline_yards=None)
    rec = ShotRecord("Paul", putt, "Hole 1", Hud(lie="rough"), [], shot_id=sid)
    e.store.db.execute("INSERT INTO shot_tracks (shot_id, gspro_shot_id, was) VALUES (?, 's1', '{}')", (sid,))
    e.store.db.execute("UPDATE shots SET is_putt = 0 WHERE id = ?", (sid,))   # (the file made it a full shot)
    e._record_result(sid, "conceded", "[t]", putt=True, rec=rec)
    assert tuple(e.store.db.execute("SELECT outcome, lie_after FROM shots WHERE id = ?", (sid,)).fetchone()) \
        == (None, "green")


def test_a_late_concession_on_a_putt_gspros_round_file_made_a_full_shot_is_a_full_shots(tmp_path):
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "rough", hole=0, seq=1)
    rec.shot_id = sid
    e._record_result(sid, "conceded", "[t]", putt=True, rec=rec)   # (a watch started on the guessed putt)
    assert tuple(e.store.db.execute("SELECT outcome, lie_after FROM shots WHERE id = ?", (sid,)).fetchone()) \
        == (None, "green")


def test_a_late_miss_on_a_putt_the_file_made_a_full_shot_grades_no_call(tmp_path):
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "rough", hole=0, seq=1)
    rec.shot_id = sid

    async def missed(*a, **k):
        return "missed"
    e._wait_putt_result = missed
    asyncio.run(e._late_result(sid, 0, 0, 0, 0, "[t]", True, ("Al", True, "Hole 1"), "Hole 1", rec=rec))
    assert e.store.db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0


def test_a_miss_the_store_gives_back_with_its_putt_comes_back_live(tmp_path):
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "green", hole=0, seq=1)
    rec.shot_id = sid
    e.store.db.execute("UPDATE shots SET is_putt = 1, outcome = 'missed' WHERE id = ?", (sid,))
    e._sync_file_clubs()
    assert (rec.shot.is_putt, rec.outcome) == (True, "missed")


def test_a_full_shot_conceded_after_gspros_file_filled_its_putter_stays_a_full_shot(tmp_path):
    # The file filled the putter at rest on a chip the screen read no club for; the log concedes it
    # before the file's hole-out copy takes the club back.
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "fringe", hole=0, seq=1)
    rec.shot_id = sid
    e.store.db.execute("UPDATE shots SET club = 'PT', is_putt = 1 WHERE id = ?", (sid,))
    e.store.db.execute("INSERT INTO shot_tracks (shot_id, gspro_shot_id, was) VALUES (?, 's1', ?)",
                       (sid, json.dumps({"club": None, "is_putt": 0})))
    e._sync_file_clubs()
    e._record_result(sid, "conceded", "[t]", putt=rec.shot.is_putt, rec=rec)
    e._sync_file_clubs()
    assert not rec.shot.is_putt
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid,)).fetchone()[0] is None


def test_a_full_shots_concession_after_gspros_round_file_made_it_a_putt_is_stored_as_a_putts(tmp_path):
    from commentator.round import Round

    e = _mini_engine(tmp_path)
    r = Round(league=e.league, gspro_players=["Paul"], course="X", scheduled_format=None, holes=9, is_league=False)
    e.round = r
    sid, rec = _row(e, r, 7, 2, "fringe", hole=0, seq=1)
    rec.shot_id = sid
    e.store.db.execute("UPDATE shots SET club = 'PT', is_putt = 1 WHERE id = ?", (sid,))
    e._sync_file_clubs()
    e._record_result(sid, "conceded", "[t]", putt=False, rec=rec)   # the full shot's watch, started before
    assert e.store.db.execute("SELECT outcome FROM shots WHERE id = ?", (sid,)).fetchone()[0] == "conceded"


async def test_a_shots_hit_and_rest_go_to_the_live_streams_by_the_pcs_clock(tmp_path, monkeypatch):
    # (RoundLocker Cloud's stream marks them, for screens that cycle between bays at a shot's end)
    import dataclasses
    from types import SimpleNamespace
    from commentator.models import Shot, ShotEvent
    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=ReplaySource("data/flight_test.jsonl"),
                    live_llm=FakeLLM(cfg.llm.live), segment_llm=None, speech=SpeechQueue(cfg, ConsoleTTS()),
                    rng=random.Random(0))
    played = []
    engine.live_cloud = SimpleNamespace(shot=lambda: None, played=lambda hit, rest: played.append((hit, rest)))
    hit = time.monotonic() - 9.0
    engine._capture_impact(ev := ShotEvent(shot=Shot()))
    ev = dataclasses.replace(ev, shot=Shot(ball_speed=120.0, vla=14.0, carry=180.0), impact_at=hit)
    wall = time.time() - time.monotonic()   # (taken before the call: its run time isn't in the check)
    rested = []

    async def at_rest(*a, **kw):   # GSPro's round file had it at rest 2 s after it was asked
        rested.append(time.monotonic() - 2.0)
        return Hud(), True, None, {"file": rested[-1]}
    monkeypatch.setattr(engine, "_wait_for_file", at_rest)
    await engine.handle_shot(ev)
    [(at, rest)] = played
    assert abs(at - (hit + wall)) < 0.05 and abs(rest - (rested[0] + wall)) < 0.05
    # A replay's shot (its resting read with it, its times not now): neither.
    played.clear()
    await engine.handle_shot(dataclasses.replace(ev, hud_hint=Hud()))
    assert played == [(None, None)]


async def test_a_shot_its_round_file_had_no_rest_for_gets_its_rest_from_gspros_log(tmp_path, monkeypatch):
    # (a putt, or GSPro's classic look: the round file isn't waited on, the log says when it stopped)
    from types import SimpleNamespace
    cfg = Config(log_dir=str(tmp_path))
    engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=ReplaySource("data/flight_test.jsonl"),
                    live_llm=None, segment_llm=None, speech=None, rng=random.Random(0))
    played = []
    engine.live_cloud = SimpleNamespace(played=lambda hit, rest: played.append((hit, rest)))
    impact = time.monotonic() - 5.0
    info: dict = {}
    monkeypatch.setattr(engine.gspro, "fire_info", lambda n: info if n == 7 else {})
    waiting = asyncio.create_task(engine._live_rest(7, impact, wait=2.0))
    await asyncio.sleep(0.3)
    assert played == []                        # (not in the log yet: waited for)
    info["rest_at"] = time.monotonic() - 1.0
    wall = time.time() - time.monotonic()
    await waiting
    [(hit, rest)] = played
    assert hit is None and abs(rest - (info["rest_at"] + wall)) < 0.05
    played.clear()
    await engine._live_rest(8, impact, wait=0.3)   # never logged: nothing
    info["rest_at"] = impact - 1.0
    await engine._live_rest(7, impact, wait=0.3)   # an earlier shot's: nothing
    assert played == []


async def test_spoken_calls_restate_a_presets_voice_but_the_hazard_reader_doesnt(tmp_path):
    from commentator.prompts import voice_note

    for cfg, restated in ((_preset(), True), (Config(), False)):
        cfg.log_dir = str(tmp_path)
        llm = FakeLLM(cfg.llm.live)
        engine = Engine(cfg=cfg, league=League.load("data/league.example.json"), source=None, live_llm=llm,
                        segment_llm=llm, speech=SpeechQueue(cfg, ConsoleTTS()), rng=random.Random(0))
        await engine._complete("shot", llm, "React to this shot.", [])
        await engine._complete("chat", llm, "Reply to the chat.", [])
        await engine._complete("preshot-hazards", llm, "List the hazards.", [])
        ending = "\n\n" + voice_note(cfg) if restated else ""
        assert llm.prompts == ["React to this shot." + ending, "Reply to the chat." + ending, "List the hazards."]
