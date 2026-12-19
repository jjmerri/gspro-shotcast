"""A paired booth's league history from the league's seasons part (commentator/cloud_seasons.py, A4):
History reads the part as it reads the history.json it was imported from, its season names ordered by
the league's order (an undated one never taken for this season), a title and a field per flight, no
"new pairing" or "new to the league" without every earlier season, the part synced beside the setup
and pack by its own rules, and taken up with the league. A history file reads exactly as before."""
import copy
import json
import time

import httpx
import pytest

from commentator import cloud_leagues
from commentator.cloud_seasons import UNDATED, CloudHistory, SeasonLabel
from commentator.history import History
from tests.test_cloud_league import BOUND, L1, L2, _start, booth, pack, setup
from tests.test_cloud import FakeAPI, mock_http, paired_cfg
from tests.test_cloud_leagues import Leagues, _cl, _folder, _pairs, _sync

SEASONS1 = f"/api/devices/leagues/{L1}/seasons"


def week(n, points, place, fmt, course="Bear Dance", tied=False):
    return {"week": n, "points": points, "place": place, "tied": tied, "course": course, "format": fmt}


def team(label, players, weeks, rank, total=0.0, tied=False):
    return {"label": label, "players": players, "weeks": weeks, "total": total, "adjusted": None, "rank": rank,
            "rank_tied": tied}


# As the app's import-league writes it: every kind of line History says.
HISTORY = {
    "current_year": 2026,
    "seasons": [
        {"year": 2026, "team_count": 3, "complete": False, "points_table": [60.0, 50.0, 40.0], "payouts": [],
         "teams": [team("Pat L/Sam R", ["Pat Lee", "Sam Roe"], [week(1, 60, 1, "scramble")], 1, 60.0),
                   team("Kim O", ["Kim Ode"], [week(1, 50, 2, "scramble")], 2, 50.0)],
         "awards": [{"week": 1, "player": "Pat Lee", "kind": "ctp", "amount": 20.0}]},
        {"year": 2025, "team_count": 3, "complete": True, "points_table": [60.0, 50.0, 40.0],
         "payouts": ["CTP - $20pp"],
         "teams": [team("Pat L/Sam R", ["Pat Lee", "Sam Roe"],
                        [week(1, 60, 1, "scramble"), week(2, 50, 2, "best_ball", "Pebble Beach", tied=True)], 1, 110.0),
                   team("Kim O/Ann P", ["Kim Ode", "Ann Poe"],
                        [week(1, 50, 2, "scramble"), week(2, 60, 1, "best_ball", "Pebble Beach")], 2, 110.0, True),
                   team("Lou T", ["Lou Tam"], [week(1, 40, 3, "scramble"), week(2, 40, None, "best_ball", "Pebble Beach")],
                        3, 80.0)],
         "awards": [{"week": 1, "player": "Pat Lee", "kind": "ctp", "amount": 40.0},
                    {"week": 2, "player": "Kim Ode", "kind": "week_win", "amount": 35.0},
                    {"week": 2, "player": "Lou Tam", "kind": "ctp", "amount": 20.0}]},
        {"year": 2024, "team_count": 2, "complete": True, "points_table": [15.0], "payouts": [],
         "teams": [team("Pat L/Sam R", ["Pat Lee", "Sam Roe"], [week(1, 15, 1, "scramble"),
                                                                week(2, 10, 2, "alternate_shot", "Wynn")], 1, 25.0),
                   team("Kim O", ["Kim Ode"], [week(1, 10, 2, "scramble"), week(2, 15, 1, "alternate_shot", "Wynn")],
                        2, 25.0)],
         "awards": [{"week": 1, "player": "Pat Lee", "kind": "ctp", "amount": 10.0},
                    {"week": 2, "player": "Kim Ode", "kind": "ctp", "amount": 10.0}]},
        {"year": 2023, "team_count": 2, "complete": True, "points_table": [], "payouts": [],
         "teams": [team("Kim O/Lou T", ["Kim Ode", "Lou Tam"], [week(3, 9, 1, "best_ball", "Pebble Beach")], 1, 9.0),
                   team("Sam R", ["Sam Roe"], [week(3, 5, 2, "best_ball", "Pebble Beach")], 2, 5.0)],
         "awards": []},
    ],
}

# (label, players, format, course)
ASKS = [
    ("Hammers", ["Pat Lee", "Sam Roe"], "scramble", "Bear Dance"),
    ("Hammers", ["Pat Lee", "Sam Roe"], "best_ball", "Pebble Beach"),
    ("Birdies", ["Kim Ode", "Ann Poe"], "best_ball", "Pebble Beach"),
    ("Solo", ["Kim Ode"], "alternate_shot", "Wynn"),
    ("Lou", ["Lou Tam"], None, None),
    ("Mixed", ["Pat Lee", "Kim Ode"], "scramble", None),
    ("Rookies", ["Max New", "Sam Roe"], None, "Pebble Beach"),
    ("Strangers", ["Max New", "Zed Zim"], "scramble", "Bear Dance"),
]

# What main's History said of HISTORY, before the flight hook (recorded from main: a history file
# reads exactly as it did).
SELF_HOSTED = [
    ["Hammers won the league in 2024 and 2025, so they're the defending champions.",
     "In 2025 Hammers finished 1st of 3 teams.",
     "Hammers have won or tied for first in 2 league weeks over 2 seasons.",
     "In 2 earlier scramble weeks Hammers averaged about 1st place; best: 1st at Bear Dance in 2025.",
     "Pat L and Sam R played Bear Dance in 2025 (week 1, scramble) and placed 1st.",
     "Pat L and Sam R played Bear Dance in 2024 (week 1, scramble) and placed 1st.",
     "Pat Lee has won 4 closest-to-the-pin prizes in league play (1 in 2024, 2 in 2025 and 1 in 2026)."],
    ["Hammers won the league in 2024 and 2025, so they're the defending champions.",
     "In 2025 Hammers finished 1st of 3 teams.",
     "Hammers have won or tied for first in 2 league weeks over 2 seasons.",
     "In 1 earlier best ball weeks Hammers averaged about 2nd place; best: tied 2nd at Pebble Beach in 2025.",
     "Pat L and Sam R played Pebble Beach in 2025 (week 2, best ball) and placed tied 2nd.",
     "Sam R played Pebble Beach in 2023 (week 3, best ball) and placed 2nd.",
     "Pat Lee has won 4 closest-to-the-pin prizes in league play (1 in 2024, 2 in 2025 and 1 in 2026)."],
    ["In 2025 Birdies finished tied 2nd of 3 teams.",
     "Birdies have won or tied for first in 1 league weeks over 1 season.",
     "In 1 earlier best ball weeks Birdies averaged about 1st place; best: 1st at Pebble Beach in 2025.",
     "Kim O and Ann P played Pebble Beach in 2025 (week 2, best ball) and placed 1st.",
     "Kim O and Lou T played Pebble Beach in 2023 (week 3, best ball) and placed 1st.",
     "Kim Ode has won 1 closest-to-the-pin prize in league play (1 in 2024)."],
    ["In 2024 Solo finished 2nd of 2 teams.",
     "Solo have won or tied for first in 1 league weeks over 1 season.",
     "In 1 earlier alternate_shot weeks Solo averaged about 1st place; best: 1st at Wynn in 2024.",
     "Kim O played Wynn in 2024 (week 2, alternate_shot) and placed 1st.",
     "Kim Ode has won 1 closest-to-the-pin prize in league play (1 in 2024)."],
    ["In 2025 Lou finished 3rd of 3 teams.", "Lou Tam has won 1 closest-to-the-pin prize in league play (1 in 2025)."],
    ["Mixed are a new pairing this season.",
     "Pat Lee finished 1st in 2025 playing with Sam Roe.",
     "Kim Ode finished tied 2nd in 2025 playing with Ann Poe.",
     "Pat Lee has won 4 closest-to-the-pin prizes in league play (1 in 2024, 2 in 2025 and 1 in 2026).",
     "Kim Ode has won 1 closest-to-the-pin prize in league play (1 in 2024)."],
    ["Rookies are a new pairing this season.",
     "Max New is new to the league this season.",
     "Sam Roe finished 1st in 2025 playing with Pat Lee.",
     "Pat L and Sam R played Pebble Beach in 2025 (week 2, best ball) and placed tied 2nd.",
     "Sam R played Pebble Beach in 2023 (week 3, best ball) and placed 2nd."],
    ["Strangers are a new pairing this season.",
     "Max New is new to the league this season.",
     "Zed Zim is new to the league this season."],
]


def part_of(history, league=L1, generation=1, trimmed=False, unmatched=0):
    """The seasons part the cloud builds from a history.json it imported (roundlocker-cloud's
    league_seasons.py): each season but an unfinished current one, named by its year (text), `seq`
    1 the oldest, newest first; `unmatched`, each season's names no roster person has."""
    past = sorted((s for s in history["seasons"] if s["year"] != history.get("current_year") or s.get("complete")),
                  key=lambda s: s["year"] or 0)
    seasons = [copy.deepcopy(s) | {"seq": n, "name": str(s["year"]) if s["year"] else f"Undated {n}",
                                   "year": str(s["year"]) if s["year"] else None, "unmatched": unmatched}
               for n, s in enumerate(past, 1)]
    return {"v": 1, "league": league, "generation": generation, "trimmed": trimmed, "seasons": seasons[::-1]}


def facts(history):
    return [history.team_facts(*a) for a in ASKS]


# ---- History: a history file unchanged, and the part read as the file it came from -----------------

def test_a_history_file_reads_as_it_did_before_the_flight_hook():
    h = History(HISTORY)
    assert not h.flights and h.newcomers
    assert facts(h) == SELF_HOSTED
    assert h.standings_facts("Hammers", ["Pat Lee", "Sam Roe"]) == [
        "2026 standings: Hammers are 1st of 3 with 60 points after 1 weeks.", "Last week out (Bear Dance) they placed 1st."]
    # (a history file's season with flights keys still reads the whole league: the hook is off)
    flighted = copy.deepcopy(HISTORY)
    flighted["seasons"][1]["flights"] = {"fl_a": "A"}
    for t in flighted["seasons"][1]["teams"]:
        t["flight"] = "fl_a"
    assert facts(History(flighted)) == SELF_HOSTED


def test_the_parts_facts_are_the_ones_history_says_from_the_file_it_was_imported_from():
    # (the file's current season isn't in the part: the cloud's standings are the pack's board, so
    # its awards are left out of the file's count for the comparison)
    file = copy.deepcopy(HISTORY)
    file["seasons"][0]["awards"] = []
    part = part_of(HISTORY)
    assert [s["name"] for s in part["seasons"]] == ["2025", "2024", "2023"]
    cloud = CloudHistory(part)
    assert cloud.newcomers and cloud.current() is None and cloud.standings_facts("Hammers", ["Pat Lee"]) == []
    assert facts(cloud) == facts(History(file))
    assert facts(cloud)[0][-1] == "Pat Lee has won 3 closest-to-the-pin prizes in league play (1 in 2024 and 2 in 2025)."


def test_a_complete_current_season_imported_is_an_earlier_one():
    file = copy.deepcopy(HISTORY)
    file["seasons"][0]["complete"] = True
    cloud = CloudHistory(part_of(file))
    assert cloud.team_facts("Hammers", ["Pat Lee", "Sam Roe"])[:2] == [
        "Hammers won the league in 2024, 2025 and 2026, so they're the defending champions.",
        "In 2026 Hammers finished 1st of 3 teams."]


def test_season_labels_order_by_the_leagues_order_whatever_the_names():
    spring, fall, old = SeasonLabel("Spring 2026", 3), SeasonLabel("Fall 2025", 2), SeasonLabel(UNDATED, 1)
    assert sorted([spring, old, fall]) == [old, fall, spring] and max([fall, spring, old]) is spring
    assert old < fall <= fall < spring and spring > fall >= fall > old and not spring < old and not old >= fall
    assert spring == SeasonLabel("Spring 2026", 3) and spring != fall and spring == "Spring 2026"
    assert SeasonLabel(UNDATED, 1) != SeasonLabel(UNDATED, 4)   # (two undated seasons are two seasons)
    assert len({spring, SeasonLabel("Spring 2026", 3), fall}) == 2 and str(spring) == "Spring 2026"
    assert f"In {spring} they" == "In Spring 2026 they"


def test_an_undated_season_is_an_earlier_one_never_this_seasons():
    file = {"current_year": None, "seasons": [
        {"year": 2025, "team_count": 2, "complete": True, "points_table": [], "payouts": [],
         "teams": [team("Pat L/Sam R", ["Pat Lee", "Sam Roe"], [week(1, 9, 2, "scramble")], 2)], "awards": []},
        {"year": None, "team_count": None, "complete": True, "points_table": [], "payouts": [],
         "teams": [team("Pat L/Sam R", ["Pat Lee", "Sam Roe"], [week(1, 9, 1, "scramble")], 1),
                   team("Kim O", ["Kim Ode"], [week(1, 5, 2, "scramble")], 2)],
         "awards": [{"week": 1, "player": "Pat Lee", "kind": "ctp", "amount": 20.0}]}]}
    part = part_of(file)
    assert [(s["seq"], s["year"]) for s in part["seasons"]] == [(2, "2025"), (1, None)]
    cloud = CloudHistory(part)
    assert len(cloud.past()) == 2 and cloud.current() is None
    assert cloud.standings_facts("Hammers", ["Pat Lee", "Sam Roe"]) == []   # (never "None standings")
    assert cloud.team_facts("Hammers", ["Pat Lee", "Sam Roe"], "scramble") == [
        "Hammers won the league in an earlier season.",
        "In 2025 Hammers finished 2nd of 2 teams.",
        "Hammers have won or tied for first in 1 league weeks over 2 seasons.",
        "In 2 earlier scramble weeks Hammers averaged about 2nd place; best: 1st at Bear Dance in an earlier season.",
        "Pat Lee has won 1 closest-to-the-pin prize in league play (1 in an earlier season)."]
    # (a league with only undated seasons still has its past; a missing team count counts its teams)
    only = CloudHistory(part_of({"current_year": None, "seasons": [file["seasons"][1],
                                                                    copy.deepcopy(file["seasons"][1])]}))
    assert only.team_facts("Birdies", ["Kim Ode"]) == ["In an earlier season Birdies finished 2nd of 2 teams."]
    assert only.team_facts("Hammers", ["Pat Lee", "Sam Roe"])[0] == (   # (two of them: said once, not defended)
        "Hammers won the league in an earlier season.")


def _flighted():
    teams = [team("Aces", ["Pat Lee", "Sam Roe"], [week(1, 9, 1, "scramble")], 1),
             team("Kings", ["Kim Ode"], [week(1, 6, 2, "scramble")], 2),
             team("Lows", ["Lou Tam"], [week(1, 9, 1, "scramble")], 1),
             team("Bees", ["Bo Bee"], [week(1, 3, 2, "scramble")], 2),
             team("Cees", ["Cy Cee"], [week(1, 1, 3, "scramble")], 3)]
    for t, f in zip(teams, ("fl_a", "fl_a", "fl_b", "fl_b", "fl_b")):
        t["flight"] = f
    return {"seq": 2, "name": "2025", "year": "2025", "team_count": 5, "complete": True, "points_table": [],
            "payouts": [], "flights": {"fl_a": "A", "fl_b": "B"}, "teams": teams, "awards": []}


def test_a_season_with_flights_has_a_title_and_a_field_per_flight():
    older = {"seq": 1, "name": "2024", "year": "2024", "team_count": 2, "complete": True, "points_table": [],
             "payouts": [], "teams": [team("Aces", ["Pat Lee", "Sam Roe"], [week(1, 9, 1, "scramble")], 1)],
             "awards": []}
    cloud = CloudHistory({"v": 1, "league": L1, "generation": 1, "trimmed": False, "seasons": [_flighted(), older]})
    aces = cloud.team_facts("Aces", ["Pat Lee", "Sam Roe"])
    assert aces[:2] == ["Aces won the league in 2024 and the A flight in 2025, so they're the defending A flight "
                        "champions.", "In 2025 Aces finished 1st of 2 teams in the A flight."]
    assert cloud.team_facts("Bees", ["Bo Bee"])[0] == "In 2025 Bees finished 2nd of 3 teams in the B flight."
    assert cloud.team_facts("Lows", ["Lou Tam"])[0] == ("Lows won the B flight in 2025, so they're the defending "
                                                        "B flight champions.")
    # (one season's flights: a team with no flight that season is the whole league's)
    lone = _flighted()
    lone["teams"][0].pop("flight")
    assert CloudHistory({"seasons": [lone]}).team_facts("Aces", ["Pat Lee", "Sam Roe"])[:2] == [
        "Aces won the league in 2025, so they're the defending champions.", "In 2025 Aces finished 1st of 5 teams."]


@pytest.mark.parametrize("part", [None, {"v": 1, "league": L1, "generation": 1, "trimmed": False, "seasons": []},
                                  "trimmed"])
def test_no_new_pairing_or_newcomer_line_without_every_earlier_season(part):
    if part == "trimmed":
        part = part_of(HISTORY, trimmed=True)
    cloud = CloudHistory(part)
    assert not cloud.newcomers
    said = [f for fs in facts(cloud) for f in fs]
    assert not any("new pairing" in f or "new to the league" in f for f in said)
    if part and part["seasons"]:   # (trimmed: what the seasons it has show is still said)
        assert "Pat Lee finished 1st in 2025 playing with Sam Roe." in said
        assert "Hammers won the league in 2024 and 2025, so they're the defending champions." in said
    else:
        assert said == []


@pytest.mark.parametrize("unmatched", [1, None])
def test_a_name_the_roster_doesnt_link_or_isnt_said_to_means_no_newcomer_line(unmatched):
    # "Pat Smith" imported, "Patrick Smith" on the roster: never "new to the league"
    file = {"current_year": None, "seasons": [
        {"year": 2025, "team_count": 1, "complete": True, "points_table": [], "payouts": [],
         "teams": [team("PS/KO", ["Pat Smith", "Kim Ode"], [week(1, 9, 1, "scramble")], 1)], "awards": []}]}
    part = part_of(file, unmatched=unmatched or 0)
    if unmatched is None:
        del part["seasons"][0]["unmatched"]
    cloud = CloudHistory(part)
    assert not cloud.newcomers
    assert cloud.team_facts("Hammers", ["Patrick Smith", "Kim Ode"]) == [
        "Kim Ode finished 1st in 2025 playing with Pat Smith."]
    assert CloudHistory(part_of(file)).team_facts("Hammers", ["Patrick Smith", "Kim Ode"])[:2] == [
        "Hammers are a new pairing this season.", "Patrick Smith is new to the league this season."]


def test_a_team_count_of_0_counts_the_teams():
    file = {"current_year": None, "seasons": [
        {"year": 2025, "team_count": 0, "complete": True, "points_table": [], "payouts": [],
         "teams": [team("A", ["Pat Lee"], [], 2), team("B", ["Kim Ode"], [], 1)], "awards": []}]}
    assert CloudHistory(part_of(file)).team_facts("Pat", ["Pat Lee"]) == ["In 2025 Pat finished 2nd of 2 teams."]


def test_no_defending_champions_when_the_latest_earlier_season_is_undated():
    won = {"complete": True, "points_table": [], "payouts": [], "awards": [], "team_count": 1,
           "teams": [team("PL/SR", ["Pat Lee", "Sam Roe"], [week(1, 9, 1, "scramble")], 1)]}
    seasons = [won | {"seq": 2, "name": "Undated 1", "year": None, "unmatched": 0},
               won | {"seq": 1, "name": "2024", "year": "2024", "unmatched": 0}]
    cloud = CloudHistory({"v": 1, "league": L1, "generation": 1, "trimmed": False, "seasons": seasons})
    assert cloud.team_facts("Hammers", ["Pat Lee", "Sam Roe"])[0] == (
        "Hammers won the league in 2024 and an earlier season.")
    # (a dated latest season still defends)
    seasons[0] |= {"year": "2025", "name": "2025"}
    assert CloudHistory({"seasons": seasons}).team_facts("Hammers", ["Pat Lee", "Sam Roe"])[0] == (
        "Hammers won the league in 2024 and 2025, so they're the defending champions.")


def test_an_unknown_place_course_week_or_format_is_left_out_not_said():
    file = {"current_year": None, "seasons": [
        {"year": 2025, "team_count": 2, "complete": True, "points_table": [], "payouts": [],
         "teams": [team("PL/SR", ["Pat Lee", "Sam Roe"], [
             {"week": None, "points": 9, "place": 1, "tied": False, "course": "Pebble Beach", "format": None},
             {"week": 3, "points": 9, "place": 2, "tied": False, "course": None, "format": "scramble"}], None),
                   team("KO", ["Kim Ode"], [week(1, 1, 2, "scramble", "Pebble Beach")], None)], "awards": []}]}
    cloud = CloudHistory(part_of(file))
    hammers = cloud.team_facts("Hammers", ["Pat Lee", "Sam Roe"], "scramble", "Pebble Beach")
    assert hammers == [
        "Hammers have won or tied for first in 1 league weeks over 1 season.",
        "In 1 earlier scramble weeks Hammers averaged about 2nd place; best: 2nd in 2025.",
        "PL and SR played Pebble Beach in 2025 and placed 1st."]
    mixed = cloud.team_facts("Mixed", ["Pat Lee", "Kim Ode"])
    assert mixed == ["Mixed are a new pairing this season."]   # (no "finished unknown in 2025")
    said = " ".join(hammers + mixed)
    assert "unknown" not in said and "None" not in said
    # (a history file says them as ever)
    home = History(file).team_facts("Hammers", ["Pat Lee", "Sam Roe"], "scramble", "Pebble Beach")
    assert "In 2025 Hammers finished unknown of 2 teams." in home and any("(week None, None)" in f for f in home)


# ---- the part's shape -----------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"v": 2},
    {"league": L2},
    {"generation": "1"},
    {"seasons": {}},
    {"seasons": [{"year": 2025}]},                                   # (no seq; a number for a year)
    {"seasons": [{"seq": 1, "year": "2025", "teams": [{"label": "A", "players": [{"person": "x"}], "weeks": []}]}]},
    {"seasons": [{"seq": 1, "year": "2025", "teams": [{"label": "A", "players": [], "weeks": [{"week": 1}]}]}]},
    {"seasons": [{"seq": 1, "year": "2025", "teams": [], "awards": [{"kind": "ctp", "player": None}]}]},
    {"seasons": [{"seq": 1, "year": "2025", "teams": [], "payouts": [3]}]},
] + [{"seasons": [{"seq": 1, "year": "2025", "teams": [team("A", [], [w], 1)]}]} for w in (
    {k: v for k, v in week(1, 1, 1, "scramble").items() if k != drop} for drop in ("tied", "week", "course", "place",
                                                                                     "format")
)] + [{"seasons": [{"seq": 1, "year": "2025", "teams": [team("A", [], [week(1, 1, 1, "scramble") | bad], 1)]}]}
      for bad in ({"tied": None}, {"tied": 1}, {"week": "1"}, {"course": 3}, {"format": 1}, {"place": True})
] + [
    {"seasons": [{"seq": 1, "year": "2025", "teams": [team("A", [], [], 1) | {"flight": 3}]}]},
    {"seasons": [{"seq": 1, "year": "2025", "teams": [], "flights": {"fl_a": None}}]},
    {"seasons": [{"seq": 1, "year": "2025", "teams": [], "flights": ["A"]}]},
    {"seasons": [{"seq": 1, "year": "2025", "teams": [], "unmatched": -1}]},
    {"seasons": [{"seq": 1, "year": "2025", "teams": [], "unmatched": True}]},
])
def test_a_part_that_isnt_whole_is_refused(bad):
    good = part_of(HISTORY)
    assert cloud_leagues.check_seasons(good, L1) is good
    flighted = {"v": 1, "league": L1, "generation": 1, "seasons": [_flighted() | {"unmatched": 2}]}
    assert cloud_leagues.check_seasons(flighted, L1) is flighted
    unsaid = part_of(HISTORY)
    for season in unsaid["seasons"]:
        del season["unmatched"]
    assert cloud_leagues.check_seasons(unsaid, L1) is unsaid
    with pytest.raises(cloud_leagues.Bad):
        cloud_leagues.check_seasons(good | bad, L1)


# ---- the sync ------------------------------------------------------------------------------------

@pytest.fixture
def paired_up(tmp_path, monkeypatch):
    """A paired PC's profile, with the cloud's league routes (tests/test_cloud_leagues.py's)."""
    from commentator import cloud

    api = FakeAPI()
    mock_http(monkeypatch, api)
    cfg = paired_cfg(tmp_path, api)
    return cloud.locate(), Leagues(api), cfg


def _seasons(prof, now=None):
    return {k: (p["generation"], [s["name"] for s in p["seasons"]])
            for k, p in cloud_leagues.kept_seasons(prof.logs, prof.bound, now).items()}


def test_the_part_is_fetched_when_its_generation_moves_and_only_then(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.add(L2)
    lg.seasons[L1] = {"gen": 3, "seasons": part_of(HISTORY)["seasons"]}
    done = _sync(prof)
    assert done.seasons == [L1] and _seasons(prof) == {L1: (3, ["2025", "2024", "2023"])}
    assert (SEASONS1, None) in lg.fetched() and (_folder(prof) / f"{L1}.seasons.json").exists()
    _sync(prof)   # (a new run, nothing moved: no seasons call, unlike the pack's once a run)
    assert not [c for c in lg.fetched() if c[0].endswith("/seasons")]
    lg.seasons[L1]["gen"] = 4
    lg.seasons[L1]["seasons"] = lg.seasons[L1]["seasons"][:1]
    _sync(prof, set(lg.leagues))
    assert lg.fetched() == [(SEASONS1, '"3"')] and _seasons(prof) == {L1: (4, ["2025"])}


def test_the_part_isnt_paired_with_the_setup_and_a_stale_league_has_its_history(paired_up):
    from commentator import cloud_league

    prof, lg, _ = paired_up
    lg.add(L1, gen=0)   # (no pack built yet: not live)
    lg.seasons[L1] = {"gen": 1, "seasons": part_of(HISTORY)["seasons"]}
    _sync(prof)
    assert _pairs(prof) == {} and set(_seasons(prof)) == {L1}
    [league] = cloud_league.load(prof.logs, prof.bound)
    assert not league.live and league.history.held and len(league.history.past()) == 3
    lg.leagues[L1]["gen"] = 1
    _sync(prof)
    lg.save(L1, rebuild=False)   # (a newer setup waits for its pack: the part read is still the one held)
    _sync(prof)
    [league] = cloud_league.load(prof.logs, prof.bound)
    assert league.pending and league.history.held


def test_a_generation_of_0_or_a_403_drops_the_part_and_the_league_stays(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.seasons[L1] = {"gen": 1, "seasons": part_of(HISTORY)["seasons"]}
    _sync(prof)
    lg.booth = False   # (the account lost the Booth: generation 0)
    _sync(prof, set(lg.leagues))
    assert _seasons(prof) == {} and set(_pairs(prof)) == {L1} and not (_folder(prof) / f"{L1}.seasons.json").exists()
    lg.booth = True
    _sync(prof, set(lg.leagues))
    assert set(_seasons(prof)) == {L1}
    lg.seasons[L1]["gen"] = 2
    lg.answers[SEASONS1] = httpx.Response(403, json={"error": "not_in_plan", "action": "fix", "message": "no"})
    done = _sync(prof, set(lg.leagues))
    assert _seasons(prof) == {} and set(_pairs(prof)) == {L1} and done.dropped == [] and done.failed == []


def test_a_404_not_found_forgets_the_league_and_no_seasons_keeps_whats_held(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.add(L2)
    lg.seasons[L1] = {"gen": 1, "seasons": part_of(HISTORY)["seasons"]}
    _sync(prof)
    lg.seasons[L1]["gen"] = 2
    lg.answers[SEASONS1] = httpx.Response(404, json={"error": "no_seasons", "action": "retry", "message": "none yet"})
    done = _sync(prof, set(lg.leagues))
    assert _seasons(prof) == {L1: (1, ["2025", "2024", "2023"])} and done.failed == []
    lg.answers[SEASONS1] = httpx.Response(404, json={"error": "not_found", "action": "fix", "message": "no"})
    done = _sync(prof, set(lg.leagues))
    assert done.dropped == [L1] and set(_pairs(prof)) == {L2} and _seasons(prof) == {}
    assert not list(_folder(prof).glob(f"{L1}.*"))


@pytest.mark.parametrize("answer", [
    httpx.Response(500, json={"detail": "boom"}),
    httpx.Response(404, text="<html>a proxy's page</html>"),
    httpx.Response(200, json={"v": 1, "league": L1, "generation": 2, "seasons": [{"seq": 1}]}),
    httpx.Response(200, text="not json"),
])
def test_a_failed_seasons_call_keeps_the_part_held(paired_up, answer):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.seasons[L1] = {"gen": 1, "seasons": part_of(HISTORY)["seasons"]}
    _sync(prof)
    lg.seasons[L1]["gen"] = 2
    lg.answers[SEASONS1] = answer
    done = _sync(prof, set(lg.leagues))
    assert done.failed == [L1] and _seasons(prof) == {L1: (1, ["2025", "2024", "2023"])} and set(_pairs(prof)) == {L1}
    _sync(prof, set(lg.leagues))
    assert _seasons(prof)[L1][0] == 2


def test_a_generation_that_doesnt_come_is_asked_for_once_a_run(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.seasons[L1] = {"gen": 1, "seasons": []}
    asked = set()
    _sync(prof, asked)
    lg.fetched()
    lg.seasons[L1]["gen"] = 2
    lg.answers[SEASONS1] = httpx.Response(500, json={"detail": "boom"})
    assert _sync(prof, asked).failed == [L1]
    lg.fetched()
    assert _sync(prof, asked).failed == [] and lg.fetched() == []   # (not again this run)
    lg.seasons[L1]["gen"] = 3   # (another generation: asked for)
    _sync(prof, asked)
    assert lg.fetched() == [(SEASONS1, '"1"')] and _seasons(prof)[L1][0] == 3


def test_a_part_of_a_format_this_pc_doesnt_read_is_left_and_isnt_a_failure(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.seasons[L1] = {"gen": 1, "seasons": []}
    _sync(prof)
    lg.seasons[L1]["gen"] = 2
    lg.answers[SEASONS1] = httpx.Response(200, json={"v": 2, "league": L1, "generation": 2})
    done = _sync(prof, set(lg.leagues))
    assert done.failed == [] and done.seasons == [] and _seasons(prof) == {L1: (1, [])}


def test_a_304_keeps_the_part_and_refreshes_when_it_was_known_current(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.seasons[L1] = {"gen": 1, "seasons": part_of(HISTORY)["seasons"]}
    t0 = time.time()
    _sync(prof, now=lambda: t0)
    # (the entry says another generation than the sync: it's asked for with the ETag held, and the
    # cloud says it hasn't changed)
    kept = json.loads((_folder(prof) / "setups.json").read_text())
    kept["leagues"][L1]["seasons"]["generation"] = 0
    (_folder(prof) / "setups.json").write_text(json.dumps(kept))
    lg.fetched()
    done = _sync(prof, set(lg.leagues), now=lambda: t0 + 1000)
    assert lg.fetched() == [(SEASONS1, '"1"')] and done.seasons == [] and done.failed == []
    held = json.loads((_folder(prof) / "setups.json").read_text())["leagues"][L1]["seasons"]
    assert held["checked"] == t0 + 1000 and _seasons(prof)[L1][1] == ["2025", "2024", "2023"]


@pytest.mark.parametrize("damage", ["missing", "unreadable"])
def test_a_part_file_gone_at_an_unchanged_generation_is_fetched_again_without_its_etag(paired_up, damage):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.seasons[L1] = {"gen": 1, "seasons": part_of(HISTORY)["seasons"]}
    _sync(prof)
    path = _folder(prof) / f"{L1}.seasons.json"
    if damage == "missing":
        path.unlink()
    else:
        path.write_text("{torn")
    assert _seasons(prof) == {}
    lg.fetched()
    done = _sync(prof, set(lg.leagues))
    assert lg.fetched() == [(SEASONS1, None)] and done.seasons == [L1] and set(_seasons(prof)) == {L1}


def test_the_held_allowances_are_said_by_what_they_hold():
    assert cloud_leagues.held_text({L1: 60.0, f"{L2}/seasons": 90.0}) == (
        f"pack allowance for {L1} and seasons allowance for {L2}")
    assert cloud_leagues.held_text({f"{L1}/seasons": 1.0}) == f"seasons allowance for {L1}"


def test_a_seasons_429_holds_only_that_part(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.seasons[L1] = {"gen": 1, "seasons": []}
    lg.answers[SEASONS1] = httpx.Response(429, headers={"Retry-After": "90"},
                                          json={"error": "rate_limited", "action": "retry", "message": "slow"})
    holds = {}
    done = cloud_leagues.sync(_cl(prof), prof.logs, set(), holds=holds)
    assert done.held == {f"{L1}/seasons": 90} and set(_pairs(prof)) == {L1} and _seasons(prof) == {}
    lg.fetched()
    cloud_leagues.sync(_cl(prof), prof.logs, set(lg.leagues), holds=holds)
    assert lg.fetched() == []
    holds[f"{L1}/seasons"] = 0.0
    cloud_leagues.sync(_cl(prof), prof.logs, set(lg.leagues), holds=holds)
    assert _seasons(prof) == {L1: (1, [])}


def test_a_part_not_known_current_ages_out_on_its_own(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.seasons[L1] = {"gen": 1, "seasons": []}
    t0 = time.time()
    _sync(prof, now=lambda: t0)
    later = t0 + cloud_leagues.AGE_DAYS * 86400 + 60
    assert set(_seasons(prof, now=later - 120)) == {L1} and _seasons(prof, now=later) == {}
    # (the league kept current by its pack, but its seasons calls failing all the while)
    kept = json.loads((_folder(prof) / "setups.json").read_text())
    kept["leagues"][L1]["checked"] = later
    (_folder(prof) / "setups.json").write_text(json.dumps(kept))
    lg.answers[SEASONS1] = httpx.Response(500, json={"detail": "boom"})
    lg.answers["/api/sync"] = httpx.Response(503, json={"detail": "down"})
    with pytest.raises(Exception):
        _sync(prof, now=lambda: later)
    assert set(_pairs(prof, now=later)) == {L1} and not (_folder(prof) / f"{L1}.seasons.json").exists()


def test_a_league_forgotten_takes_its_part_and_a_stray_part_is_tidied(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.add(L2)
    lg.seasons[L1] = lg.seasons[L2] = {"gen": 1, "seasons": []}
    _sync(prof)
    assert {p.name for p in _folder(prof).glob("*.seasons.json")} == {f"{L1}.seasons.json", f"{L2}.seasons.json"}
    del lg.leagues[L2]
    stray = _folder(prof) / "zzzzzzzzzzzzzzzz.seasons.json"
    stray.write_text("{}")
    _sync(prof)
    assert {p.name for p in _folder(prof).glob("*.seasons.json")} == {f"{L1}.seasons.json"}


def test_an_older_server_without_seasons_generation_fetches_none(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    got = cloud_leagues.check_sync({"leagues": [{"id": L1, "setup_revision": 1, "pack_generation": 2}]})
    assert got[1][L1]["seasons_generation"] == 0
    _sync(prof)
    assert not [c for c in lg.fetched() if c[0].endswith("/seasons")] and _seasons(prof) == {}


# ---- the booth: the history taken up with the league ----------------------------------------------

def keep_seasons(logs, league, part):
    """What cloud_leagues keeps of a league's seasons part, beside its setup (kept by test_cloud_league.keep)."""
    folder = cloud_leagues.folder_for(logs)
    cloud_leagues._write(cloud_leagues.seasons_path(folder, league), part)
    kept = json.loads((folder / cloud_leagues.SETUPS).read_text())
    kept["leagues"][league]["seasons"] = {"generation": part["generation"], "etag": None, "checked": time.time()}
    cloud_leagues._write(folder / cloud_leagues.SETUPS, kept)


ACES = {"current_year": 2026, "seasons": [
    {"year": 2025, "team_count": 2, "complete": True, "points_table": [], "payouts": [],
     "teams": [team("Aces", ["Mike", "Sarah"], [week(1, 10, 1, "best_ball", "Pebble Beach")], 1),
               team("Duffers", ["Tony", "Priya"], [week(1, 5, 2, "best_ball", "Pebble Beach")], 2)], "awards": []},
    {"year": 2024, "team_count": 2, "complete": True, "points_table": [], "payouts": [],
     "teams": [team("Aces", ["Mike", "Sarah"], [week(1, 5, 2, "best_ball", "Wynn")], 2),
               team("Duffers", ["Tony", "Priya"], [week(1, 10, 1, "best_ball", "Wynn")], 1)], "awards": []}]}


def _aces_booth(tmp_path, part=True):
    s = setup()
    e = booth(tmp_path, {L1: s}, {L1: pack(L1, s)})
    if part:
        keep_seasons(tmp_path, L1, part_of(ACES))
    return e


async def test_a_league_rounds_opener_says_the_past_champions_and_finishes(tmp_path):
    e = _aces_booth(tmp_path)
    r = await _start(e)
    assert r.is_league and e.league.cloud_id == L1 and e.history is e.league.history
    said = e._league_facts(r)
    assert "Aces won the league in 2025, so they're the defending champions." in said
    assert "In 2025 Aces finished 1st of 2 teams." in said
    assert "Aces have won or tied for first in 1 league weeks over 2 seasons." in said
    assert not any("new pairing" in f for f in said)


async def test_without_the_part_a_league_round_says_nothing_of_earlier_seasons(tmp_path):
    e = _aces_booth(tmp_path, part=False)
    r = await _start(e)
    said = " ".join(e._league_facts(r))
    assert r.is_league and "won the league" not in said and "new pairing" not in said and "finished" not in said


def test_the_history_goes_with_the_league_taken_up_and_the_empty_leagues_is_none(tmp_path):
    a, b = setup("A League"), setup("B League", players=[{"id": "p_zed", "name": "Zed"}, {"id": "p_yan", "name": "Yan"}])
    e = booth(tmp_path, {L1: a, L2: b}, {L1: pack(L1, a), L2: pack(L2, b)})
    keep_seasons(tmp_path, L1, part_of(ACES))
    e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert e.league.cloud_id == L1 and len(e.history.past()) == 2
    e._pick_round(["Zed", "Yan"], "Pebble Beach")
    assert e.league.cloud_id == L2 and e.history is e.league.history and e.history.past() == []
    e._pick_round(["Walker"], "Pebble Beach")
    assert e.league is e._empty_league and type(e.history) is History and e.history.past() == []
    # (a part that came for the league taken up: a new league object, taken up at the next pick)
    keep_seasons(tmp_path, L2, part_of(ACES, league=L2, generation=7))
    e._pick_round(["Zed", "Yan"], "Pebble Beach")
    assert e.league.cloud_id == L2 and len(e.history.past()) == 2


def _history_file(tmp_path):
    path = tmp_path / "history.json"
    path.write_text(json.dumps(ACES))
    return str(path)


def test_a_paired_booth_never_reads_the_profiles_history_file(tmp_path, monkeypatch):
    from commentator import cloud
    from commentator.league import League
    from tests.test_round import _engine

    e = _engine(tmp_path)
    e.history = History.load(_history_file(tmp_path))   # (as the start read it)
    e.league = League({})
    e.cfg.source.type = "gspro"
    monkeypatch.setattr(cloud, "startup", cloud.Profile(home=tmp_path, bound=tuple(BOUND), rec={"league_id": L1}))
    e._start_league_picks()
    assert e._cloud_from is not None and e.history.past() == [] and e.history.current() is None


@pytest.mark.parametrize("replay", [False, True])
def test_self_hosted_or_a_paired_replay_keeps_the_history_file(tmp_path, monkeypatch, replay):
    from commentator import cloud
    from tests.test_round import _engine

    e = _engine(tmp_path)
    e.history = loaded = History.load(_history_file(tmp_path))
    if replay:
        e.cfg.source.type = "replay"
        monkeypatch.setattr(cloud, "startup", cloud.Profile(home=tmp_path, bound=tuple(BOUND)))
    e._start_league_picks()
    e._use_league(e.league)
    e._pick_round(["MikeD", "Sarah"], "Pebble Beach")
    assert e._cloud_from is None and e.history is loaded and len(e.history.past()) == 2
