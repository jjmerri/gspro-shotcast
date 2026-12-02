"""The demo build's redaction (tools/demo/build.py): a stored copy is renamed again, and a database that
names a player outside the made-up set isn't published."""
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

BUILD = Path(__file__).resolve().parents[1] / "tools" / "demo" / "build.py"


@pytest.fixture
def build(tmp_path, monkeypatch):
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"_about": "test", "Zed Quill": "Owen Pierce", "Quill": "Pierce"}))
    monkeypatch.setenv("DEMO_NAMES", str(names))
    spec = importlib.util.spec_from_file_location("demo_build", BUILD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def season(path, *players, line="nice one"):
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE shots (id INTEGER PRIMARY KEY, session_id TEXT, ts REAL, player TEXT);"
                     "CREATE TABLE rounds (id INTEGER PRIMARY KEY, players TEXT);"
                     "CREATE TABLE lines (id INTEGER PRIMARY KEY, text TEXT);")
    db.executemany("INSERT INTO shots (session_id, ts, player) VALUES ('s', 1, ?)", [(p,) for p in players])
    db.execute("INSERT INTO rounds (players) VALUES (?)", (json.dumps(list(players)),))
    db.execute("INSERT INTO lines (text) VALUES (?)", (line,))
    db.commit()
    db.close()
    return path


def test_the_local_names_file_joins_the_table(build):
    assert build.NAMES["Zed Quill"] == "Owen Pierce" and "_about" not in build.NAMES


def test_a_stored_copy_is_renamed_again(build, tmp_path):
    src = season(tmp_path / "stored.db", build.SHOWN, "Zed Quill", line="Quill again, and Zed Quill")
    out = tmp_path / "out.db"
    build.redact(src, out)
    db = sqlite3.connect(out)
    assert {p for (p,) in db.execute("SELECT player FROM shots")} == {build.SHOWN, "Owen Pierce"}
    assert json.loads(db.execute("SELECT players FROM rounds").fetchone()[0]) == [build.SHOWN, "Owen Pierce"]
    assert db.execute("SELECT text FROM lines").fetchone()[0] == "Pierce again, and Owen Pierce"


def test_a_player_outside_the_made_up_set_stops_it(build, tmp_path):
    src = season(tmp_path / "stored.db", build.SHOWN, "Yara Unlisted")
    assert build.unknown_players(src) == {"Yara Unlisted"}
    with pytest.raises(SystemExit, match="1 player"):
        build.redact(src, tmp_path / "out.db")
    assert build.unknown_players(season(tmp_path / "ok.db", build.SHOWN, "Corey Lane")) == set()


def one_table(path, table, col, value):
    db = sqlite3.connect(path)
    db.execute(f"CREATE TABLE {table} ({col} TEXT)")
    db.execute(f"INSERT INTO {table} VALUES (?)", (value,))
    db.commit()
    db.close()
    return path


@pytest.mark.parametrize("table,col", [("rounds", "side"), ("rounds", "team"), ("round_slots", "name"),
                                       ("round_slots", "player"), ("round_slots", "side"), ("week_results", "team")])
def test_each_name_column_is_guarded(build, tmp_path, table, col):
    assert build.unknown_players(one_table(tmp_path / "bad.db", table, col, "Yara Unlisted")) == {"Yara Unlisted"}
    assert build.unknown_players(one_table(tmp_path / "ok.db", table, col, "Corey Lane")) == set()


def test_team_names_pass_only_where_a_team_goes(build, tmp_path):
    assert build.unknown_players(one_table(tmp_path / "side.db", "rounds", "side", "Mike and Tony")) == set()
    assert build.unknown_players(one_table(tmp_path / "team.db", "week_results", "team", "Mike and Tony")) == set()
    assert build.unknown_players(one_table(tmp_path / "slot.db", "round_slots", "player", "Mike and Tony")) \
        == {"Mike and Tony"}


def test_a_case_variant_is_not_a_shown_name(build, tmp_path):
    assert build.unknown_players(one_table(tmp_path / "a.db", "shots", "player", "corey lane")) == {"corey lane"}
    assert build.unknown_players(one_table(tmp_path / "b.db", "rounds", "team", "MIKE AND TONY")) == {"MIKE AND TONY"}


@pytest.mark.parametrize("where", ["data/0123456789abcdef0123.db", "v/20261201-000000.000000-abcdef/stats.db"])
def test_upload_refuses_a_site_database_with_an_unknown_player(build, tmp_path, monkeypatch, where):
    site = tmp_path / "site"
    (site / where).parent.mkdir(parents=True)
    season(site / where, build.SHOWN, "Yara Unlisted")
    monkeypatch.setattr(build, "SITE", site)
    monkeypatch.setattr(build, "SOURCE", tmp_path / "none.db")

    def reached():
        raise AssertionError("upload went on to the bucket")
    monkeypatch.setattr(build, "stack_outputs", reached)
    with pytest.raises(SystemExit, match="outside SHOWN_PLAYERS"):
        build.upload()
