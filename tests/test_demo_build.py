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
