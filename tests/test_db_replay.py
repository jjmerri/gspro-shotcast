"""tools/db_replay.py: turning stored shots back into the events a live round would have sent."""
from tools.db_replay import build_events

KEYS = ("carry_game_yards", "club", "course", "elevation_yards", "finish_yards", "hole", "is_putt", "lie_after",
        "lie_before", "offline_yards", "outcome", "player", "raw", "shot_number", "slope_side_degrees",
        "slope_side", "slope_updown", "to_pin", "total_yards")


def _row(hole: str, shot: int, **kw) -> dict:
    return dict(dict.fromkeys(KEYS), hole=hole, shot_number=shot, club="DR", course="Test", player="Al", **kw)


def test_a_hole_stored_without_its_length_still_replays():
    events = build_events([_row("Hole 1, par 4", 1), _row("Hole 2, par 3, 150 yards", 1)])
    pre = [e.hud for kind, e, _ in events if kind == "preshot"]
    assert [(h.hole_number, h.par, h.hole_length) for h in pre] == [(1, 4, None), (2, 3, "150 yards")]
    assert [log["number"] for kind, _, log in events if kind == "hole"] == [1, 2]
