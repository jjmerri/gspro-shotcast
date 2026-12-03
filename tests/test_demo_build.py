"""The demo build's redaction (tools/demo/build.py): a stored copy is renamed again, and a database that
names a player outside the made-up set isn't published."""
import importlib.util
import json
import sqlite3
from contextlib import closing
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


@pytest.fixture
def standalone_upload(build, tmp_path, monkeypatch):
    monkeypatch.setattr(build, "SITE", tmp_path / "site")
    monkeypatch.setattr(build, "SOURCE", tmp_path / "absent.db")
    monkeypatch.setattr(build, "stack_outputs", lambda: pytest.fail("guard did not stop the upload"))
    return build.upload


def test_standalone_upload_refuses_names_in_an_exported_year_file(build, tmp_path, standalone_upload):
    from commentator import stats_site
    from commentator.store import Store

    path, site = tmp_path / "season.db", build.SITE
    with closing(Store(str(path))) as store, store.db as db:
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, players, holes)"
                   " VALUES (1, 100, '2026-10-01', 'Pebble', 'Round Unlisted', '[\"Round Unlisted\"]', 1)")
        db.execute("INSERT INTO shots (session_id, ts, player, course, hole, shot_number, start_x, start_z, is_putt)"
                   " VALUES (1, 90, 'Replay Unlisted', 'Pebble', 'Hole 1, par 4', 1, 0, 1, 0)")
        shot = db.execute("INSERT INTO shots (session_id, ts, player, is_putt) VALUES (1, 200, 'Transcript Unlisted', 0)").lastrowid
        db.execute("INSERT INTO lines (session_id, ts, shot_id, speaker, kind, text)"
                   " VALUES (1, 200, ?, 'pbp', 'shot', 'Nice shot.')", (shot,))
    stats_site.build(path, site, names={"pbp": "Announcer"})
    [year] = json.loads((site / "latest.json").read_text())["data"]
    assert build.unknown_players(site / year["file"]) == {"Replay Unlisted", "Transcript Unlisted", "Round Unlisted"}
    with pytest.raises(SystemExit, match="outside SHOWN_PLAYERS"):
        standalone_upload()


def test_standalone_upload_refuses_a_name_only_in_a_practice_record(build, tmp_path, standalone_upload):
    from commentator import stats_site
    from commentator.store import Store

    path, site = tmp_path / "season.db", build.SITE
    with closing(Store(str(path))) as store, store.db as db:
        db.execute("INSERT INTO shots (session_id, ts, player, is_putt, club, shot_number, lie_before, total_yards)"
                   " VALUES (1, 200, 'Practice Unlisted', 0, 'DR', 1, 'tee', 250)")
    version = stats_site.build(path, site)
    [year] = json.loads((site / "latest.json").read_text())["data"]
    assert not build.unknown_players(site / year["file"])
    assert build._unknown_summary_players(site / "v" / version / "summary-all.json") == {"Practice Unlisted"}
    with pytest.raises(SystemExit, match="outside SHOWN_PLAYERS"):
        standalone_upload()


def test_standalone_upload_refuses_a_known_name_in_transcript_text(build, tmp_path, standalone_upload):
    from commentator import stats_site
    from commentator.store import Store

    path = tmp_path / "season.db"
    with closing(Store(str(path))) as store, store.db as db:
        db.execute("INSERT INTO lines (session_id, ts, speaker, kind, text)"
                   " VALUES (?, 100, 'pbp', 'opener', 'Welcome back, Zed Quill!')", (store.session_id,))
    stats_site.build(path, build.SITE)
    with pytest.raises(SystemExit, match="known real name in transcript text"):
        standalone_upload()


@pytest.mark.parametrize("with_excluded_round", [False, True])
def test_standalone_upload_refuses_local_summaries(build, tmp_path, standalone_upload, with_excluded_round):
    from commentator import stats_site
    from commentator.store import Store

    path = tmp_path / "season.db"
    with closing(Store(str(path))) as store, store.db as db:
        if with_excluded_round:
            db.execute("INSERT INTO rounds (session_id, ended_at, date, side, holes, excluded)"
                       " VALUES (?, 100, '2026-10-01', 'Round Unlisted', 9, 1)", (store.session_id,))
    stats_site.build(path, build.SITE, local=True)
    with pytest.raises(SystemExit, match="excluded_rounds present"):
        standalone_upload()


@pytest.mark.parametrize("where", ["data/0123456789abcdef0123.db", "v/20261201-000000.000000-abcdef/stats.db"])
def test_upload_refuses_a_site_database_with_an_unknown_player(build, standalone_upload, where):
    path = build.SITE / where
    path.parent.mkdir(parents=True)
    one_table(path, "pub_shot", "player", "Yara Unlisted")   # a published file from before the Shots tab was removed
    with pytest.raises(SystemExit, match="outside SHOWN_PLAYERS"):
        standalone_upload()
