import contextlib
from datetime import datetime
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from PIL import Image
import pytest

from commentator.round_file import tracks
from commentator.sources.gspro_log import build_state, parse_events
from tools import fake_gspro_replay as replay
from tools import fake_gspro_round as driver


def test_timeline_includes_stream_delay_and_keeps_rest_independent_of_idle_time():
    assert replay.frame_times(1020.25, 1028.5, 1000, 2) == {
        "address": 18.25, "impact": 22.25, "rest": 30.5, "card": 35.5}
    with pytest.raises(ValueError):
        replay.frame_times(995, 1030, 1000, 0)
    with pytest.raises(ValueError):
        replay.frame_times(1020, 1010, 1000, 0)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="recorded pixels need ffmpeg")
def test_frame_clock_across_hls_segments(tmp_path):
    playlist, frame = tmp_path / "full.m3u8", tmp_path / "frame.png"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=5:d=8",
                    "-vf", "drawbox=color=blue:t=fill:enable='gte(t,4)'", "-c:v", "libx264", "-g", "10",
                    "-hls_time", "2", "-hls_list_size", "0", str(playlist)], check=True)
    times = replay.frame_times(104, 106, 100, 1)
    replay.show_recording(frame, playlist, times["address"], None)
    with Image.open(frame) as im:
        assert im.getpixel((0, 0))[0] > 240
    replay.show_recording(frame, playlist, times["address"], None, moving=True)
    with Image.open(frame) as im:
        assert im.getpixel((0, 0))[2] > 240
    with pytest.raises(ValueError, match="no recorded frame"):
        replay.show_recording(frame, playlist, times["card"], None)


def test_file_rewrites_decode_as_two_distinct_strokes_and_a_concession():
    nine = SimpleNamespace(folder="test_gsp", pins={2: (0, 1, 105)}, pars={2: 4})
    s = dict(hole="Hole 2, par 4", seat=1, name="A", shot_number=1, club="7I", is_putt=False,
             start_x=0, start_y=1, start_z=0, end_x=0, end_y=1, end_z=100, land_x=0, land_y=1, land_z=90,
             flight="[[0,1,0,0],[0,1,90,5]]", flight_s=5, roll="[[0,1,90,5],[0,1,100,7]]",
             ball_speed=80, launch_angle=18, start_direction=1, total_spin=3000, spin_axis=2, carry_raw=96,
             lie_before="tee", lie_after="green", outcome=None)
    drive = replay.round_entry(s, nine, 123, "first")
    putt = replay.round_entry(s | dict(shot_number=2, name="B", club="PT", is_putt=True, ball_speed=5,
                              start_z=100, end_z=104, flight=None, flight_s=None, land_x=None,
                              roll="[[0,1,100,0],[0,1,104,2]]", outcome="conceded", lie_before="green"),
                              nine, 123, "second")
    [one] = tracks([drive])
    first, second = tracks([drive, putt])
    assert first == one and first.hole == 2 and first.shot_number == 1 and first.land == (0, 1, 90)
    assert first.round_id == second.round_id == 123
    assert (second.shot_id, second.player, second.putt, second.dropped, second.in_cup, second.to_pin_m) == (
        "second", "B", True, True, False, 1)


def test_log_tape_counts_a_retee_and_a_gimme_without_phantom_fires():
    a = dict(is_putt=False, shot_number=1, seat=0, outcome=None, gimme_yards=None)
    b = a | dict(is_putt=True, shot_number=3, seat=1, outcome="conceded")
    entry = dict(Hole=0, HoleShot=1, DistanceToPin=10)
    tape = [*replay.fire_lines(a), *replay.result_lines(a, entry, False, 3), *replay.fire_lines(b),
            *replay.result_lines(b, entry | {"HoleShot": 3}, True, None)]
    state = build_state("\n".join(tape))
    assert state.fires == 2 and state.penalties(0) == 1 and state.hole_scores == {(1, 0): 4}
    with pytest.raises(ValueError, match="not a fire"):
        replay.fire_lines(b | {"outcome": "gimme"})
    assert "ActivePlayer" not in "\n".join(replay.result_lines(b, entry | {"Hole": 3}, True, None))
    end, layout = parse_events("\n".join(replay.completion(SimpleNamespace(pars=dict.fromkeys(range(1, 10), 4)))))
    assert end.kind == "round_complete" and layout.active == [True] * 9


def test_replay_rejects_staging_before_reading_private_inputs():
    with pytest.raises(SystemExit):
        driver.main(["--mode", "staging", "--replay-round", "missing.db", "record"])


@pytest.mark.slow
@pytest.mark.skipif(not os.getenv("SHOTCAST_PRIVATE_FIXTURES"), reason="owner's private recording not configured")
def test_private_front_nine(tmp_path):
    """The fixture folder holds one DB backup and one local HLS recording; no media or IDs in git."""
    private = Path(os.environ["SHOTCAST_PRIVATE_FIXTURES"]).resolve()
    [db], [rec] = list(private.glob("season-*.db")), list(private.glob("rec-*"))
    epoch = datetime.strptime(rec.name, "rec-%Y%m%d-%H%M%S").replace(tzinfo=ZoneInfo("America/New_York")).timestamp()
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as c:
        [(rid,)] = c.execute("""SELECT uuid FROM round_records WHERE kind='round' AND state='finished'
                                AND started_at BETWEEN ? AND ?""", (epoch, epoch + 300)).fetchall()
    driver.main(["--replay-round", str(db), rid, "--recording", str(rec), "--holes", "1-9",
                 "--session-start", str(epoch), "--setup-at", "17", "60", "120", "--video-offset", "2",
                 "--game-crop", "1152:720:64:0", "--work-dir", str(tmp_path / "booth")])
