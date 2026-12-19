import json
import random
import sqlite3
import threading
import time
import urllib.error
import urllib.request

import pytest

from commentator import stats_site, stats_web
from commentator.models import Line
from commentator.sources.gspro_log import M_TO_YD
from commentator.store import Store

PARS = {str(h): p for h, p in zip(range(1, 10), [4, 4, 3, 5, 4, 3, 4, 5, 4])}   # par 36


def _db(tmp_path):
    path = tmp_path / "season.db"
    Store(str(path)).close()   # the booth's schema (and one session row)
    db = sqlite3.connect(path)
    return path, db


def _player_round(db, player, scores, fmt=None, complete=1, played=None, league=0, **counts):
    cols = {"fir_hit": 0, "fir_tries": 0, "gir_hit": 0, "gir_tries": 0, "scramble_hit": 0, "scramble_tries": 0,
            "sand_hit": 0, "sand_tries": 0, "putts": 0, "putt_holes": 0, **counts}
    db.execute(
        f"INSERT INTO player_rounds (session_id, ended_at, player, course, fmt, {', '.join(cols)}, scores, hole_pars,"
        f" is_league, complete, holes_played) VALUES (1, 0, ?, 'Pebble', ?, {', '.join('?' * len(cols))}, ?, ?, ?, ?, ?)",
        (player, fmt, *cols.values(), json.dumps({str(h): s for h, s in scores.items()}), json.dumps(PARS),
         league, complete, played if played is not None else len(scores)))


def _shot(db, player, **kw):
    row = {"session_id": 1, "ts": 0, "player": player, "is_putt": 0, "attributed": 1, "mulligan": 0, "is_league": 0, **kw}
    db.execute(f"INSERT INTO shots ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def test_player_scoring_leaves_out_shared_ball_rounds_and_short_quits(tmp_path):
    path, db = _db(tmp_path)
    nine = {h: PARS[str(h)] for h in range(1, 10)}
    _player_round(db, "Ann", {**nine, 1: 3, 2: 6}, gir_hit=5, gir_tries=9, putts=15, putt_holes=9, fir_hit=4, fir_tries=7)
    _player_round(db, "Ann", {h: 2 for h in range(1, 10)}, fmt="scramble", gir_hit=9, gir_tries=9, fir_hit=3, fir_tries=7)
    _player_round(db, "Ann", {1: 9}, complete=0, played=1, gir_hit=0, gir_tries=1)
    db.commit()
    with stats_web.connect(path) as ro:
        p = stats_web.player(ro, "Ann")
    assert p["rounds"] == 1 and p["avg_to_par_9"] == 1.0      # birdie + double; the quit isn't a round
    assert p["gir"] == [5, 10]                                  # the quit's hole counts, the scramble doesn't
    assert p["fir"] == [7, 14]                                  # own tee shots count in a scramble too
    assert p["putts_per_hole"] == pytest.approx(15 / 9, abs=0.01)
    assert p["holes"] == 10 and p["birdie_pct"] == 10.0


def test_shot_stats_skip_mulligans_and_long_tee_shots_aren_t_approaches(tmp_path):
    path, db = _db(tmp_path)
    _shot(db, "Ann", club="DR", shot_number=1, lie_before="tee", total_yards=250)
    _shot(db, "Ann", club="DR", shot_number=1, lie_before="tee", total_yards=330, mulligan=1)
    _shot(db, "Ann", club="3W", shot_number=1, lie_before="tee", to_pin_yards=480, finish_yards=240)
    _shot(db, "Ann", club="3W", shot_number=2, lie_before="fairway", to_pin_yards=230, finish_yards=20)
    _shot(db, "Ann", club="PT", is_putt=1, to_pin_yards=2.5, outcome="holed")    # 7.5 ft
    _shot(db, "Ann", club="PT", is_putt=1, to_pin_yards=2.0, outcome="missed")   # 6 ft
    _shot(db, "Ann", club="PT", is_putt=1, to_pin_yards=0.5, outcome="gimme")
    _shot(db, "Ann", club="PT", is_putt=1, to_pin_yards=1.0, outcome="holed")    # 3 ft, gimmes off
    db.commit()
    with stats_web.connect(path) as ro:
        p = stats_web.player(ro, "Ann", gimme_ft=4.0)
        rec = stats_web.records(ro)
        six = stats_web.player(ro, "Ann", gimme_ft=6.0)["putting"][0]
    assert (p["avg_drive"], p["longest_drive"]) == (250, 250)
    assert p["clubs"] == [{"club": "3W", "n": 1, "avg_finish": 20.0, "best_finish": 20.0, "avg_from": 230.0}]
    six_ten = next(b for b in p["putting"] if b["range"] == "6-10 ft")
    assert (six_ten["made"], six_ten["attempts"]) == (1, 2)
    assert p["putting"][0]["range"] == "4-6 ft" and (p["putting"][0]["made"], p["putting"][0]["attempts"]) == (1, 1)
    assert (six["range"], six["made"], six["attempts"]) == ("6-10 ft", 2, 3)   # buckets start at the usual circle
    assert rec["longest_drive"]["v"] == 250 and rec["longest_putt"]["v"] == 2.5


def test_the_usual_gimme_is_the_one_most_league_rounds_used(tmp_path):
    path, db = _db(tmp_path)
    # Three league rounds (two at 6 ft, one at 4 ft) and a practice round at 4 ft with many more shots.
    for i, (league, ft, n) in enumerate(((1, 6, 2), (1, 6, 2), (1, 4, 2), (0, 4, 30))):
        end = 1000 * (i + 1)
        for k in range(n):
            _shot(db, "Ann", ts=end - 100 + k, course="Pebble", gimme_yards=ft / 3, is_league=league)
        _shot(db, "Ann", ts=end - 1, course="Pebble", is_league=league)   # an opening tee shot logs none
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, gross, scores, hole_pars,"
                   " is_league) VALUES (1, ?, '2026-10-01', 'Pebble', 'Ann', 9, 36, '{}', '{}', ?)", (end, league))
    db.commit()
    with stats_web.connect(path) as ro:
        s = stats_web.summary(ro)
    assert s["gimme_ft"] == 6.0
    assert sorted(r["gimme_ft"] for r in s["rounds"]) == [4.0, 4.0, 6.0, 6.0]


def test_a_tie_for_the_usual_gimme_goes_to_the_radius_played_first_whatever_the_records_ids(tmp_path):
    from commentator import round_record

    path, db = _db(tmp_path)
    for end, ft in ((1000, 3), (2000, 6)):
        _shot(db, "Ann", ts=end - 100, course="Pebble", gimme_yards=ft / 3, is_league=1)
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, gross, scores, hole_pars,"
                   " is_league) VALUES (1, ?, '2026-10-01', 'Pebble', 'Ann', 9, 36, '{}', '{}', 1)", (end,))
    round_record.reconcile(db)
    for end, u in ((1000, "z"), (2000, "a")):   # the first round's record sorts last
        (old,), = db.execute("SELECT round_uuid FROM rounds WHERE ended_at = ?", (end,))
        for table, col in (("round_records", "uuid"), ("rounds", "round_uuid"), ("shots", "record_uuid"),
                           ("round_slots", "round_uuid"), ("player_rounds", "round_uuid"), ("lines", "record_uuid")):
            db.execute(f"UPDATE {table} SET {col} = ? WHERE {col} = ?", (u, old))
    db.commit()
    with stats_web.connect(path) as ro:
        assert round_record.recorded(ro) and stats_web.summary(ro)["gimme_ft"] == 3.0


def test_a_rounds_side_players_come_from_the_record_else_its_shots(tmp_path):
    path, db = _db(tmp_path)
    for player in ("Tony", "Priya"):
        _shot(db, player, ts=900, course="Pebble")
    # An older row (no players kept) for a practice team stored under its league team's name.
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, team, holes, is_league)"
               " VALUES (1, 1000, '2026-10-01', 'Pebble', 'Duffers', 'Duffers', 9, 0)")
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, team, holes, is_league, players)"
               " VALUES (1, 5000, '2026-10-02', 'Pebble', 'Aces', 'Aces', 9, 1, '[\"Josh\", \"Sam\"]')")
    db.commit()
    with stats_web.connect(path) as ro:
        got = {r["side"]: r["side_players"] for r in stats_web.rounds(ro)}
    assert got == {"Duffers": ["Priya", "Tony"], "Aces": ["Josh", "Sam"]}


def test_a_league_rounds_net_follows_its_card(tmp_path):
    path, db = _db(tmp_path)
    # Recorded 37 on par 36 off 4 strokes (net -3); the card was later corrected to 36 (net -4).
    card = json.dumps({str(h): PARS[str(h)] for h in range(1, 10)})
    for end, league in ((0, 1), (3600, 0)):
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, gross, par, net_to_par,"
                   " scores, hole_pars, is_league) VALUES (1, ?, '2026-10-16', 'Pebble', 'Ann', 9, 37, 36, -3, ?, ?, ?)",
                   (end, card, json.dumps(PARS), league))
    db.commit()
    with stats_web.connect(path) as ro:
        assert {r["league"]: r["net_to_par"] for r in stats_web.rounds(ro)} == {True: -4, False: None}


def test_a_players_history_links_each_round_it_was_part_of(tmp_path):
    path, db = _db(tmp_path)
    for end, side in ((0, "Ann"), (10, "Bob"), (3600, "Ann")):   # two sides of one round, then another round
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, is_league)"
                   " VALUES (1, ?, '2026-10-01', 'Pebble', ?, 9, 0)", (end, side))
    nine = {h: PARS[str(h)] for h in range(1, 10)}
    _player_round(db, "Ann", nine)
    db.execute("INSERT INTO player_rounds (session_id, ended_at, player, course, scores, hole_pars, is_league,"
               " complete, holes_played) VALUES (1, 3600, 'Ann', 'Pebble', ?, ?, 0, 1, 9)",
               (json.dumps(nine), json.dumps(PARS)))
    db.execute("INSERT INTO player_rounds (session_id, ended_at, player, course, scores, hole_pars, is_league,"
               " complete, holes_played) VALUES (1, 9999, 'Ann', 'Elsewhere', ?, ?, 0, 1, 9)",
               (json.dumps(nine), json.dumps(PARS)))
    db.commit()
    with stats_web.connect(path) as ro:
        ids = [r["id"] for r in ro.execute("SELECT id FROM rounds ORDER BY id")]
        assert [h["round"] for h in stats_web.player(ro, "Ann")["history"]] == [ids[0], ids[2], None]
        assert {r["session"] for r in stats_web.rounds(ro)} == {1}


def test_a_players_short_round_is_listed_but_not_scored(tmp_path):
    path, db = _db(tmp_path)
    _player_round(db, "Ann", {h: PARS[str(h)] for h in range(1, 10)})       # a nine at par
    db.execute("INSERT INTO player_rounds (session_id, ended_at, player, course, scores, hole_pars, is_league,"
               " complete, holes_played) VALUES (1, 9999, 'Ann', 'Wynn', ?, ?, 0, 1, 4)",
               (json.dumps({h: PARS[str(h)] - 1 for h in range(1, 5)}), json.dumps(PARS)))   # four birdies
    db.commit()
    with stats_web.connect(path) as ro:
        ann = stats_web.player(ro, "Ann")
    assert [(h["course"], h["played"], h["counts"]) for h in ann["history"]] == [("Pebble", 9, True), ("Wynn", 4, False)]
    assert (ann["rounds"], ann["avg_to_par_9"], ann["best_to_par_9"], ann["totals"]["nines"]) == (1, 0.0, 0.0, 0.0)


def test_context_filter_splits_league_and_practice(tmp_path):
    path, db = _db(tmp_path)
    nine = {h: PARS[str(h)] for h in range(1, 10)}
    _player_round(db, "Ann", nine, league=1)
    _player_round(db, "Bob", nine, league=0)
    db.commit()
    with stats_web.connect(path) as ro:
        assert [p["name"] for p in stats_web.players(ro, "league")] == ["Ann"]
        assert [p["name"] for p in stats_web.players(ro, "practice")] == ["Bob"]
        assert [p["name"] for p in stats_web.players(ro)] == ["Ann", "Bob"]


def test_a_player_needs_a_recorded_round_not_just_stray_shots(tmp_path):
    path, db = _db(tmp_path)
    _shot(db, "Kroll", ts=100, course=None)              # a session whose round was never recorded
    _shot(db, "Pat", ts=900, course="Pebble")            # alternate shot: shots in a round, no card of her own
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, is_league)"
               " VALUES (1, 1000, '2026-10-01', 'Pebble', 'Pat & Lou', 9, 0)")
    db.commit()
    with stats_web.connect(path) as ro:
        assert [p["name"] for p in stats_web.players(ro)] == ["Pat"]


def test_viewer_opens_the_database_read_only(tmp_path):
    path, _ = _db(tmp_path)
    with stats_web.connect(path) as ro, pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO sessions (started_at, date) VALUES (0, 'x')")


def test_a_page_being_built_doesnt_lock_the_booth_out_of_the_database(tmp_path):
    path, db = _db(tmp_path)
    for i in range(3):
        _shot(db, "Ann", ts=i)
    db.commit()
    with stats_web.connect(path) as ro:
        reading = ro.execute("SELECT id FROM shots")
        reading.fetchone()                      # a long build, part way through a read
        with sqlite3.connect(path, timeout=0.2) as booth:
            booth.execute("INSERT INTO sessions (started_at, date) VALUES (0, 'x')")
        assert len(reading.fetchall()) == 2     # it reads what it started with
        with sqlite3.connect(path, timeout=0.2) as booth:
            booth.execute("UPDATE shots SET player = 'Bo'")
        assert ro.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1   # and every read after it
        assert [r[0] for r in ro.execute("SELECT player FROM shots")] == ["Ann"] * 3


def test_a_page_reads_a_wal_file_no_booth_has_open(tmp_path):
    path, db = _db(tmp_path)
    _shot(db, "Ann", ts=0)
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    for name in ("season.db-wal", "season.db-shm"):   # as the last connection leaves it (on Windows)
        (tmp_path / name).unlink(missing_ok=True)
    with stats_web.connect(path) as ro:
        assert ro.execute("SELECT count(*) FROM shots").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO sessions (started_at, date) VALUES (0, 'x')")


def test_a_page_built_from_a_file_not_in_wal_mode_reads_a_copy(tmp_path):
    path, db = _db(tmp_path)
    db.execute("PRAGMA journal_mode = DELETE")
    _shot(db, "Ann", ts=0)
    db.commit()
    with stats_web.connect(path) as ro:
        assert ro.execute("PRAGMA main.journal_mode").fetchone()[0] == "memory"
        assert ro.execute("SELECT count(*) FROM shots").fetchone()[0] == 1
        with sqlite3.connect(path, timeout=0.2) as booth:
            booth.execute("INSERT INTO sessions (started_at, date) VALUES (0, 'x')")

def test_a_server_building_in_the_background_answers_once_its_first_build_is_done(tmp_path, monkeypatch):
    from commentator import stats_site

    path, _ = _db(tmp_path)
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "index.html").write_text("the last version's page")
    started, go = threading.Event(), threading.Event()
    build = stats_site.build

    def slow(*a, **k):
        started.set()
        go.wait(60)
        return build(*a, **k)

    monkeypatch.setattr(stats_site, "build", slow)
    server = stats_web.make_server(path, port=0, site=tmp_path / "site", build_in_background=True)
    assert started.wait(10)   # (make_server came back with the build under way)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    got = []

    def ask():
        try:
            got.append(urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/", timeout=60).read())
        except Exception as e:   # (shown by the assert below, not lost on the thread)
            got.append(e)

    asking = threading.Thread(target=ask)
    try:
        asking.start()
        asking.join(0.5)
        assert not got
        go.set()
        asking.join(60)   # (a slow CI runner builds the page in seconds)
        assert got and isinstance(got[0], bytes), got
        assert b"the last version's page" not in got[0]
    finally:
        go.set()
        server.shutdown()


def test_a_failed_background_build_is_tried_again_rather_than_serving_the_last_versions_page(tmp_path, monkeypatch):
    from commentator import stats_site

    path, _ = _db(tmp_path)
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "index.html").write_text("the last version's page")
    build, fails = stats_site.build, [OSError("disk full"), OSError("disk full")]

    def flaky(*a, **k):
        if fails:
            raise fails.pop()
        return build(*a, **k)

    monkeypatch.setattr(stats_site, "build", flaky)
    server = stats_web.make_server(path, port=0, site=tmp_path / "site", build_in_background=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as e:   # the first build, then the retry, fail
            urllib.request.urlopen(base + "/")
        assert e.value.code == 500
        assert b"the last version's page" not in urllib.request.urlopen(base + "/").read()
    finally:
        server.shutdown()


def test_server_serves_the_page_and_summary(tmp_path):
    path, db = _db(tmp_path)
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, gross, scores, hole_pars, is_league)"
               " VALUES (1, 0, '2026-10-16', 'Pebble', 'Ann', 9, 37, ?, ?, 0)",
               (json.dumps({"1": 5, "2": 4}), json.dumps(PARS)))
    db.commit()
    brand = {"site_name": "Ann & Bo's", "more_tab": "The Shed"}
    server = stats_web.make_server(path, port=0, site=tmp_path / "site",   # season.db is next to site/
                                   brand=lambda: brand)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/").read()
        assert b"<title>Ann &amp; Bo&#x27;s</title>" in page and b'content="The Shed"' in page
        assert b'<span id="sitename">Ann &amp; Bo&#x27;s</span>' in page
        # A change in Settings shows on the next load of the page, before it asks for latest.json.
        brand["units"] = "m,kmh"
        assert b'<meta name="units" content="m,kmh">' in urllib.request.urlopen(base + "/").read()
        version = json.loads(urllib.request.urlopen(base + "/latest.json").read())["version"]
        body = json.loads(urllib.request.urlopen(f"{base}/v/{version}/summary-practice.json").read())
        assert body["context"] == "practice"
        r = body["rounds"][0]
        assert (r["gross"], r["to_par"], r["played"]) == (9, 1, 9)
        # the list is slim: its scorecard is in its year's data file, read when the round's opened
        assert "card" not in r
        card = stats_site.round_details(tmp_path / "site", r["round"])[r["id"]]["card"]
        assert [h["hole"] for h in card] == [1, 2]
        # The browser's SQLite reads a data file in pieces: HEAD for the size, then byte ranges.
        data = json.loads(urllib.request.urlopen(base + "/latest.json").read())["data"]
        url = f"{base}/{data[0]['file']}"
        head = urllib.request.urlopen(urllib.request.Request(url, method="HEAD"))
        size = int(head.headers["Content-Length"])
        assert head.headers["Accept-Ranges"] == "bytes" and size > 1024
        part = urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=0-99"}))
        assert part.status == 206 and part.headers["Content-Range"] == f"bytes 0-99/{size}"
        assert part.read().startswith(b"SQLite format 3\x00")
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/../season.db")
        assert e.value.code == 404
        brand = {**brand, "season_start": "10-01"}     # saved in Settings: the next visit has it
        version = json.loads(urllib.request.urlopen(base + "/latest.json").read())["version"]
        body = json.loads(urllib.request.urlopen(f"{base}/v/{version}/summary-practice.json").read())
        assert body["season_from"]
    finally:
        server.shutdown()
        server.server_close()


def test_predictions_show_the_commentators_on_air_names(tmp_path):
    path, db = _db(tmp_path)
    for who, ok in (("pbp", 1), ("pbp", 0), ("color", 1)):
        db.execute("INSERT INTO predictions (session_id, ts, commentator, kind, predicted, actual, correct)"
                   " VALUES (1, 0, ?, 'putt', 'make', 'made', ?)", (who, ok))
    db.commit()
    with stats_web.connect(path) as ro:
        rows = stats_web.predictions(ro, {"pbp": "Nigel", "color": "Duke"})
    assert [(r["commentator"], r["role"], r["calls"], r["right"]) for r in rows] == [
        ("Duke", "color analyst", 1, 1), ("Nigel", "play-by-play", 2, 1)]


def test_summary_says_whether_there_are_league_rounds(tmp_path):
    path, db = _db(tmp_path)
    _shot(db, "Ann")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.summary(ro)["has_league"] is False   # practice only: the page hides the filter
    _shot(db, "Ann", is_league=1)
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.summary(ro)["has_league"] is True


def test_tournament_rounds_are_their_own_context(tmp_path):
    path, db = _db(tmp_path)
    _shot(db, "Ann")
    _shot(db, "Bob", is_tournament=1)
    db.commit()
    with stats_web.connect(path) as ro:
        s = stats_web.summary(ro)
        assert (s["has_league"], s["has_tournament"]) == (False, True)   # the filter shows, without League
        assert [stats_web.player(ro, p, "tournament")["shots"] for p in ("Ann", "Bob")] == [0, 1]
        assert [stats_web.player(ro, p, "practice")["shots"] for p in ("Ann", "Bob")] == [1, 0]


def test_a_shot_left_out_drops_out_of_the_stats_but_stays_in_its_hole(tmp_path):
    from commentator import season_analytics as A

    path, db = _db(tmp_path)
    _shot(db, "Ann", ts=1, hole="Hole 1, par 4", club="DR", shot_number=1, lie_before="tee", to_pin_yards=400,
          total_yards=250)
    _shot(db, "Ann", ts=2, hole="Hole 1, par 4", club="DR", shot_number=2, lie_before="fairway", to_pin_yards=150,
          total_yards=330, left_out=1)
    _shot(db, "Ann", ts=3, hole="Hole 1, par 4", club="PT", shot_number=3, is_putt=1, lie_before="green",
          to_pin_yards=3, outcome="holed")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.player(ro, "Ann")["shots"] == 2
        holes = A.holes_played(ro)
        assert [s["shot_number"] for s in holes[0]["strokes"]] == [1, 2, 3]
        # The left-out stroke still ends the drive (no penalty jump), but gains nothing itself.
        assert [s["shot_id"] for s in A.strokes_gained(holes)] == [1, 3]
    # A database from before leaving shots out reads as none left out.
    db.execute("ALTER TABLE shots DROP COLUMN left_out")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.player(ro, "Ann")["shots"] == 3


def test_a_round_left_out_drive_is_not_its_longest(tmp_path):
    path, db = _db(tmp_path)
    for i, yards in enumerate((999, 250)):
        _shot(db, "Ann", ts=10 + i, course="Pebble", hole=f"Hole {i + 1}, par 4", club="DR", shot_number=1,
              lie_before="tee", total_yards=yards, left_out=int(yards == 999))
    _shot(db, "Bob", ts=12, course="Pebble", hole="Hole 1, par 4", club="DR", shot_number=1, lie_before="tee",
          total_yards=300)
    for side, drive in (("Ann", 999), ("Bob", 300)):
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, gross, scores, hole_pars,"
                   " longest_drive, complete) VALUES (1, 100, '2026-10-01', 'Pebble', ?, 18, 8,"
                   " '{\"1\": 4, \"2\": 4}', '{\"1\": 4, \"2\": 4}', ?, 0)", (side, drive))
    db.commit()
    with stats_web.connect(path) as ro:
        assert {r["side"]: r["longest_drive"] for r in stats_web.rounds(ro)} == {"Ann": 250, "Bob": 300}


def test_a_round_counts_each_players_mulligans_but_a_misread_putt(tmp_path):
    path, db = _db(tmp_path)
    for ts, player, putt, mph in ((10, "Ann", 0, 150.0), (11, "Ann", 1, 1.2), (12, "Ann", 1, 3.5),
                                  (13, "Ann", 1, None), (14, "Bob", 1, 0.9)):
        _shot(db, player, ts=ts, course="Pebble", mulligan=1, is_putt=putt, ball_speed=mph)
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, players, holes, gross, scores,"
               " hole_pars, complete) VALUES (1, 100, '2026-10-01', 'Pebble', 'Team', '[\"Ann\", \"Bob\"]', 18, 8,"
               " '{\"1\": 4, \"2\": 4}', '{\"1\": 4, \"2\": 4}', 0)")
    db.commit()
    with stats_web.connect(path) as ro:
        # the drive, the 3.5 mph putt and a putt with no speed read count; the putts under 2 mph don't
        assert stats_web.rounds(ro)[0]["mulligans"] == {"Ann": 3, "Bob": 0}


def test_a_one_player_round_splits_its_holes_by_putts_when_its_shots_add_up(tmp_path):
    path, db = _db(tmp_path)
    for ts, hole, lie in ((10, 1, "green"), (11, 2, "green"), (12, 2, "green"), (13, 3, "green"), (14, 3, "green"),
                          (15, 3, "green"), (16, 3, "green"), (17, 4, "fairway")):   # a chip-in on 4
        _shot(db, "Ann", ts=ts, course="Pebble", hole=f"Hole {hole}, par 4", lie_before=lie, is_putt=lie == "green")
    _shot(db, "Ann", ts=18, course="Pebble", hole="Hole 1, par 4", lie_before="green", is_putt=1, mulligan=1)
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, players, holes, gross, putts, scores,"
               " hole_pars, complete) VALUES (1, 100, '2026-10-01', 'Pebble', 'Ann', '[\"Ann\"]', 4, 16, 7,"
               " '{\"1\": 4, \"2\": 4, \"3\": 5, \"4\": 3}', '{\"1\": 4, \"2\": 4, \"3\": 4, \"4\": 4}', 1)")
    db.commit()

    def split():
        with stats_web.connect(path) as ro:
            return stats_web.rounds(ro)[0]["putt_split"]
    assert split() == [1, 1, 1]
    # A putt short of the round's count (a shot not read) leaves the split out rather than show it wrong.
    db.execute("UPDATE rounds SET putts = 8")
    db.commit()
    assert split() is None


def _one_ball_round(db, fmt, putts, strokes):
    for ts, (player, hole, n, kw) in enumerate(strokes, 10):
        _shot(db, player, ts=ts, course="Pebble", hole=f"Hole {hole}, par 4", lie_before="green", is_putt=1,
              shot_number=n, fmt=fmt, shared_ball=1, **kw)
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, players, format, holes, gross, putts,"
               " scores, hole_pars, complete) VALUES (1, 100, '2026-10-01', 'Pebble', 'Team', '[\"Ann\", \"Bob\"]',"
               " ?, 3, 11, ?, '{\"1\": 4, \"2\": 3, \"3\": 3}', '{\"1\": 4, \"2\": 4, \"3\": 4}', 1)", (fmt, putts))
    db.commit()


def test_a_scramble_side_splits_its_holes_by_the_teams_strokes_from_the_green(tmp_path):
    path, db = _db(tmp_path)
    # Hole 1: both partners putt strokes 3 and 4. Hole 2: stroke 2 missed, the tap-in conceded with its
    # number. Hole 3: one putt, on a GSPro profile named for neither. A mulligan putt doesn't count.
    _one_ball_round(db, "scramble", 5, (("Ann", 1, 3, {}), ("Bob", 1, 3, {}), ("Ann", 1, 4, {}), ("Bob", 1, 4, {}),
                                        ("Ann", 2, 2, {}), ("Ann", 2, 2, {"outcome": "gimme"}),
                                        ("Ann and Bob", 3, 3, {}), ("Bob", 3, 4, {"mulligan": 1})))
    with stats_web.connect(path) as ro:
        assert stats_web.rounds(ro)[0]["putt_split"] == [1, 2, 0]


def test_an_alternate_shot_side_counts_a_putt_whose_number_wasnt_read(tmp_path):
    path, db = _db(tmp_path)
    _one_ball_round(db, "alternate", 4, (("Ann", 1, 3, {}), ("Bob", 1, None, {}), ("Bob", 2, 2, {}),
                                         ("Ann", 3, 2, {})))
    with stats_web.connect(path) as ro:
        assert stats_web.rounds(ro)[0]["putt_split"] == [2, 1, 0]


def test_a_round_s_length_from_its_tees_sums_its_holes_labels_when_all_are_read(tmp_path):
    path, db = _db(tmp_path)
    for who, lengths in (("Ann", (410, 160, 530)), ("Bob", (350, 140, 450))):   # Bob off the forward tees
        for h, yards in enumerate(lengths, 1):
            _shot(db, who, ts=10 + h, course="Pebble", hole=f"Hole {h}, par 4, {yards} yards", shot_number=1)
    _shot(db, "Ann", ts=14, course="Pebble", hole="Hole 2, par 4, 524 yards", shot_number=2)   # a misread
    _shot(db, "Ann", ts=15, course="Pebble", hole="Hole 2, par 4, 160 yards", shot_number=3)
    for side in ("Ann", "Bob"):
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, complete, scores, hole_pars)"
                   " VALUES (1, 100, '2026-10-01', 'Pebble', ?, 3, 1, '{\"1\": 4, \"2\": 3, \"3\": 5}',"
                   " '{\"1\": 4, \"2\": 3, \"3\": 5}')", (side,))
    db.commit()

    def lengths():
        with stats_web.connect(path) as ro:
            return {r["side"]: r["tee_yards"] for r in stats_web.rounds(ro)}
    assert lengths() == {"Ann": 1100, "Bob": 940}
    # A hole of the card without its label leaves the length unknown, whatever other hole was read.
    db.execute("UPDATE shots SET hole = 'Hole 9, par 4, 400 yards' WHERE player = 'Bob' AND hole LIKE 'Hole 3,%'")
    db.commit()
    assert lengths() == {"Ann": 1100, "Bob": None}


def test_each_side_has_when_it_teed_off_its_players_first_shot(tmp_path):
    path, db = _db(tmp_path)
    _shot(db, "Bob", ts=12, course="Pebble", hole="Hole 1, par 4", shot_number=1)
    _shot(db, "Ann", ts=15, course="Pebble", hole="Hole 1, par 4", shot_number=1)
    _shot(db, "Bob", ts=20, course="Pebble", hole="Hole 1, par 4", shot_number=2)
    _shot(db, "Cal", ts=11, course="Pebble", hole="Hole 1, par 4", shot_number=1)
    _shot(db, "Duo", ts=8, course="Pebble", hole="Hole 1, par 4", shot_number=1)   # a team's shared GSPro profile
    for side, players in (("Ann", '["Ann"]'), ("Bob", '["Bob"]'), ("Team", '["Cal", "Dee"]'), ("Eve", '["Eve"]'),
                          ("Duo", '["Fay", "Gus"]')):
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, players, holes, complete, scores,"
                   " hole_pars) VALUES (1, 100, '2026-10-01', 'Pebble', ?, ?, 1, 1, '{\"1\": 4}', '{\"1\": 4}')",
                   (side, players))
    db.commit()
    with stats_web.connect(path) as ro:
        # a team's is its first player's (or its own profile's); a side with no shot read has none
        assert {r["side"]: r["teed"] for r in stats_web.rounds(ro)} == {"Ann": 15, "Bob": 12, "Team": 11, "Eve": None,
                                                                         "Duo": 8}


def test_a_round_has_its_tee_boxs_whole_course_length_from_the_course_file(tmp_path, monkeypatch):
    from commentator import hole_replay

    path, db = _db(tmp_path)
    _shot(db, "Ann", ts=10, course="Pebble", hole="Hole 1, par 4", shot_number=1)
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, complete, scores, hole_pars)"
               " VALUES (1, 100, '2026-10-01', 'Pebble', 'Ann', 9, 1, '{\"1\": 4}', '{\"1\": 4}')")
    db.execute("INSERT INTO tee_lengths VALUES ('PEBBLE', 'Blue', 6115, 18), ('Pebble', 'Red', 5000, 18)")
    db.commit()
    monkeypatch.setattr(hole_replay, "round_tees", lambda db: dict.fromkeys(stats_web.shot_rounds(db).values(), "Blue"))
    with stats_web.connect(path) as ro:
        r = stats_web.rounds(ro)[0]
    assert (r["tee"], r["course_yards"], r["course_holes"]) == ("Blue", 6115, 18)


def test_a_rounds_replay_hides_with_it_and_goes_when_every_round_on_it_is_deleted(tmp_path):
    import re
    import shutil
    import subprocess
    from pathlib import Path

    path, db = _db(tmp_path)
    # (first shot, end): A alone on one video, B and C on another, D on a third; a fourth has no round.
    for first, end in ((1000, 2000), (4000, 5000), (7000, 8000), (10000, 11000)):
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, holes_played, gross, scores,"
                   " hole_pars, is_league) VALUES (1, ?, '2026-10-16', 'Pebble', 'Ann', 9, 9, 36, '{}', ?, 0)",
                   (end, json.dumps(PARS)))
        _shot(db, "Ann", ts=first, course="Pebble", club="DR", shot_number=1, lie_before="tee")
        _shot(db, "Ann", ts=end - 60, course="Pebble", club="PT", is_putt=1)
    _shot(db, "Ann", ts=2010, course="Pebble", club="PT", is_putt=1, outcome="gimme")   # A's, conceded late
    db.commit()
    videos = tmp_path / "recordings"
    videos.mkdir()
    spans = {"20261016-190000-aaaaaa": (900, 2100), "20261016-200000-bbbbbb": (3900, 8200),
             "20261016-210000-cccccc": (9900, 11200), "20261016-220000-dddddd": (20000, 21000),
             "20261016-230000-eeeeee": (2095, 3800)}   # starts in A's closer, a few buffered seconds in
    for session, (since, ended) in spans.items():
        (videos / f"{session}.ts").write_bytes(b"x")
        (videos / f"{session}.json").write_text(json.dumps({"session": session, "since": since, "ended": ended,
                                                            "duration": ended - since, "shots": True}))
    bucket = [{"session": "20261016-190001-111111", "since": 905, "ended": 2100},
              {"session": "20261016-200001-222222", "since": 3905, "ended": 8200},
              {"session": "20261016-210001-333333", "since": 9905, "ended": None}]   # still going
    asked = []
    server = stats_web.make_server(path, port=0, site=tmp_path / "site", videos=lambda: (videos, 14),
                                   video_deleted=lambda r: asked.append(r["session"]), bucket_videos=lambda: bucket)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def post(url, body):
        return json.loads(urllib.request.urlopen(urllib.request.Request(
            base + url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})).read())

    def kept():
        return sorted(p.stem for p in videos.glob("*.ts"))
    try:
        post("/api/rounds/1/delete", {"ended": 2000, "confirm": True})
        assert kept() == sorted(set(spans) - {"20261016-190000-aaaaaa"})
        assert asked == ["20261016-190001-111111"]          # the bucket's copy, by its own name
        post("/api/rounds/2/delete", {"ended": 5000, "confirm": True})   # C is still on that video
        post("/api/rounds/4/excluded", {"excluded": True, "ended": 11000})   # hidden, not deleted
        # (asked again each time till the booth's mirror deletes it: the same request file)
        assert kept() == sorted(set(spans) - {"20261016-190000-aaaaaa"}) and set(asked) == {"20261016-190001-111111"}
        version = json.loads(urllib.request.urlopen(base + "/latest.json").read())["version"]
        out = json.loads(urllib.request.urlopen(f"{base}/v/{version}/summary-all.json").read())["vod_rounds"]
        assert out == [[1000, 2000, 1], [4000, 5000, 1], [7000, 8000, 0], [10000, 11000, 1]]
        post("/api/rounds/4/delete", {"ended": 11000, "confirm": True})
        assert "20261016-210000-cccccc" not in kept()
        assert set(asked) == {"20261016-190001-111111"}     # the bucket's is still on air
    finally:
        server.shutdown()
        server.server_close()

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nconst vodOut = .*?\nconst shownVods = .*?\n", page, re.S).group(0)
    recs = [{"session": s, "since": a, "ended": b} for s, (a, b) in spans.items()]
    recs.append({"session": "live", "since": 9900, "ended": None})
    script = (f"const state = {{ data: {{ vod_rounds: {json.dumps(out)} }}, vodsAll: {json.dumps(recs)} }};" + fns
              + "console.log(JSON.stringify(shownVods().map(v => v.session)))")
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == ["20261016-200000-bbbbbb", "20261016-220000-dddddd", "20261016-230000-eeeeee", "live"]


def test_the_page_shows_a_rounds_details_as_its_context_has_them_with_its_players_season():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nfunction withDetails\(.*?\n}\n", page, re.S).group(0)
    vs = [{"label": "Greens", "round": 50.0, "of": "gir_pct", "better": 1, "fmt": "pct"}]
    det = {"card": [{"hole": 1}], "summary": {"vs": vs, "sg": {"total": 1.5}},
           "ctx": {"practice": {"summary": {"vs": vs, "sg": {"total": -0.5}}}}}
    script = (f"const state = {{ details: {{ 7: {{ 7: {json.dumps(det)} }}, 8: \"loading\" }}, data: {{ players: "
              f"[{{ name: 'Ann', gir_pct: 40 }}] }} }};" + fns + """
      const r = { id: 7, round: 7, side: "Ann" }, out = [];
      for (const ctx of ["", "league", "practice"]) {
        state.ctx = ctx; const x = withDetails(r);
        out.push([x.card.length, x.summary.sg.total, x.summary.vs[0].season, "ctx" in x]);
      }
      // a team format's partners each get their own season's figure
      state.ctx = ""; state.details[7][7].summary.players = ["Ann", "Bob"].map(name => ({ name, vs: state.details[7][7].summary.vs }));
      out.push(withDetails(r).summary.players.map(p => p.vs[0].season));
      state.data.players = [];
      out.push(withDetails(r).summary.vs[0].season, withDetails({ id: 8, round: 8 }), withDetails({ id: 9, round: 9 }));
      console.log(JSON.stringify(out));""")
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == [[1, 1.5, 40, False], [1, 1.5, 40, False], [1, -0.5, 40, False], [40, None], None, None, None]


def _page_fns(*names, consts=()):
    """The page's named functions (and `consts`' one-line definitions), to run under node."""
    import re
    from pathlib import Path

    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    return ("".join(re.search(rf"\nconst {c} = .*?\n", page).group(0) for c in consts)
            + "".join(re.search(rf"\nfunction {f}\(.*?\n}}\n", page, re.S).group(0) for f in names))


def _node(script):
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    return json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)


def test_a_rounds_scorecard_shows_every_side_in_tee_order_with_the_one_shown_highlighted():
    card = lambda *scores: [{"hole": h, "par": 4, "score": s} for h, s in enumerate(scores, 1) if s]
    details = {5: {"teed": 30, "card": card(4, 5, 3)}, 6: {"teed": 10, "card": card(None, 4, 4)}, 7: {"card": card(5, 5, 5)}}
    script = ("const state = { data: { rounds: [{ id: 7, round: 1 }, { id: 6, round: 1 }, { id: 5, round: 1 }, { id: 9, round: 2 }] },"
              f" details: {{ 1: {json.dumps(details)} }} }};"
              + _page_fns("roundSides", "sidesCard", "scoreCell", consts=("esc", "toPar")) + """
      const loaded = roundSides(1).map(s => s.id);
      state.details[1] = "loading";
      const before = roundSides(1).map(s => s.id);
      const html = sidesCard([[6, "Bob"], [5, "Ann"]].map(([id, name]) => ({ id, name, card: """
              + json.dumps(details) + """[id].card })), null, 5);
      const rows = html.split("<tr").slice(3);
      console.log(JSON.stringify({ loaded, before, rows }));""")
    got = _node(script)
    assert got["loaded"] == [6, 5, 7]   # by first shot; one without (an older round) after, as recorded
    assert got["before"] == [5, 6, 7]   # details not read yet: as recorded
    bob, ann = got["rows"]
    assert 'class="click" data-round="6"' in bob and "<td>Bob</td><td></td>" in bob   # joined on hole 2: no score on 1
    assert "<b>8</b>" in bob and "E</span>" in bob   # his total and to par over his own holes
    assert ann.startswith(' class="sel"><td>Ann</td>') and "data-round" not in ann and "<b>12</b>" in ann


def test_a_share_card_with_several_sides_shows_each_ones_score_and_the_highlighted_ones_numbers():
    canvas = """
      const drawn = [], g = { fillText(t, x, y) { drawn.push([String(t), this.fillStyle]); }, measureText: t => ({ width: t.length * 10 }),
        fillRect() {}, strokeRect() {}, beginPath() {}, arc() {}, stroke() {}, fill() {}, save() {}, restore() {} };
      const document = { createElement: () => ({ getContext: () => g }), documentElement: {} };
      const getComputedStyle = () => ({ getPropertyValue: () => "" });
      const drawLogo = () => {}, teeText = r => r.tee || "", sideName = r => r.side, dist = v => v + " yds",
            shotText = s => s, signed = v => String(v), toPar = v => v === 0 ? "E" : (v > 0 ? "+" : "") + v;"""
    side = lambda i, name, gross, extra={}: {"id": i, "side": name, "gross": gross, "to_par": gross - 8, "played": 2, "holes": 2,
                                             "date": "2026-12-18", "course": "Pebble", "format": "individual", "putts": i * 21,
                                             "card": [{"hole": 1, "par": 4, "score": gross - 4}, {"hole": 2, "par": 4, "score": 4}], **extra}
    sides = [side(1, "Ann", 9, {"summary": {"best_shot": "Ann's chip-in"}, "tee": "Red tees"}),
             side(2, "Bob", 7, {"tee": "Blue tees"}), side(3, "Cal", 8, {"tee": "Red tees"})]
    sides[2]["card"] = [{"hole": 10, "par": 4, "score": 4}]   # (a back-nine hole: the card's In, not its Out)
    script = canvas + _page_fns("shareCard") + f"""
      const sides = {json.dumps(sides)}, out = [];
      const longer = {{ ...sides[2], tee_yards: 3100 }};   // Red tees too, by a different length
      for (const [r, picked] of [[sides[1], sides], [sides[1], [sides[0], sides[2]]], [sides[1], [sides[2]]],
                                 [sides[0], [sides[0], longer]]]) {{
        drawn.length = 0; shareCard(r, picked); out.push(drawn.slice());
      }}
      console.log(JSON.stringify(out));"""
    every, others, one, mixed = _node(script)
    texts = lambda d: [t for t, _ in d]
    accent = "#5fc58a"
    assert [t for t in texts(every)[:20] if t in ("Ann", "Bob", "Cal", "9", "7", "8", "+1", "-1", "E")][:9] == \
        ["Ann", "9", "+1", "Bob", "7", "-1", "Cal", "8", "E"]   # the scores, in the order given
    assert ["Bob", accent] in every and ["Ann", accent] not in every   # the side shown is highlighted
    assert "BOB" in texts(every) and "42" in texts(every) and "21" not in texts(every)   # only its numbers (putts)
    assert "Best shot  Ann's chip-in" not in texts(every)
    # Bob left off the card: no one highlighted, and no one's numbers
    assert "Bob" not in texts(others) and not any(c == accent and t in ("Ann", "Cal") for t, c in others)
    assert not any(t.isupper() and t in ("ANN", "CAL", "BOB") for t in texts(others)) and "63" not in texts(others)
    assert "Blue tees" not in texts(every) and "Red tees" not in texts(every)   # tees differ: none named
    assert "Red tees" in texts(others) and "Blue tees" not in texts(others)    # the picked sides' tees
    assert "In" in texts(every) and texts(every).count("Out") == 1
    assert "Red tees" not in texts(mixed)
    # one side picked: that side's own card, as from its own page
    assert "Score" in texts(one) and "63" in texts(one) and "Bob" not in texts(one)


def test_a_team_rounds_summary_toggles_between_the_team_and_each_partner():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = _units_js(page) + "".join(re.search(rf"\nfunction {f}\(.*?\n}}\n", page, re.S).group(0)
                                       for f in ("roundSummary", "shotText"))
    shot = {"id": 5, "hole": 1, "putt": True, "to_pin": 4, "outcome": "holed", "sg": 0.7}
    summary = {"vs": [], "sg": None, "best_shot": {**shot, "player": "Ann"}, "worst_shot": None,
               "best_hole": None, "worst_hole": None,
               "players": [{"name": p, "vs": [{"label": "Avg drive", "round": 250, "of": "avg_drive", "better": 1,
                                               "fmt": "yd", "season": None},
                                              {"label": "Greens", "round": 33.3, "count": [3, 9], "of": "gir_pct",
                                               "better": 1, "fmt": "pct", "season": None}],
                            "sg": None, "best_shot": shot, "worst_shot": None} for p in ("Ann", "Bob")]}
    script = ("const esc = s => String(s), toPar = v => v, signed = v => String(v), scoreName = () => '',"
              " shotActions = () => '', SG_LABELS = {}, frac = p => `${p[0]}/${p[1]}`; const state = { sumWho: {}, me: '' };" + fns + f"""
      const r = {{ id: 7, format: "scramble", summary: {json.dumps(summary)} }}, out = [];
      for (const who of [undefined, "Bob"]) {{
        if (who !== undefined) state.sumWho[7] = who;
        const h = roundSummary(r);
        const counts = h.includes('33.3% <span class="sub">3/9</span>') && !h.includes("yd <span");   // a rate's, not a yardage's
        out.push([h.match(/data-sumwho="([^"]*)"[^>]*class="on"/)[1], h.includes("250 yd") && counts, h.includes("Ann · Hole 1"),
                  h.includes("whether the team played it")]);
      }}
      state.sumWho = {{}}; state.me = "Ann";   // the viewer's own partner view first
      out.push(roundSummary(r).match(/data-sumwho="([^"]*)"[^>]*class="on"/)[1]);
      console.log(JSON.stringify(out));""")
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == [["", False, True, False], ["Bob", True, False, True], "Ann"]


def test_the_pages_tee_line_gives_the_whole_course_and_the_nine_played():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = _units_js(page) + re.search(r"\nconst teeName = .*?\nfunction teeText\(.*?\n}\n", page, re.S).group(0)
    card = lambda holes: [{"hole": h} for h in holes]
    cases = [
        ({"tee": "Blue", "holes": 9, "card": card(range(1, 10)), "tee_yards": 3170, "course_yards": 6115,
          "course_holes": 18}, False),
        ({"tee": "Blue", "holes": 9, "card": card(range(10, 19)), "tee_yards": 3170, "course_yards": 6115,
          "course_holes": 18}, True),
        ({"tee": "Blue", "holes": 18, "card": card(range(1, 19)), "tee_yards": 6100, "course_yards": 6115,
          "course_holes": 18}, False),
        ({"tee": "Blue", "holes": 9, "card": card(range(10, 19)), "tee_yards": 3170, "course_yards": None,
          "course_holes": None}, False),
        ({"tee": "Blue", "holes": 9, "card": card(range(1, 10)), "tee_yards": 3100, "course_yards": 3105,
          "course_holes": 9}, False),   # a nine-hole course, played through
        ({"tee": "Par3", "holes": 1, "card": card([1]), "tee_yards": 116, "course_yards": None,
          "course_holes": None}, False),
    ]
    script = fns + "console.log(JSON.stringify(%s.map(([r, s]) => teeText(r, s))))" % json.dumps(cases)
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == ["Blue tees · 6,115 yds · front 9: 3,170", "Blue tees · 6,115 yds",
                   "Blue tees · 6,115 yds", "Blue tees · back 9: 3,170 yds", "Blue tees · 3,105 yds",
                   "Par 3 tees · 1 hole: 116 yds"]
    script = fns + "setUnits('m,mph'); console.log(JSON.stringify(%s.map(([r, s]) => teeText(r, s))))" % json.dumps(cases[:1])
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == ["Blue tees · 5,592 m · front 9: 2,899"]


def _units_js(page: str) -> str:
    """The page's units block."""
    import re

    return re.search(r"\n// ---- units ----\n.*?\n// ---- end units ----\n", page, re.S).group(0)


def test_the_pages_units_show_yards_or_metres_and_mph_or_kmh_as_the_league_set():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    show = """console.log(JSON.stringify([dist(152), dist(12.4), dist(null), dist(245.6, 0), feet(12), feet(40),
      feet(null), feetRange("3-6 ft"), feetRange("20+ ft"), speed(2), speed(101.2), gimme(2.5), gimme(3),
      unitText("Bo holes out from 64 yd for par"), unitText("Ann stuffs it to 3 ft from 152 yd"),
      unitText("Holed out from ? yd (rough, 8i)"), unitText("Eagle 3 on the par-5 4th"),
      unitText("6 ft Under splits the fairway, 250 yd, and 6 ft Under holes a 12 ft putt"),
      unitText("Hole in one! 6 ft Under on 5, 6 ft Under's longest drive yet")]));"""
    run = lambda units: json.loads(subprocess.run(
        [node], input=_units_js(page) + f"setUnits({json.dumps(units)});" + show, capture_output=True, encoding="utf-8",
        check=True).stdout)
    # Yards, feet and mph, as the stats have them (and for a page with no units set).
    for units in ("yd,mph", ""):
        assert run(units) == ["152 yd", "12.4 yd", "–", "246 yd", "12 ft", "40 ft", "–", "3-6 ft", "20+ ft", "2 mph", "101 mph",
                               "2.5 ft", "3 ft", "Bo holes out from 64 yd for par",
                               "Ann stuffs it to 3 ft from 152 yd", "Holed out from ? yd (rough, 8i)", "Eagle 3 on the par-5 4th",
                               "6 ft Under splits the fairway, 250 yd, and 6 ft Under holes a 12 ft putt",
                               "Hole in one! 6 ft Under on 5, 6 ft Under's longest drive yet"]
    # Metres and km/h.
    assert run("m,kmh") == [
        "139 m", "11.3 m", "–", "225 m", "3.7 m", "12 m", "–", "0.9-1.8 m", "6.1+ m", "3 km/h", "163 km/h",
        "0.76 m", "0.91 m", "Bo holes out from 59 m for par",
        "Ann stuffs it to 0.9 m from 139 m", "Holed out from ? m (rough, 8i)", "Eagle 3 on the par-5 4th",
        "6 ft Under splits the fairway, 229 m, and 6 ft Under holes a 3.7 m putt",
        "Hole in one! 6 ft Under on 5, 6 ft Under's longest drive yet"]
    # Each on its own.
    assert run("m,mph")[0:11:10] == ["139 m", "101 mph"] and run("yd,kmh")[0:11:10] == ["152 yd", "163 km/h"]


def test_one_player_comes_only_from_the_link_and_the_header_chip_says_so():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    assert 'id="me"' not in page and "shotcast.me" not in page   # no picker, nothing remembered
    fns = "".join(re.search(rf"\nfunction {f}\(.*?\n}}\n", page, re.S).group(0) for f in ("applyHash", "showMe"))
    script = """const store = { get: k => ({ "shotcast.me": "Ann" })[k] ?? null, set() {} };
      const VIEWS = { home: 1, player: 1 }, PERIODS = [], state = { versus: [null, null] }, location = { hash: "" };
      const chip = { hidden: true }, $ = () => chip, esc = s => String(s).replace(/&/g, "&amp;");
      """ + fns + """
      const out = [];
      applyHash(); showMe(true); out.push([state.me, chip.hidden]);
      location.hash = "#home?player=Bo%26Co"; applyHash(); showMe(true); out.push([state.me, chip.hidden, chip.innerHTML]);
      showMe(false); out.push(chip.hidden);
      location.hash = "#home"; applyHash(); showMe(true); out.push([state.me, chip.hidden]);
      console.log(JSON.stringify(out));"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    # A device's old pick is ignored; a link's player= narrows the page (the chip on the tabs it narrows), until it's left.
    assert got == [["", True], ["Bo&Co", False, 'Bo&amp;Co only<b aria-hidden="true">×</b>'], True, ["", True]]


def test_the_pages_handicap_toggle_swaps_in_the_index_without_mulligans():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nfunction useHcp\(.*?\n}\n", page, re.S).group(0) \
        + re.search(r"\nconst leftForMulligans = .*?\n", page).group(0) \
        + re.search(r"\nfunction mulliganTotal\(.*?\n}\n", page, re.S).group(0) \
        + re.search(r"\nfunction mulliganText\(.*?\n}\n", page, re.S).group(0) \
        + re.search(r"\nfunction puttText\(.*?\n}\n", page, re.S).group(0)
    script = "const esc = s => s, state = {hcpClean: false, data: {players: [{index: 7.0, index_history: [1, 2, 3, 4],"\
        " index_clean: 5.0, index_history_clean: [1, 2, 3]}]}};" + fns + """
const p = state.data.players[0], seen = [];
useHcp(); seen.push([p.index, p.index_history.length, leftForMulligans(p)]);
state.hcpClean = true; useHcp(); seen.push([p.index, p.index_history.length, leftForMulligans(p)]);
state.hcpClean = false; useHcp(); seen.push([p.index, p.index_history.length, leftForMulligans(p)]);
const one = {mulligans: {Ann: 2}}, two = {mulligans: {Ann: 2, Bob: 1}}, none = {mulligans: {Ann: 0, Bob: 0}};
seen.push([mulliganTotal(one), mulliganText(one)], [mulliganTotal(two), mulliganText(two)],
          [mulliganTotal(none), mulliganText(none)], [mulliganTotal({}), mulliganText({})],
          puttText({putt_split: [4, 12, 2]}), puttText({putt_split: null}));
console.log(JSON.stringify(seen));"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == [[7.0, 4, 0], [5.0, 3, 1], [7.0, 4, 0], [2, ""], [3, "Ann 2, Bob 1"], [0, ""], ["—", ""],
                   "1-putts 4 · 2-putts 12 · 3-putts 2", ""]


def test_the_live_player_catches_up_a_viewer_who_fell_behind():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nconst LIVE_SLACK = .*?\nfunction liveCatchUp\(.*?\n}\n", page, re.S).group(0) \
        + re.search(r"\nfunction chatBehind\(.*?\nfunction gateChat\(.*?\n}\n", page, re.S).group(0)
    script = "let player; const state = {tab: 'live'};" + fns + """
const behind = {style: {display: "none"}}, send = {disabled: false};
const chat = {el: {querySelector: q => q === ".behind" ? behind : send}};
const seen = [], hls = {latency: 12, targetLatency: 10, liveSyncPosition: 500};
const p = player = {hls, golive: {hidden: true, textContent: ""}, edge: null,
                    video: {paused: false, playbackRate: 1, currentTime: 490, play: () => Promise.resolve()}};
const look = () => seen.push([p.video.playbackRate, p.golive.hidden, p.golive.hidden ? "" : p.golive.textContent]);
liveCatchUp(p); look();                                   // 2 s over: left alone
hls.latency = 25; liveCatchUp(p); look();                 // 15 s behind: plays fast
p.video.paused = true; liveCatchUp(p); look();            // paused: normal speed
p.video.paused = false; hls.latency = 90; liveCatchUp(p); look();   // 80 s behind: offered a jump
seen.push([send.disabled, behind.style.display]);         // and can't send to the chat
liveCatchUp(p, true); seen.push(p.video.currentTime); look();       // jumped to the usual delay
seen.push([send.disabled, behind.style.display]);
hls.latency = 10.2; liveCatchUp(p); look();               // caught up
// An iPhone's own player: behind measured against where it started.
const v = {paused: false, playbackRate: 1, currentTime: 100, seekable: {length: 1, end: () => 120}, play: () => Promise.resolve()};
const q = player = {hls: null, golive: {hidden: true}, edge: null, video: v};
const look2 = () => seen.push([v.playbackRate, q.golive.hidden]);
liveCatchUp(q); look2();
v.currentTime = 90; liveCatchUp(q); look2();
console.log(JSON.stringify(seen));"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == [[1, True, ""], [1.25, True, ""], [1, True, ""], [1.25, False, "1:20 behind live · Jump to live"],
                   [True, ""], 500, [1, True, ""], [False, "none"], [1, True, ""], [1, True], [1.25, True]]


def test_the_league_cards_place_ties_mark_the_sim_and_the_viewers_team():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = "\n".join(re.search(rf"\nconst {n} = .*?\n", page).group(0) for n in ("esc", "toPar", "weekPanel", "myTeam")) \
        + "".join(re.search(rf"\nfunction {n}\(.*?\n}}\n", page, re.S).group(0) for n in ("weekCard", "standingsCard"))
    script = "const state = {}, when = () => 'Sun 9:00 AM';" + fns + """
const text = h => h.replace(/<[^>]+>/g, " ").replace(/\\s+/g, " ").trim();
const out = [weekPanel()];
state.week = {week: 6, course: "Test Links", deadline: "2026-12-06", holes: 9, waiting: ["Hackers"],
              rows: [{team: "Duffers", net: -3}, {team: "Birdies", net: 1}, {team: "Aces", net: -3, thru: 7, on: true}]};
out.push(text(weekPanel()));
state.week.rows[2] = {team: "Aces", net: null, thru: 0, on: true};
state.week.waiting = [];
out.push(text(weekPanel()));
// Home's cards: a final week names who never posted; the viewer's team is bold; tied places shared.
state.me = "Mike";
out.push(weekCard({week: 5, course: "Old", final: true, waiting: ["Hackers"],
                   rows: [{team: "Aces", players: ["Mike", "Sarah"], net: -2}, {team: "Birdies", net: 0, sim: true}]}));
out.push(text(standingsCard({weeks: 1, rows: [{team: "Aces", players: ["Mike"], points: 65, place: 1},
  {team: "Duffers", players: [], points: 65, place: 1}, {team: "Hackers", players: [], points: 50, place: 3}],
  provisional: true})));
out.push(standingsCard(null) + weekCard(null));
console.log(JSON.stringify(out));"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got[0] == ""
    assert got[1].startswith("Week 6 Test Links · due ") and got[1].endswith(
        "Team Net T1 Duffers -3 T1 Aces -3 thru 7 · on now 3 Birdies +1 Yet to play: Hackers")
    assert got[2].endswith("Team Net 1 Duffers -3 2 Birdies +1 Aces – on now")
    assert '<tr class="mine">' in got[3] and "Week 5 <span class=\"sub\">Old · final</span>" in got[3]
    assert "Didn't post: Hackers" in got[3] and "on now" not in got[3]
    assert "<td>E*</td>" in got[3] and "* the sim's count: not on Squabbit yet" in got[3]
    assert got[4] == ("Standings after 1 week Team Points T1 Aces 65 T1 Duffers 65 3 Hackers 50 "
                      "Counts the sim's score for a team not on Squabbit yet.")
    assert got[5] == ""


def test_a_rounds_highlights_list_its_moments_to_jump_to():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = "\n".join(re.search(rf"\nconst {n} = .*?\n", page).group(0) for n in ("esc", "hm")) \
        + "".join(re.search(rf"\nfunction {n}\(.*?\n}}\n", page, re.S).group(0) for n in ("reelBtn", "reelPart"))
    script = "const state = {}, hashFor = (t, o) => t + JSON.stringify(o), shareBtn = (h, t) => `[share ${h}]`;" + _units_js(page) + fns + """
const out = [reelPart(), reelBtn(7)];
state.reels = {"7": {label: "Pebble · Ann & <Bob>", date: "2026-11-01", ended: 2, league: true, duration: 95,
                     moments: [{at: 3, what: "Ann holes a 30 ft putt"}, {at: 41.5, what: "Bob finds the water", bad: true}]},
               "9": {label: "Riviera · Cal", date: "2026-11-02", ended: 3, moments: [{at: 0, what: "x"}, {at: 9, what: "y"}]}};
out.push(reelBtn(7), reelBtn(8));
state.vod = {reel: "7", at: 0};
out.push(...reelPart());
console.log(JSON.stringify(out));"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got[:2] == [["", ""], ""]
    assert got[2] == '<button class="link" data-reel="7" data-vodat="0" title="The round\'s best moments, 2 of them">▶ Highlights</button>'
    assert got[3] == ""
    head, rows = got[4], got[5]
    assert "Pebble · Ann &amp; &lt;Bob&gt;" in head and 'id="liveslot"' in head
    assert 'data-reel="7" data-vodat="41.5">Bob finds the water</button> <span class="sub">(oops)</span>' in head
    assert '[share vods{"reel":"7","player":""}]' in head and 'round{&quot;r&quot;:&quot;7&quot;}' in head
    assert rows.index("Riviera") < rows.index("Pebble") and '<tr class="sel">' in rows and "2 min" in rows
    assert "league rounds' kept all season" in rows


def test_the_page_click_handler_answers_every_button_it_has_a_branch_for():
    """A branch on t.dataset.x is dead unless [data-x] is in the selector that finds t (the reel buttons were)."""
    import re
    from pathlib import Path

    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    m = re.search(r'const t = e\.target\.closest\((.*?)\);\n  if \(!t\) return;\n(.*?)\n}\);\n', page, re.S)
    selector, body = m.group(1), m.group(2)
    heads = re.findall(r"^  if \((t\.dataset\.\w+.*?)\) \{$", body, re.M)
    attrs = {re.sub(r"[A-Z]", lambda c: "-" + c.group(0).lower(), n)
             for h in heads for n in re.findall(r"t\.dataset\.(\w+)", h)}
    assert "reel" in attrs
    assert sorted(a for a in attrs if f"[data-{a}]" not in selector) == []


def test_a_round_card_takes_its_longest_drive_from_its_shots(tmp_path):
    """Stored as none at the round's end (the club wasn't read), the drive counts once a rule does."""
    path, db = _db(tmp_path)
    _shot(db, "Win", ts=10, course="Pebble", hole="Hole 1, par 4", club=None, shot_number=1, lie_before="tee",
          to_pin_yards=365, total_yards=319.5)
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, gross, scores, hole_pars,"
               " longest_drive, complete) VALUES (1, 100, '2026-10-01', 'Pebble', 'Win', 18, 4,"
               " '{\"1\": 4}', '{\"1\": 4}', NULL, 0)")
    db.commit()
    with stats_web.connect(path) as ro:
        assert [r["longest_drive"] for r in stats_web.rounds(ro)] == [319.5]


def test_a_tee_shot_with_no_club_read_counts_as_a_drive_off_a_long_hole(tmp_path):
    """A booth that never read the club box: its 320-yard drive was missing from the stats. A par 3's
    tee shot (the pin under 250) and a second shot with no club still aren't drives."""
    from commentator import season_analytics as A

    path, db = _db(tmp_path)
    _shot(db, "Win", ts=1, club=None, shot_number=1, lie_before="tee", to_pin_yards=365, total_yards=319.5)
    _shot(db, "Win", ts=2, club=None, shot_number=1, lie_before="tee", to_pin_yards=180, total_yards=400)
    _shot(db, "Win", ts=3, club=None, shot_number=2, lie_before="fairway", to_pin_yards=300, total_yards=450)
    _shot(db, "Win", ts=4, club="3W", shot_number=1, lie_before="tee", to_pin_yards=380, total_yards=500)
    db.commit()
    with stats_web.connect(path) as ro:
        p = stats_web.player(ro, "Win")
        assert (p["longest_drive"], p["drives"]) == (320, 1)
        assert [d["v"] for d in A.highlights(ro, A.holes_played(ro))["drives"]] == [319.5]
    store = Store(None)
    _shot(store.db, "Win", club=None, shot_number=1, lie_before="tee", to_pin_yards=365, total_yards=319.5)
    assert store.leaderboard()[0]["longest_drive"] == 320


def test_the_booth_round_sheet_drops_a_left_out_drive():
    store = Store(None)
    for yards, out in ((999, 1), (250, 0)):
        _shot(store.db, "Ann", club="DR", shot_number=1, lie_before="tee", total_yards=yards, left_out=out)
    assert list(store.shot_lengths([1, 2]).values()) == [250]


def test_only_local_round_edits_trigger_a_publish(tmp_path):
    path, db = _db(tmp_path)
    _shot(db, "Ann", left_out=1)
    db.execute("INSERT INTO rounds (session_id, ended_at, date, side, holes, is_league) VALUES (1, 10, '2026-10-01', 'Ann', 9, 0)")
    db.commit()
    changes = []
    server = stats_web.make_server(path, port=0, site=tmp_path / "site", on_change=lambda: changes.append(1),
                                   publish_status=lambda: {"enabled": True, "due": 5})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def post(body, kind="application/json", url="/api/rounds/1/excluded", **headers):
        return urllib.request.urlopen(urllib.request.Request(base + url, data=json.dumps(body).encode(),
                                                             headers={"Content-Type": kind, **headers}))
    try:
        assert json.loads(urllib.request.urlopen(base + "/latest.json").read())["local"] is True
        with pytest.raises(urllib.error.HTTPError) as e:
            post({"left_out": False, "ts": 0}, url="/api/shots/1/left-out")
        assert e.value.code == 404
        body = {"excluded": True, "ended": 10}
        for bad in ({"kind": "text/plain"}, {"Origin": "http://evil.example"}):
            with pytest.raises(urllib.error.HTTPError) as e:
                post(body, **bad)
            assert e.value.code == 403
        assert json.loads(post(body).read()) == {"id": 1, "excluded": True}
        assert db.execute("SELECT left_out FROM shots WHERE id = 1").fetchone()[0] == 1
        assert changes == [1]   # only the edit that saved: the tray publishes after it
        status = json.loads(urllib.request.urlopen(base + "/api/publish-status").read())
        assert status == {"enabled": True, "due": 5}
    finally:
        server.shutdown()
        server.server_close()


def test_the_local_page_can_exclude_a_round_and_delete_one(tmp_path):
    path, db = _db(tmp_path)
    nine = {h: PARS[str(h)] for h in range(1, 10)}
    for end, gross, course in ((100, 36, "Pebble"), (5000, 50, "Pebble")):   # the second is a test round
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, holes_played, gross, scores,"
                   " hole_pars, is_league) VALUES (1, ?, '2026-10-16', ?, 'Ann', 9, 9, ?, ?, ?, 0)",
                   (end, course, gross, json.dumps({str(h): s for h, s in nine.items()}), json.dumps(PARS)))
        db.execute("INSERT INTO player_rounds (session_id, ended_at, player, course, scores, hole_pars, is_league,"
                   " holes_played) VALUES (1, ?, 'Ann', ?, ?, ?, 0, 9)",
                   (end + 1, course, json.dumps({str(h): s for h, s in nine.items()}), json.dumps(PARS)))
        _shot(db, "Ann", ts=end - 10, course=course, club="DR", shot_number=1, lie_before="tee",
              total_yards=250 if end == 100 else 330)
    # A putt conceded after the first round was recorded: the first round's, not the next one's on the course.
    _shot(db, "Ann", ts=110, course="Pebble", club="PT", is_putt=1, outcome="gimme")
    db.execute("INSERT INTO lines (session_id, shot_id, ts, kind, speaker, text) VALUES (1, 2, 4990, 'shot', 'a', 'Big one')")
    db.execute("INSERT INTO lines (session_id, shot_id, ts, kind, speaker, text) VALUES (1, 1, 90, 'shot', 'a', 'Nice')")
    db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text) VALUES (1, 4985, 'preshot', 'a', 'Here we go')")
    db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text) VALUES (1, 5030, 'segment', 'a', 'What a round')")
    db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text) VALUES (1, 130, 'segment', 'a', 'Nice round')")
    db.commit()
    server = stats_web.make_server(path, port=0, site=tmp_path / "site")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def post(url, body):
        return json.loads(urllib.request.urlopen(urllib.request.Request(
            base + url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})).read())

    def summary():
        version = json.loads(urllib.request.urlopen(base + "/latest.json").read())["version"]
        return json.loads(urllib.request.urlopen(f"{base}/v/{version}/summary-all.json").read())
    try:
        with pytest.raises(urllib.error.HTTPError) as e:   # not the round the page showed: left alone
            post("/api/rounds/2/excluded", {"excluded": True, "ended": 100})
        assert e.value.code == 404
        assert post("/api/rounds/2/excluded", {"excluded": True, "ended": 5000}) == {"id": 2, "excluded": True}
        assert db.execute("SELECT SUM(excluded) FROM rounds").fetchone()[0] == 1
        assert [r[0] for r in db.execute("SELECT excluded FROM shots ORDER BY id")] == [0, 1, 0]
        assert db.execute("SELECT excluded FROM player_rounds WHERE id = 2").fetchone()[0] == 1
        s = summary()
        assert [r["round"] for r in s["rounds"]] == [1] and s["players"][0]["longest_drive"] == 250
        assert [(x["round"], x["sides"]) for x in s["excluded_rounds"]] == [(2, [{"side": "Ann", "gross": 50}])]
        # The booth's own season stats (from earlier days) leave it out too.
        db.execute("UPDATE sessions SET started_at = 0, date = '2026-10-16' WHERE id = 1")
        db.commit()
        store = Store(str(path))
        try:
            assert store.season_longest_drive() == ("Ann", 250)
            assert store.leaderboard()[0]["longest_drive"] == 250
        finally:
            store.close()
        with stats_web.connect(path) as ro:   # a published site doesn't list it, or what was said on it
            assert "excluded_rounds" not in stats_web.summary(ro)
            assert sorted(ln[0] for ln in ro.execute("SELECT text FROM lines")) == ["Nice", "Nice round"]
        assert post("/api/rounds/2/excluded", {"excluded": False, "ended": 5000}) == {"id": 2, "excluded": False}
        # A practice round made a league one: every side, card and shot of it moves to the League stats.
        assert post("/api/rounds/2/league", {"league": True, "ended": 5000}) == {"id": 2, "league": True}
        assert [r[0] for r in db.execute("SELECT is_league FROM rounds ORDER BY id")] == [0, 1]
        assert [r[0] for r in db.execute("SELECT is_league FROM player_rounds ORDER BY id")] == [0, 1]
        assert [r[0] for r in db.execute("SELECT is_league FROM shots ORDER BY id")] == [0, 1, 0]
        s = summary()
        assert s["has_league"] and [(r["round"], r["league"]) for r in s["rounds"]] == [(2, True), (1, False)]
        with pytest.raises(urllib.error.HTTPError) as e:   # not the round the page showed
            post("/api/rounds/2/league", {"league": False, "ended": 100})
        assert e.value.code == 404
        assert post("/api/rounds/2/league", {"league": False, "ended": 5000}) == {"id": 2, "league": False}
        assert db.execute("SELECT SUM(is_league) FROM shots").fetchone()[0] == 0
        assert [r["round"] for r in summary()["rounds"]] == [2, 1] and summary()["excluded_rounds"] == []
        # A tournament one, and back: a league round is never a tournament one.
        assert post("/api/rounds/2/league", {"league": False, "tournament": True, "ended": 5000}) == {"id": 2, "league": False}
        assert [r[0] for r in db.execute("SELECT is_tournament FROM rounds ORDER BY id")] == [0, 1]
        assert [(r["round"], r["tournament"]) for r in summary()["rounds"]] == [(2, True), (1, False)]
        post("/api/rounds/2/league", {"league": True, "tournament": True, "ended": 5000})
        assert db.execute("SELECT SUM(is_tournament), SUM(is_league) FROM shots").fetchone() == (0, 1)
        post("/api/rounds/2/league", {"league": False, "ended": 5000})
        with pytest.raises(urllib.error.HTTPError) as e:   # no confirmation: nothing deleted
            post("/api/rounds/2/delete", {"ended": 5000})
        assert e.value.code == 400
        assert post("/api/rounds/2/delete", {"confirm": True, "ended": 5000}) == {"id": 2, "deleted": True}
        s = summary()
        assert [r["round"] for r in s["rounds"]] == [1] and s["excluded_rounds"] == []
        with stats_web.connect(path) as ro:
            assert [r[0] for r in ro.execute("SELECT id FROM shots")] == [1, 3]
            assert sorted(ln[0] for ln in ro.execute("SELECT text FROM lines")) == ["Nice", "Nice round"]
        # The booth's closer, said after the round was deleted, goes with it.
        db.execute("UPDATE rounds SET ended_at = ? WHERE id = 2", (time.time() - 5,))
        db.commit()
        store = Store(str(path))
        try:
            store.session_id = 1
            store.record_lines("segment", [Line("a", "Late closer")])
        finally:
            store.close()
        assert db.execute("SELECT excluded FROM lines WHERE text = 'Late closer'").fetchone()[0] == stats_web.DELETED
        # Gone for good: it can't be put back, and its ids aren't freed for the next round's to take.
        with pytest.raises(urllib.error.HTTPError) as e:
            post("/api/rounds/2/excluded", {"excluded": False, "ended": 5000})
        assert e.value.code == 404
        _shot(db, "Bo", ts=9000)
        assert db.execute("SELECT MAX(id) FROM shots").fetchone()[0] == 4
    finally:
        server.shutdown()
        server.server_close()


def test_a_rounds_rows_take_its_own_late_gimme_and_its_lines_from_before_a_restart(tmp_path):
    path, db = _db(tmp_path)
    db.execute("INSERT INTO sessions (id, started_at, date) VALUES (2, 0, '2026-10-16')")
    for sess, end, course in ((1, 100, "Pebble"), (2, 5000, "Augusta")):
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes) VALUES (?, ?, '2026-10-16', ?, 'Ann', 9)",
                   (sess, end, course))
    _shot(db, "Ann", ts=50, course="Pebble")
    _shot(db, "Ann", ts=200, course="Augusta", outcome="gimme")   # Augusta's first hole, in Pebble's session
    _shot(db, "Ann", ts=4000, session_id=2, course="Augusta")
    db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text) VALUES (1, 400, 'preshot', 'a', 'Augusta')")
    db.commit()
    db.row_factory = sqlite3.Row
    assert stats_web._round_rows(db, 1, 100)[2:] == [[1], []]
    assert stats_web._round_rows(db, 2, 5000)[2:] == [[2, 3], [1]]


def test_a_players_round_is_summed_up_against_their_season(tmp_path):
    path, db = _db(tmp_path)
    scores = {h: PARS[str(h)] for h in range(1, 10)} | {1: 3, 2: 6}
    _player_round(db, "Ann", scores, gir_hit=5, gir_tries=9, putts=18, putt_holes=9)
    _player_round(db, "Ann", {h: PARS[str(h)] + 1 for h in range(1, 10)}, gir_hit=1, gir_tries=9, putts=18, putt_holes=9)
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, holes_played, gross, scores,"
               " hole_pars, gir_hit, gir_tries, fir_hit, fir_tries, putts, putt_holes, is_league)"
               " VALUES (1, 100, '2026-10-16', 'Pebble', 'Ann', 9, 9, 37, ?, ?, 5, 9, 0, 0, 18, 9, 0)",
               (json.dumps({str(h): s for h, s in scores.items()}), json.dumps(PARS)))
    _shot(db, "Ann", ts=1, course="Pebble", hole="Hole 1, par 4", club="7I", shot_number=1, lie_before="tee",
          to_pin_yards=160, finish_yards=3)
    _shot(db, "Ann", ts=2, course="Pebble", hole="Hole 1, par 4", club="PT", shot_number=2, is_putt=1,
          lie_before="green", to_pin_yards=3, outcome="holed")
    _shot(db, "Ann", ts=3, course="Pebble", hole="Hole 2, par 4", club="PT", shot_number=1, is_putt=1,
          lie_before="green", to_pin_yards=20, outcome="holed", left_out=1)
    db.commit()
    with stats_web.connect(path) as ro:
        m = stats_web.summary(ro)["rounds"][0]["summary"]
    vs = {v["label"]: (v["round"], v["season"]) for v in m["vs"]}
    assert vs["Score / 9"] == (1.0, 5.0) and vs["Greens"] == (55.6, 33.3) and vs["Putts / hole"] == (2.0, 2.0)
    assert {v["label"]: v.get("count") for v in m["vs"]}["Greens"] == [5, 9]   # shown as 5/9 by its percent
    # The 9-footer gained most; the left-out 60-footer isn't counted; no shot lost strokes, so none cost any.
    assert m["best_shot"]["id"] == 2 and m["worst_shot"] is None
    assert m["sg"]["total"] == 0.99
    assert (m["best_hole"]["hole"], m["worst_hole"]["hole"]) == (1, 2)
    # A round quit part-way through scores by the nine it finished, as in the season average.
    db.execute("UPDATE rounds SET holes_played = 11, nine_to_par = -1")
    db.commit()
    with stats_web.connect(path) as ro:
        m = stats_web.summary(ro)["rounds"][0]["summary"]
    assert m["vs"][0]["round"] == -1


def _team_round(db, fmt, scores):
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, players, format, holes, holes_played,"
               " gross, scores, hole_pars, is_league) VALUES (1, 100, '2026-10-16', 'Pebble', 'Team',"
               " '[\"Ann\", \"Bob\"]', ?, 9, ?, 36, ?, ?, 0)",
               (fmt, len(scores), json.dumps({str(h): s for h, s in scores.items()}), json.dumps(PARS)))


def test_a_scramble_is_summed_up_for_the_team_and_each_partner_by_every_ball_they_hit(tmp_path):
    path, db = _db(tmp_path)
    _player_round(db, "Ann", {h: PARS[str(h)] for h in range(1, 10)}, fir_hit=3, fir_tries=6, gir_hit=3, gir_tries=9)
    _team_round(db, "scramble", {h: PARS[str(h)] for h in range(1, 10)} | {1: 3})
    s = {"course": "Pebble", "hole": "Hole 1, par 4", "fmt": "scramble", "shared_ball": 1}
    _shot(db, "Ann", ts=1, club="DR", shot_number=1, lie_before="tee", to_pin_yards=400, finish_yards=150,
          lie_after="fairway", total_yards=250, picked=1, **s)
    _shot(db, "Bob", ts=2, club="DR", shot_number=1, lie_before="tee", to_pin_yards=400, finish_yards=170,
          lie_after="rough", total_yards=230, picked=0, **s)
    _shot(db, "Ann", ts=3, club="9I", shot_number=2, lie_before="fairway", to_pin_yards=150, finish_yards=30,
          lie_after="green", picked=0, **s)
    _shot(db, "Bob", ts=4, club="9I", shot_number=2, lie_before="fairway", to_pin_yards=150, finish_yards=4,
          lie_after="green", picked=1, **s)
    _shot(db, "Ann", ts=5, club="PT", shot_number=3, is_putt=1, lie_before="green", to_pin_yards=4, outcome="holed", **s)
    db.commit()
    with stats_web.connect(path) as ro:
        m = stats_web.summary(ro)["rounds"][0]["summary"]
    # The team's strokes gained is the ball it played: Ann's drive, Bob's approach, Ann's putt.
    assert m["sg"]["total"] == 0.99 and m["vs"] == [] and m["worst_shot"] is None
    assert (m["best_shot"]["id"], m["best_shot"]["player"]) == (5, "Ann")
    assert (m["best_hole"]["hole"], m["best_hole"]["score"]) == (1, 3)
    ann, bob = m["players"]
    # Each partner's counts every ball they hit, the ones left too; their figures against their own season.
    assert (ann["name"], ann["sg"]["total"], ann["worst_shot"]["id"]) == ("Ann", 0.27, 3)
    assert (bob["name"], bob["sg"]["total"], bob["best_shot"]["id"], bob["worst_shot"]["id"]) == ("Bob", -0.01, 4, 2)
    assert "player" not in ann["best_shot"]
    assert [(v["label"], v["round"], v["season"]) for v in ann["vs"]] == \
        [("Fairways", 100.0, 50.0), ("Greens", 100.0, 33.3), ("Avg drive", 250, 250)]
    assert [(v["label"], v["round"]) for v in bob["vs"]] == [("Fairways", 0.0), ("Greens", 100.0), ("Avg drive", 230)]
    assert [v.get("count") for v in bob["vs"]] == [[0, 1], [1, 1], None]


def test_a_scramble_hole_started_again_leaves_the_try_given_up_out_of_its_partners_stats(tmp_path):
    path, db = _db(tmp_path)
    _team_round(db, "scramble", {h: PARS[str(h)] for h in range(1, 10)})
    s = {"course": "Pebble", "hole": "Hole 1, par 4", "fmt": "scramble", "shared_ball": 1}
    _shot(db, "Ann", ts=1, club="DR", shot_number=1, lie_before="tee", to_pin_yards=400, finish_yards=300,
          lie_after="rough", total_yards=100, picked=1, **s)
    _shot(db, "Ann", ts=2, club="7I", shot_number=2, lie_before="rough", to_pin_yards=300, finish_yards=200,
          lie_after="rough", picked=1, **s)
    for i, (who, picked) in enumerate((("Ann", 1), ("Bob", 0))):
        _shot(db, who, ts=3 + i, club="DR", shot_number=1, lie_before="tee", to_pin_yards=400, finish_yards=150,
              lie_after="fairway", total_yards=250, picked=picked, **s)
    _shot(db, "Bob", ts=5, club="9I", shot_number=2, lie_before="fairway", to_pin_yards=150, outcome="holed", **s)
    db.commit()
    with stats_web.connect(path) as ro:
        ann = stats_web.summary(ro)["rounds"][0]["summary"]["players"][0]
    assert {v["label"]: v["round"] for v in ann["vs"]} == {"Fairways": 100.0, "Avg drive": 250}
    assert ann["sg"]["approach"] == 0.0


def test_a_tap_in_logged_holes_later_stays_with_its_hole():
    def row(i, hole, n, outcome=None):
        return {"id": i, "session_id": 1, "course": "Pebble", "hole": f"Hole {hole}, par 4, {300 + hole} yards",
                "shot_number": n, "outcome": outcome}

    def segs(rows):
        return [[r["id"] for r in seg] for seg in stats_web._hole_segments(rows)]
    rows = [row(1, 2, 1), row(2, 2, 2), row(3, 3, 1), row(4, 2, 3, "gimme"), row(5, 3, 2, "holed")]
    assert segs(rows) == [[1, 2, 4], [3, 5]]
    # Put in a few holes on, it still goes back to the hole it finishes.
    rows = [row(1, 2, 1), row(2, 2, 2), row(3, 3, 1), row(4, 3, 2, "holed"), row(5, 4, 1), row(6, 2, 3, "gimme"),
            row(7, 4, 2, "holed")]
    assert segs(rows) == [[1, 2, 6], [3, 4], [5, 7]]
    # And so does one given the number of the putt before it.
    rows = [row(1, 2, 1), row(2, 2, 2), row(3, 3, 1), row(4, 2, 2, "gimme")]
    assert segs(rows) == [[1, 2, 4], [3]]
    # Partners on different tees: one hole, whatever its yards; and a number read late.
    rows = [row(1, 2, 1), {**row(2, 2, 2), "hole": "Hole 2, par 4, 260 yards"}]
    assert segs(rows) == [[1, 2]]
    rows = [{**row(1, 2, 1), "hole": "par 4, 302 yards"}, row(2, 2, 1), row(3, 2, 2)]
    assert segs(rows) == [[1, 2, 3]]


def test_an_unused_scramble_ball_into_a_penalty_area_isnt_scored_to_where_it_was_read_to_stop():
    r = {"hazard_x": None, "tags": '["out_of_bounds"]', "lie_before": "tee", "is_putt": 0, "to_pin_yards": 400.0,
         "outcome": None, "finish_yards": 15.0, "lie_after": "rough", "gimme_yards": None}
    assert stats_web._own_sg(r, None) is None
    assert stats_web._own_sg({**r, "tags": "[]"}, None) is not None
    assert stats_web._own_sg({**r, "tags": "[]", "track_penalty": 1}, None) is None
    # Its hazard entry is a penalty unless GSPro's track has it finish dry.
    assert stats_web._own_sg({**r, "tags": "[]", "hazard_x": 5.0}, None) is None
    assert stats_web._own_sg({**r, "tags": "[]", "hazard_x": 5.0, "track_penalty": 0}, None) is not None
    # Where its track stopped, from the cup: scored on the lie it was read to finish on, not water.
    r = {**r, "tags": "[]", "finish_yards": None, "lie_after": None, "track_finish": 15.0, "track_lie": None}
    assert stats_web._own_sg(r, None) is None
    assert stats_web._own_sg({**r, "track_lie": "rough"}, None) is not None
    assert stats_web._own_sg({**r, "track_lie": "water"}, None) is None


def test_an_unused_scramble_putt_missed_with_no_finish_read_is_scored_by_where_its_track_stopped(tmp_path):
    path, db = _db(tmp_path)
    _team_round(db, "scramble", {h: PARS[str(h)] for h in range(1, 10)})
    s = {"course": "Pebble", "hole": "Hole 1, par 4", "fmt": "scramble", "shared_ball": 1}
    _shot(db, "Ann", ts=1, club="DR", shot_number=1, lie_before="tee", to_pin_yards=400, finish_yards=150,
          lie_after="fairway", picked=1, **s)
    _shot(db, "Bob", ts=2, club="9I", shot_number=2, lie_before="fairway", to_pin_yards=150, finish_yards=5,
          lie_after="green", picked=1, **s)
    _shot(db, "Ann", ts=3, club="PT", shot_number=3, is_putt=1, lie_before="green", to_pin_yards=5,
          outcome="missed", picked=0, **s)
    _shot(db, "Bob", ts=4, club="PT", shot_number=3, is_putt=1, lie_before="green", to_pin_yards=5,
          outcome="holed", picked=1, **s)
    # (world metres, the cup at 100, 0, 50; the approach stopped 5 yd from it, 3 short and 4 above,
    # Ann's putt 1 m past)
    for sid, x, y in ((2, 100 - 3 / M_TO_YD, 4 / M_TO_YD), (3, 101.0, 0), (4, 100.0, 0)):
        db.execute("INSERT INTO shot_tracks (shot_id, gspro_shot_id, end_x, end_y, end_z, lie_after)"
                   " VALUES (?, ?, ?, ?, 50, 'green')", (sid, f"g{sid}", x, y))
    db.execute("INSERT INTO hole_layouts (session_id, ts, course, hole, pin_x, pin_y, pin_z)"
               " VALUES (1, 9, 'Pebble', 1, 100, 0, 50)")
    db.execute("INSERT INTO logged_pins (session_id, ts, x, y, z) VALUES (1, 0, 300, 0, 50)")
    db.commit()

    def ann():
        with stats_web.connect(path) as ro:
            return stats_web.summary(ro)["rounds"][0]["summary"]["players"][0]["sg"]["putting"]
    missed = ann()
    assert missed < 0
    # The cup is where the ball holed there stopped, at a pin GSPro logged; no other stroke need fit it.
    db.execute("UPDATE shots SET finish_yards = NULL WHERE id = 2")
    db.commit()
    assert ann() == missed
    # (a ball filed as holed away from any pin, an old round's pick-up: not the cup)
    db.execute("UPDATE shot_tracks SET end_x = 90 WHERE shot_id = 4")
    db.commit()
    assert ann() == 0.0
    # The pin GSPro logged for the hole, one the approach's finish fits; the ball holed there untracked too.
    db.execute("UPDATE shots SET finish_yards = 5 WHERE id = 2")
    db.commit()
    assert ann() == missed
    db.execute("DELETE FROM shot_tracks WHERE shot_id = 4")
    db.commit()
    assert ann() == missed
    # (the same pin read again, its last digits apart)
    db.execute("INSERT INTO logged_pins (session_id, ts, x, y, z) VALUES (1, 0, 100.051, 0, 50)")
    db.commit()
    assert ann() == missed
    # (an approach read as finishing at its gimme's radius doesn't say where the pin is)
    db.execute("UPDATE shots SET gimme_yards = 5 WHERE id = 4")
    db.commit()
    assert ann() == 0.0
    db.execute("UPDATE shots SET gimme_yards = NULL")
    # Two pins it fits, or none: not known, so not scored.
    db.execute("INSERT INTO logged_pins (session_id, ts, x, y, z) VALUES (1, 0, 100 - 6 / ?, 0, 50)", (M_TO_YD,))
    db.commit()
    assert ann() == 0.0
    db.execute("DELETE FROM logged_pins")
    db.execute("UPDATE hole_layouts SET pin_x = 110")
    db.commit()
    assert ann() == 0.0


def test_a_scramble_stroke_whose_ball_cant_be_told_stands_in_by_one_of_its_balls_as_no_partners():
    def row(i, n, picked=None, **kw):
        return {"id": i, "shot_number": n, "picked": picked, "outcome": None, "to_pin_yards": 100.0,
                "finish_yards": None, "lie_before": "fairway", "lie_after": None, **kw}
    hole = [row(1, 1, 1), row(2, 1, 0), row(3, 2), row(4, 2), row(5, 3, outcome="holed")]
    # Neither second ball's finish is known: the team's stroke 2 is still from where both were hit.
    ball, unsure = stats_web._scramble_ball(hole)
    assert [r["id"] for r in ball] == [1, 3, 5] and unsure == {3}
    hole[3]["finish_yards"] = 100.0
    ball, unsure = stats_web._scramble_ball(hole)
    assert [r["id"] for r in ball] == [1, 4, 5] and unsure == set()
    # A finish nowhere near where the next stroke was played from doesn't pick its ball.
    hole[3]["finish_yards"] = 250.0
    assert stats_web._scramble_ball(hole)[1] == {3}
    # Two balls that fit as well as each other: not told either.
    hole[2]["finish_yards"] = hole[3]["finish_yards"] = 100.0
    assert stats_web._scramble_ball(hole)[1] == {3}
    # A tap-in given the number of the stroke that earned it comes after that stroke.
    hole = [row(1, 1, 1), row(2, 2, 1, outcome="conceded"), row(3, 2, 0), row(4, 2, outcome="gimme")]
    assert [r["id"] for r in stats_web._scramble_ball(hole)[0]] == [1, 2, 4]


def test_a_lone_scramble_side_with_no_roster_takes_its_partners_from_its_shots(tmp_path):
    path, db = _db(tmp_path)
    _team_round(db, "scramble", {h: PARS[str(h)] for h in range(1, 10)})
    db.execute("UPDATE rounds SET players = NULL")
    s = {"course": "Pebble", "hole": "Hole 1, par 4", "fmt": "scramble", "shared_ball": 1}
    for i, who in enumerate(("Ann", "Bob")):
        _shot(db, who, ts=1 + i, club="DR", shot_number=1, lie_before="tee", to_pin_yards=400, finish_yards=150,
              lie_after="fairway", total_yards=250, picked=int(who == "Ann"), **s)
    _shot(db, "Ann", ts=3, club="9I", shot_number=2, lie_before="fairway", to_pin_yards=150, outcome="holed", **s)
    db.commit()
    with stats_web.connect(path) as ro:
        m = stats_web.summary(ro)["rounds"][0]["summary"]
    assert [p["name"] for p in m["players"]] == ["Ann", "Bob"] and m["sg"] is not None
    # Neither drive told as the one played: the team's stroke counts, but no ball of theirs is its best.
    db.execute("UPDATE shots SET picked = 0 WHERE shot_number = 1")
    db.commit()
    with stats_web.connect(path) as ro:
        m2 = stats_web.summary(ro)["rounds"][0]["summary"]
    assert m2["sg"]["off_tee"] == m["sg"]["off_tee"] and m2["best_shot"]["id"] == 3
    # (still the ball its partner hit: ranked among theirs)
    db.execute("UPDATE shots SET finish_yards = 330, lie_after = 'rough' WHERE id = 1")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.summary(ro)["rounds"][0]["summary"]["players"][0]["worst_shot"]["id"] == 1
    # Nothing in a round's ranked: its totals, no best nor worst.
    got = stats_web.round_sg_from({"cats": {"off_tee": [-0.5], "approach": [-0.2]}, "shots": 2,
                                   "best": None, "worst": None})
    assert got["best_shot"] is None and got["worst_shot"] is None
    # No one named on its shots: the team's still, with no partners.
    db.execute("UPDATE shots SET attributed = 0, player = 'unknown'")
    db.commit()
    with stats_web.connect(path) as ro:
        m = stats_web.summary(ro)["rounds"][0]["summary"]
    assert m["players"] == [] and m["sg"] is not None and "player" not in m["best_shot"]
    # A season from before GSPro's tracks were kept.
    db.execute("DROP TABLE shot_tracks")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.summary(ro)["rounds"][0]["summary"]["sg"] == m["sg"]


def test_a_partners_greens_are_the_shots_they_hit_at_the_green_in_regulation():
    def row(n, par=4, **kw):
        return {"hole": f"Hole 1, par {par}", "shot_number": n, "is_putt": 0, "lie_before": "fairway",
                "outcome": None, "lie_after": "rough", **kw}
    tries = lambda rows: stats_web._green_tries(rows, lambda x: x["lie_after"])
    # The par 4's second, on the green or not; the par 3's tee shot.
    assert tries([row(2, lie_after="green"), row(2), row(1, par=3, lie_before="tee")]) == [True, False, False]
    # A par 5 reached in two; not one short of it then (the third's the try), nor a putt or a chip on.
    assert tries([row(2, par=5, lie_after="green"), row(2, par=5), row(3, par=5, outcome="holed")]) == [True, True]
    assert tries([row(3, lie_after="green"), row(2, lie_before="green", lie_after="green"),
                  row(2, is_putt=1, lie_after="green")]) == []
    # Where it finished or started not known: not one; out of play, a miss.
    assert tries([row(2, lie_after=None), row(2, lie_after="penalty"), row(2, lie_before=None, lie_after="green")]) \
        == [False]


def test_a_team_holes_tap_in_numbered_as_the_putt_before_it_still_finishes_the_hole(tmp_path):
    path, db = _db(tmp_path)
    _team_round(db, "alternate", {h: PARS[str(h)] for h in range(1, 10)})
    s = {"course": "Pebble", "hole": "Hole 1, par 4", "fmt": "alternate", "shared_ball": 1}
    _shot(db, "Ann", ts=1, club="DR", shot_number=1, lie_before="tee", to_pin_yards=400, lie_after="rough",
          tags='["out_of_bounds"]', **s)
    _shot(db, "Bob", ts=2, club="DR", shot_number=3, lie_before="tee", to_pin_yards=400, finish_yards=150,
          lie_after="fairway", **s)
    _shot(db, "Ann", ts=3, club="9I", shot_number=4, lie_before="fairway", to_pin_yards=150, finish_yards=1,
          lie_after="green", **s)
    _shot(db, "Bob", ts=4, club="PT", shot_number=4, outcome="gimme", is_putt=1, lie_before="green", to_pin_yards=1,
          attributed=0, **s)
    db.execute("UPDATE shots SET lie_after = NULL WHERE id = 1")
    db.commit()
    with stats_web.connect(path) as ro:
        m = stats_web.summary(ro)["rounds"][0]["summary"]
    assert m["sg"] is not None and m["best_shot"]["id"] == 3
    # The drive out of bounds is a fairway missed, its lie unread or not.
    ann = m["players"][0]
    assert (ann["name"], ann["vs"][0]["label"], ann["vs"][0]["round"]) == ("Ann", "Fairways", 0.0)
    # Nor does a drop on the fairway make it one.
    db.execute("UPDATE shots SET lie_before = 'fairway' WHERE id = 2")
    db.commit()
    with stats_web.connect(path) as ro:
        ann = stats_web.summary(ro)["rounds"][0]["summary"]["players"][0]
    assert ann["vs"][0]["round"] == 0.0


def test_an_alternate_shot_round_gives_each_partner_the_strokes_they_hit_and_a_short_one_no_summary(tmp_path):
    path, db = _db(tmp_path)
    _team_round(db, "alternate", {h: PARS[str(h)] for h in range(1, 10)})
    s = {"course": "Pebble", "hole": "Hole 1, par 4", "fmt": "alternate", "shared_ball": 1}
    _shot(db, "Ann", ts=1, club="DR", shot_number=1, lie_before="tee", to_pin_yards=400, finish_yards=150,
          lie_after="fairway", total_yards=250, **s)
    _shot(db, "Bob", ts=2, club="9I", shot_number=2, lie_before="fairway", to_pin_yards=150, finish_yards=10,
          lie_after="green", **s)
    _shot(db, "Ann", ts=3, club="PT", shot_number=3, is_putt=1, lie_before="green", to_pin_yards=10, finish_yards=1,
          lie_after="green", **s)
    _shot(db, "Bob", ts=4, club="PT", shot_number=4, is_putt=1, lie_before="green", to_pin_yards=1, outcome="holed", **s)
    db.commit()
    with stats_web.connect(path) as ro:
        m = stats_web.summary(ro)["rounds"][0]["summary"]
    ann, bob = m["players"]
    assert ann["sg"]["total"] + bob["sg"]["total"] == pytest.approx(m["sg"]["total"], abs=0.02)
    assert {ann["best_shot"]["id"], ann["worst_shot"]["id"]} <= {1, 3}
    assert {bob["best_shot"]["id"], bob["worst_shot"]["id"]} <= {2, 4}
    # Bob hit no tee shot nor drive; the approach in regulation was his
    assert [(v["label"], v["round"]) for v in bob["vs"]] == [("Greens", 100.0)]
    # (its finish not read: where the team putted from next, but not past a stroke missing in between)
    db.execute("UPDATE shots SET lie_after = NULL WHERE id = 2")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.summary(ro)["rounds"][0]["summary"]["players"][1]["vs"][0]["round"] == 100.0
    db.execute("UPDATE shots SET shot_number = 5 WHERE id = 3")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.summary(ro)["rounds"][0]["summary"]["players"][1]["vs"] == []
    # (nor past one missing before a tap-in conceded, which may carry the number before it or its own)
    db.execute("UPDATE shots SET shot_number = 4, outcome = 'gimme' WHERE id = 3")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.summary(ro)["rounds"][0]["summary"]["players"][1]["vs"] == []
    for n in (2, 3):
        db.execute("UPDATE shots SET shot_number = ? WHERE id = 3", (n,))
        db.commit()
        with stats_web.connect(path) as ro:
            assert stats_web.summary(ro)["rounds"][0]["summary"]["players"][1]["vs"][0]["round"] == 100.0
    db.execute("UPDATE shots SET lie_after = 'green' WHERE id = 2")
    db.execute("UPDATE shots SET shot_number = 3, outcome = NULL WHERE id = 3")
    # A tee ball's lie not read is where the team played on from.
    db.execute("UPDATE shots SET lie_after = NULL WHERE id = 1")
    db.commit()
    with stats_web.connect(path) as ro:
        ann1 = stats_web.summary(ro)["rounds"][0]["summary"]["players"][0]
    assert ann1["vs"][0]["label"] == "Fairways" and ann1["vs"][0]["round"] == 100.0
    # A swing a shared profile made (not known to be Bob's) is the team's alone.
    db.execute("UPDATE shots SET attributed = 0 WHERE id = 4")
    db.commit()
    with stats_web.connect(path) as ro:
        m2 = stats_web.summary(ro)["rounds"][0]["summary"]
    bob2 = m2["players"][1]
    assert m2["sg"] == m["sg"] and 4 not in {s["id"] for s in (bob2["best_shot"], bob2["worst_shot"]) if s}
    assert all("player" not in m2[k] for k in ("best_shot", "worst_shot") if m2[k] and m2[k]["id"] == 4)
    db.execute("UPDATE rounds SET holes_played = 5")
    db.commit()
    with stats_web.connect(path) as ro:
        assert stats_web.summary(ro)["rounds"][0].get("summary") is None


def test_a_team_round_with_no_partners_on_record_still_gets_its_best_and_worst_holes(tmp_path):
    path, db = _db(tmp_path)
    _team_round(db, "scramble", {h: PARS[str(h)] for h in range(1, 10)} | {2: 3, 5: 6})
    db.execute("UPDATE rounds SET players = NULL")
    db.commit()
    with stats_web.connect(path) as ro:
        m = stats_web.summary(ro)["rounds"][0]["summary"]
    assert (m["best_hole"]["hole"], m["worst_hole"]["hole"], m["sg"], m["players"]) == (2, 5, None, [])


def test_an_eighteen_stopped_at_the_turn_reads_as_a_nine_and_a_later_quit_stays_a_quit(tmp_path):
    path, db = _db(tmp_path)
    for side, played in (("Ann", 9), ("Bob", 12)):
        db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, holes_played, complete)"
                   " VALUES (1, 100, '2026-10-01', 'Pebble', ?, 18, ?, 0)", (side, played))
    db.commit()
    with stats_web.connect(path) as ro:
        got = {r["side"]: (r["played"], r["holes"], r["complete"]) for r in stats_web.rounds(ro)}
    assert got == {"Ann": (9, 9, True), "Bob": (12, 18, False)}


def test_three_putts_by_first_putt_length_leave_out_scramble_holes(tmp_path):
    path, db = _db(tmp_path)
    ts = iter(range(1000))

    def hole(n, feet, putts, **kw):
        for i in range(putts):
            _shot(db, "Ann", ts=next(ts), course="Pebble", hole=f"Hole {n}, par 4", is_putt=1, lie_before="green",
                  to_pin_yards=(feet if i == 0 else 1) / 3, **kw)

    hole(1, 35, 3)
    hole(2, 33, 2)
    hole(3, 5, 1)
    hole(4, 35, 3, fmt="scramble", shared_ball=1)
    db.commit()
    with stats_web.connect(path) as ro:
        t = stats_web.three_putts(ro, "Ann")
    assert t["three_putts"] == [1, 3]
    bands = {b["range"]: (b["three_putts"], b["holes"]) for b in t["three_putting"]}
    assert bands["30-40 ft"] == (1, 2) and bands["0-10 ft"] == (0, 1)


def test_a_holes_three_putts_count_within_each_context_and_across_them_with_all(tmp_path):
    path, db = _db(tmp_path)
    for ts, league in ((1, 1), (2, 1), (3, 0)):   # two league putts, then a practice one, on the same hole
        _shot(db, "Ann", ts=ts, course="Pebble", hole="Hole 1, par 4", is_putt=1, lie_before="green",
              to_pin_yards=5.0, is_league=league)
    db.commit()
    with stats_web.connect(path) as ro:
        got = {c: stats_web.three_putts(ro, "Ann", c)["three_putts"] for c in ("league", "practice", None)}
    assert got == {"league": [0, 1], "practice": [0, 1], None: [1, 1]}


def test_the_pages_league_average_rounds_like_pythons_own_numbers():
    """A pooled figure (the page's pyRound) and a player's own (Python's round) must agree, or a tie
    shows as a win: 49/20 is 2.45 as a float just under, 2.5 in Python; 26/32 -> 81.25% -> 81.2."""
    import random
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fn = re.search(r"const pyRound = .*?\n};\n", page, re.S).group(0)
    rng = random.Random(1)
    cases = [(49, 20, 1), (2600, 32, 1), (5, 2, 0), (7, 2, 0), (-5, 2, 0), (-1, 4, 1)] + [
        (rng.randint(-3000, 3000), rng.choice([2, 4, 8, 20, 40, rng.randint(1, 400)]), rng.choice([0, 1, 2]))
        for _ in range(3000)]
    script = fn + "console.log(JSON.stringify(%s.map(([a, b, d]) => pyRound(a / b, d))))" % json.dumps(cases)
    # on stdin: Windows caps a command line at 32k characters
    got = json.loads(subprocess.run([node], input=script, capture_output=True, text=True, check=True).stdout)
    assert got == [round(a / b, d) for a, b, d in cases]


def test_the_local_page_plays_the_round_videos_kept_on_the_pc(tmp_path):
    import time

    from commentator.local_video import LocalRecorder

    path, _ = _db(tmp_path)
    videos = tmp_path / "recordings"
    rec = LocalRecorder(videos, 14)
    since = round(time.time()) - 3600
    rec.begin("20261016-190000-abcdef", since)
    rec.rec["shots"] = True
    for i in range(16):
        rec.add(b"seg%02d" % i, 4.0)
    rec.end()
    rec.begin("20261016-210000-fedcba", since + 7200)              # still recording
    asked = []
    server = stats_web.make_server(path, port=0, site=tmp_path / "site", videos=lambda: (videos, 14),
                                   video_deleted=lambda r: asked.append((r["session"], r["since"], r["ended"])))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/live"

    def delete(session, body=b'{"confirm": true}'):
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/recordings/{session}/delete",
                                     data=body, headers={"Content-Type": "application/json"})
        try:
            return urllib.request.urlopen(req).status
        except urllib.error.HTTPError as e:
            return e.code
    try:
        index = json.loads(urllib.request.urlopen(base + "/recordings.json").read())
        assert index["keep_days"] == 14 and [r["session"] for r in index["recordings"]][1:] == ["20261016-190000-abcdef"]
        assert "segments" not in index["recordings"][1] and index["recordings"][1]["ended"] == since + 64
        full = urllib.request.urlopen(base + "/s/20261016-190000-abcdef/full.m3u8").read().decode()
        assert full.count("#EXTINF:4.000,") == 16 and "seg15.ts" in full and full.rstrip().endswith("#EXT-X-ENDLIST")
        assert urllib.request.urlopen(base + "/s/20261016-190000-abcdef/seg3.ts").read() == b"seg03"
        for bad in ("/s/20261016-190000-abcdef/seg16.ts", "/s/..%2F..%2Fseason.db/full.m3u8", "/clips.json"):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + bad)
            assert e.value.code == 404
        assert delete("20261016-190000-abcdef", b"{}") == 400                 # the page asks first
        assert delete("20261016-210000-fedcba") == 400                         # still recording
        assert delete("20261016-190000-000000") == 404 and delete("..%2F..%2Fseason") == 404 and not asked
        assert delete("20261016-190000-abcdef") == 200
        assert asked == [("20261016-190000-abcdef", since, since + 64)]        # the bucket's copy goes too
        assert not (videos / "20261016-190000-abcdef.ts").exists() and not (videos / "20261016-190000-abcdef.json").exists()
        index = json.loads(urllib.request.urlopen(base + "/recordings.json").read())
        assert [r["session"] for r in index["recordings"]] == ["20261016-210000-fedcba"]
    finally:
        server.shutdown()
        server.server_close()


def test_the_recap_player_times_its_lines_over_the_clips():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nfunction recapPlayer\(.*?\n}\n", page, re.S).group(0)
    body = {"week": 6, "course": "Test Links", "rows": [{"name": "Aces", "net": -5, "place": 1, "tied": False, "points": 70}],
            "standings": [{"name": "Aces", "points": 70, "place": 1, "was": 3}, {"name": "Duffers", "points": 70, "place": 1, "was": 1}],
            "intro": [{"text": "i1", "audio": "a/0.wav"}, {"text": "i2", "audio": "a/1.wav"}],
            "clips": [{"at": 0, "lines": [{"text": "c1", "at": 1.5, "audio": "a/2.wav"}, {"text": "c2", "at": 4, "audio": "a/3.wav"},
                                          {"text": "c2b", "at": 10.5, "audio": "a/3b.wav"}]},
                      {"at": 10, "board": {"thru": 4, "rows": [{"place": 1, "tied": False, "name": "Aces", "net": -3, "on": True}]},
                       "lines": [{"text": "c3", "at": 11.5, "audio": "a/4.wav"}, {"text": "c4", "at": 30, "audio": "a/5.wav"}]}],
            "outro": [{"text": "o1", "audio": "a/6.wav"}]}
    script = """
const esc = s => String(s), toPar = n => String(n), state = {};
const on = o => { o.ev = {}; o.addEventListener = (k, f) => (o.ev[k] ||= []).push(f); o.fire = k => (o.ev[k] || []).forEach(f => f({ target: o.t })); return o; };
// A frame of the recording with black bars in it, 8 of 160 columns each side.
const frame = new Uint8ClampedArray(160 * 90 * 4).map((_, i) => (i / 4 %% 160 < 8 || i / 4 %% 160 >= 152) ? 0 : 200);
const document = { createElement: () => on({ classList: { toggle() {} }, style: { setProperty(k, v) { this[k] = v; } },
  getContext: () => ({ drawImage() {}, getImageData: () => ({ data: frame }) }) }) };
const saved = {}, store = { get: k => saved[k] ?? null, set: (k, v) => { saved[k] = v; } };
const heard = [], log = [];
let audio;
class Audio { constructor() { audio = on(this); this.paused = true; }
  play() { this.paused = false; heard.push(this.src.split("/").pop()); return Promise.resolve(); }
  pause() { this.paused = true; } removeAttribute() {} }
const video = on({ currentTime: 0, paused: true, muted: true, readyState: 4, clientWidth: 1000, clientHeight: 562.5, videoWidth: 1600, videoHeight: 900,
  play() { this.paused = false; log.push("play@" + this.currentTime); return Promise.resolve(); },
  pause() { this.paused = true; log.push("pause@" + this.currentTime); this.fire("pause"); } });
const BODY = %s;
const fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve(BODY) });
const me = { video }; let player = me;
%s
recapPlayer(me, "2026-12-06-w6");
const at = t => { video.currentTime = t; video.fire("timeupdate"); };
setTimeout(() => {
  const r = me.recap, start = r.card.innerHTML.includes("Play recap");
  r.card.t = { dataset: { recapplay: "1" } }; r.card.fire("click");
  audio.fire("ended");             // i1 -> i2
  audio.fire("ended");             // i2 -> the clips
  const playing = r.phase;
  at(1); at(1.6);                  // c1 due
  const boards = [r.board.hidden];  // no board on the first hole's clip
  at(4.2);                         // c2 due while c1 still going: the video holds
  const held = video.paused;
  audio.fire("ended");             // c1 done -> the video goes on, c2 plays
  at(10.1);                        // c2 still going into the next clip: the video holds
  audio.fire("ended");             // c2 done -> c2b, due later but its clip is over: still held
  const stillHeld = video.paused;
  audio.fire("ended");             // c2b done -> the next clip
  at(11.6);                        // c3, still going as the video ends (a pause, then the end)
  boards.push(r.board.hidden, r.board.innerHTML.includes("thru 4") && r.board.innerHTML.includes('class="on"'));
  const fit = [r.board.style["--px"], r.board.style["--in"]];   // in from the recording's own bars
  r.body.clips[1].burned = true; at(11.7); const drawnIn = r.board.hidden; r.body.clips[1].burned = false; at(11.6);
  at(16.5); boards.push(r.board.hidden); at(11.6);
  video.ended = true; video.pause(); video.fire("ended");
  const tail = [audio.paused, r.phase];
  audio.fire("ended");             // c3 done: c4, which the video ended before, still plays
  audio.fire("ended");             // then the outro
  const outro = r.card.innerHTML.includes("Standings") && (r.card.innerHTML.match(/<td>T1<\\/td>/g) || []).length === 2;
  boards.push(r.board.hidden);
  audio.fire("ended");
  console.log(JSON.stringify({ drawnIn, fit, boards, stillHeld, start, playing, held, heard, log, tail, outro, done: r.phase, again: r.card.innerHTML.includes("Watch again") }));
}, 0);
""" % (json.dumps(body), fns)
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    # A seek into the next clip mid-line: the line's left behind, and the video goes on (its timeupdate
    # comes before the seeked, the line looking past its clip then).
    seek = script[:script.index("setTimeout(")] + """setTimeout(() => {
  const r = me.recap; r.card.t = { dataset: { recapplay: "1" } }; r.card.fire("click");
  audio.fire("ended"); audio.fire("ended");
  at(1.6);
  video.seeking = true; at(12); video.seeking = false; video.fire("seeked");
  const after = [video.paused, audio.paused, r.line];
  at(12.3);                        // c3
  video.ended = true; video.fire("ended");
  video.ended = false; video.seeking = true; at(1); video.seeking = false; video.fire("seeked");
  at(1.6); audio.fire("ended");    // back to c1, the video going on from there
  console.log(JSON.stringify({ after, heard, back: [r.phase, video.paused] }));
}, 0);"""
    sought = json.loads(subprocess.run([node], input=seek, capture_output=True, encoding="utf-8", check=True).stdout)
    # A line that won't load (its play rejected, and an error) is skipped once, not twice.
    bad = script[:script.index("setTimeout(")].replace("play() { this.paused = false;",
        "play() { if (this.src.endsWith('/0.wav')) { this.error = {}; queueMicrotask(() => this.fire('error')); return Promise.reject(new Error('x')); }"
        " this.error = null; this.paused = false;", 1) + """setTimeout(() => {
  const r = me.recap; r.card.t = { dataset: { recapplay: "1" } }; r.card.fire("click");
  setTimeout(() => console.log(JSON.stringify([r.phase, r.line && r.line.text])), 0);
}, 0);"""
    assert json.loads(subprocess.run([node], input=bad, capture_output=True, encoding="utf-8", check=True).stdout) == ["intro", "i2"]
    # A play the video's buffering cuts off (its pause aborting it): the line's still going, picked up after.
    cut = script[:script.index("setTimeout(")].replace("play() { this.paused = false;",
        "play() { if (this.src.endsWith('/2.wav') && !this.once) { this.once = true; const e = new Error('x'); e.name = 'AbortError';"
        " return Promise.reject(e); } this.paused = false;", 1) + """setTimeout(() => {
  const r = me.recap; r.card.t = { dataset: { recapplay: "1" } }; r.card.fire("click");
  audio.fire("ended"); audio.fire("ended");
  at(1.6);
  setTimeout(() => { video.fire("playing"); console.log(JSON.stringify([r.line && r.line.text, audio.paused])); }, 0);
}, 0);"""
    assert json.loads(subprocess.run([node], input=cut, capture_output=True, encoding="utf-8", check=True).stdout) == ["c1", False]
    # One that fails resumed at the video's end: skipped once, the next line still heard out.
    end = script[:script.index("setTimeout(")].replace("play() { this.paused = false;",
        "play() { if (this.src.endsWith('/4.wav') && this.again) { this.error = {}; queueMicrotask(() => this.fire('error'));"
        " return Promise.reject(new Error('x')); } if (this.src.endsWith('/4.wav')) this.again = true; this.error = null; this.paused = false;", 1) + """setTimeout(() => {
  const r = me.recap; r.card.t = { dataset: { recapplay: "1" } }; r.card.fire("click");
  audio.fire("ended"); audio.fire("ended");
  at(1.6); audio.fire("ended"); at(4.2); audio.fire("ended"); at(10.6); audio.fire("ended");
  at(11.6); audio.paused = true; video.ended = true; video.fire("ended");
  setTimeout(() => console.log(JSON.stringify([r.phase, r.line && r.line.text])), 0);
}, 0);"""
    assert json.loads(subprocess.run([node], input=end, capture_output=True, encoding="utf-8", check=True).stdout) == ["clips", "c4"]
    # Subtitles off till the CC button's tapped (and remembered). The video's mute and volume are the
    # commentary's, its own sound going nowhere: unmuted from the Play tap.
    sub = script[:script.index("setTimeout(")].replace("const BODY", "const window = { AudioContext: class { createMediaElementSource(v) { routed.push(v); } close() { routed.push('closed'); return Promise.resolve(); } } }, routed = [];\nconst BODY", 1) + """setTimeout(() => {
  const r = me.recap; r.card.t = { dataset: { recapplay: "1" } }; r.card.fire("click");
  const off = r.cap.hidden;
  r.cc.fire("click");
  const shown = [r.cap.hidden, store.get("recapSubs")];
  const unmuted = [routed.length, video.muted, audio.muted];
  video.muted = true; video.volume = 0.5; video.fire("volumechange");
  // A 16:9 picture in a wide, short player: the board's kept off the bars either side.
  Object.assign(video, { clientWidth: 1000, clientHeight: 400, videoWidth: 1600, videoHeight: 900 }); video.fire("loadedmetadata");
  const fit = [r.board.style["--px"], r.board.style["--py"], r.board.style["--in"]];
  r.stop();
  console.log(JSON.stringify({ off, shown, unmuted, muted: [audio.muted, audio.volume], closed: routed.length === 2 && routed[1], fit }));
}, 0);"""
    assert json.loads(subprocess.run([node], input=sub, capture_output=True, encoding="utf-8", check=True).stdout) == \
        {"off": True, "shown": [False, "1"], "unmuted": [1, False, None], "muted": [True, 0.5], "closed": "closed",
         "fit": ["144.44444444444446px", "0px", "28px"]}
    assert sought["after"] == [False, True, None] and sought["heard"] == ["0.wav", "1.wav", "2.wav", "4.wav", "2.wav"]
    assert sought["back"] == ["clips", False]
    assert got["start"] and got["playing"] == "clips" and got["held"] and got["outro"] and got["again"]
    assert got["heard"] == ["0.wav", "1.wav", "2.wav", "3.wav", "3b.wav", "4.wav", "5.wav", "6.wav"]
    assert got["log"] == ["play@0", "pause@4.2", "play@4.2", "pause@10.1", "play@10.1", "pause@11.6"] and got["done"] == "done"
    assert got["tail"] == [False, "clips"] and got["stillHeld"]
    # The net board's up through a clip with one (from the second hole on), gone in the outro.
    assert got["boards"] == [True, False, True, False, True] and got["fit"] == ["50px", "36px"]
    assert got["drawnIn"]   # a board drawn into the video isn't drawn over it again


def test_a_recap_with_its_cards_in_the_video_plays_them_as_its_first_and_last_clips():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nfunction recapPlayer\(.*?\n}\n", page, re.S).group(0)
    body = {"week": 6, "cards": True, "rows": [{"name": "Aces", "net": -5, "place": 1, "tied": False}],
            "standings": [{"name": "Aces", "points": 70, "place": 1, "was": 1}], "intro": [], "outro": [],
            "clips": [{"at": 0, "card": "intro", "lines": [{"text": "i1", "at": 0.8, "audio": "a/0.wav"}]},
                      {"at": 6, "lines": [{"text": "c1", "at": 7.5, "audio": "a/1.wav"}]},
                      {"at": 16, "card": "outro", "lines": [{"text": "o1", "at": 16.8, "audio": "a/2.wav"}]}]}
    script = """
const esc = s => String(s), toPar = n => String(n), state = {};
const on = o => { o.ev = {}; o.addEventListener = (k, f) => (o.ev[k] ||= []).push(f); o.fire = k => (o.ev[k] || []).forEach(f => f({ target: o.t })); return o; };
const document = { createElement: () => on({ classList: { toggle() {} }, style: { setProperty() {} } }) };
const store = { get: () => null, set() {} };
const heard = [];
let audio;
class Audio { constructor() { audio = on(this); this.paused = true; }
  play() { this.paused = false; heard.push(this.src.split("/").pop()); return Promise.resolve(); }
  pause() { this.paused = true; } removeAttribute() {} }
const video = on({ currentTime: 0, paused: true, muted: true, readyState: 4, clientWidth: 0, clientHeight: 0,
  play() { this.paused = false; return Promise.resolve(); }, pause() { this.paused = true; this.fire("pause"); } });
const BODY = %s;
const fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve(BODY) });
const me = { video }; let player = me;
%s
recapPlayer(me, "2026-12-06-w6");
const at = t => { video.currentTime = t; video.fire("timeupdate"); };
setTimeout(() => {
  const r = me.recap; r.card.t = { dataset: { recapplay: "1" } }; r.card.fire("click");
  const straight = [r.phase, video.paused, r.card.hidden, heard.length];   // into the video, no card over it, its line from the tap
  at(0.9); audio.fire("ended");                               // the intro's line, over its card
  at(7.6); audio.fire("ended");
  video.seeking = true; at(0); video.seeking = false; video.fire("seeked");   // back to the start
  at(0.9); audio.fire("ended");                               // the intro again
  at(7.6); audio.fire("ended");
  at(16.9); audio.fire("ended");                              // the outro's, over the standings
  video.ended = true; video.fire("ended");
  console.log(JSON.stringify({ straight, heard, done: r.phase, again: r.card.innerHTML.includes("Watch again") }));
}, 0);
""" % (json.dumps(body), fns)
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == {"straight": ["clips", False, True, 1], "heard": ["0.wav", "1.wav", "0.wav", "1.wav", "2.wav"], "done": "done", "again": True}


def test_a_browser_that_hands_out_a_new_subscription_leaves_only_its_newest_on_the_server():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = "".join(re.search(pat, page, re.S).group(0) for pat in (
        r"\nconst store = .*?\n.*?\n", r"\nconst PUSH_URL = .*?\n", r"\nconst ALERT_TOPICS = .*?\]\];\n",
        r"\nconst offers = .*?\n", r"\nconst pushable = .*?\n", r"\nconst keyBytes = .*?\n", r"\nconst sameKey = .*?\n",
        r"\nasync function postPush\(.*?\n}\n", r"\nconst SUB_AT = .*?\nasync function dropOldSub\(.*?\n}\n",
        r"\nconst within = .*?\n.*?\n", r"\nasync function pushReg\(.*?\n}\n", r"\nfunction setAlerts\(.*?\n}\n",
        r"\nasync function initApp\(.*?\n}\n"))
    script = """
const saved = {}, localStorage = { getItem: k => k in saved ? saved[k] : null, setItem: (k, v) => { saved[k] = v; },
                                   removeItem: k => { delete saved[k]; } };
const server = {}, KEY = "BBm6XXZx_ik9T4vgplIZkwQBKe9LounzxozFZQGTVegsTecCtK8KifzSGtIIZ9PXzVramYKNrkB7LRxZ-rfHq0s";
async function fetch(url, opts) {
  if (!opts || opts.method !== "POST") return { ok: true, json: async () => ({ key: KEY }) };
  const { subscription, topics } = JSON.parse(opts.body);
  if (topics.length) server[subscription.endpoint] = topics; else delete server[subscription.endpoint];
  return { ok: true, json: async () => ({ topics }) };
}
// Like the Firefox the alerts came from: its subscription doesn't give back its key, so each one is replaced.
let n = 0, current = null;
const mint = () => { const s = { endpoint: "https://updates.push.services.mozilla.com/wpush/v2/" + ++n,
  options: { applicationServerKey: null }, toJSON() { return { endpoint: this.endpoint }; },
  unsubscribe: async () => { current = null; } }; return s; };
const reg = { pushManager: { getSubscription: async () => current, subscribe: async () => (current = mint()) } };
const navigator = { serviceWorker: { register: async () => reg, ready: Promise.resolve(reg) } };
const window = { PushManager: 1, Notification: 1 }, Notification = { permission: "granted" };
const app = { key: KEY, offered: null, topics: [], changes: 0 }, drawAppPanel = () => {}, drawAppBtn = () => {};
""" + fns + """
(async () => {
  const seen = [];
  const loaded = async () => {
    await initApp();
    for (let i = 0; i < 100 && !saved[SUB_AT]; i++) await new Promise(r => setTimeout(r, 1));
  };
  // Signed up before the page remembered what it sent: replaced on loading, and the old one turned off.
  current = mint(); server[current.endpoint] = ["round"]; saved["roundlocker.alerts"] = '["round"]';
  await loaded();
  seen.push(Object.entries(server));
  for (const topics of [["round"], ["round", "record"], ["round", "record", "live"]]) {
    await setAlerts(topics);
    seen.push(Object.keys(server).length);
  }
  // Loaded again: the page sends its subscription, as the server may not have it.
  for (const k in server) delete server[k];
  delete saved[SUB_AT];
  await loaded();
  seen.push(Object.values(server));
  await setAlerts([]);
  seen.push(Object.keys(server).length, saved);
  console.log(JSON.stringify(seen));
  process.exit();   // past the page's timeouts
})();"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == [[["https://updates.push.services.mozilla.com/wpush/v2/2", ["round"]]], 1, 1, 1,
                   [["round", "record", "live"]], 0, {}]


def test_what_a_browser_kept_before_the_rename_moves_over_and_its_alerts_stay_on():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = "".join(re.search(pat, page, re.S).group(0) for pat in (
        r"\nconst store = .*?\n.*?\n", r"\nfunction moveOldKeys\(.*?\n}\n", r"\nconst PUSH_URL = .*?\n",
        r"\nconst ALERT_TOPICS = .*?\]\];\n", r"\nconst offers = .*?\n", r"\nconst pushable = .*?\n",
        r"\nconst keyBytes = .*?\n", r"\nconst sameKey = .*?\n", r"\nasync function postPush\(.*?\n}\n",
        r"\nconst SUB_AT = .*?\nasync function dropOldSub\(.*?\n}\n", r"\nconst within = .*?\n.*?\n",
        r"\nasync function pushReg\(.*?\n}\n", r"\nfunction setAlerts\(.*?\n}\n", r"\nasync function initApp\(.*?\n}\n"))
    script = """
const saved = {
  "shotcast.alerts": '["round"]', "shotcast.alerts.sub": "https://push.example/1", "shotcast.seen": "5",
  "shotcast.news": "1.0", "roundlocker.news": "2.0", "chatName": "Al" };
const localStorage = { getItem: k => k in saved ? saved[k] : null, setItem: (k, v) => { saved[k] = v; },
                       removeItem: k => { delete saved[k]; }, key: i => Object.keys(saved)[i] ?? null,
                       get length() { return Object.keys(saved).length; } };
const posted = [], KEY = "BBm6XXZx_ik9T4vgplIZkwQBKe9LounzxozFZQGTVegsTecCtK8KifzSGtIIZ9PXzVramYKNrkB7LRxZ-rfHq0s";
async function fetch(url, opts) {
  if (opts && opts.method === "POST") posted.push(JSON.parse(opts.body));
  return { ok: true, json: async () => ({ key: KEY }) };
}
""" + fns + """
// The subscription the browser has had all along, made with this booth's key.
const current = { endpoint: "https://push.example/1", options: { applicationServerKey: keyBytes(KEY).buffer },
                  toJSON() { return { endpoint: this.endpoint }; }, unsubscribe: async () => { throw new Error("no"); } };
const reg = { pushManager: { getSubscription: async () => current, subscribe: async () => { throw new Error("no"); } } };
const navigator = { serviceWorker: { register: async () => reg, ready: Promise.resolve(reg) } };
const window = { PushManager: 1, Notification: 1 }, Notification = { permission: "granted" };
const app = { key: KEY, offered: null, topics: [], changes: 0 }, drawAppPanel = () => {}, drawAppBtn = () => {};
(async () => {
  moveOldKeys();
  const moved = { ...saved };
  moveOldKeys();   // (again: nothing more to do)
  await initApp();
  await new Promise(r => setTimeout(r, 10));
  console.log(JSON.stringify([moved, saved, app.topics, posted]));
  process.exit();
})();"""
    moved, after, topics, posted = json.loads(
        subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert moved == after == {"roundlocker.alerts": '["round"]', "roundlocker.alerts.sub": "https://push.example/1",
                              "roundlocker.seen": "5", "roundlocker.news": "2.0", "chatName": "Al"}
    assert topics == ["round"] and posted == []   # (its alerts stay on, as they were: nothing sent again)


def test_alerts_in_another_sites_iframe_point_to_the_page_in_its_own_tab():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nconst esc = .*?\n", page).group(0) \
        + re.search(r"\nfunction framed\(.*?\n}\n", page, re.S).group(0) \
        + re.search(r"\nfunction drawAppPanel\(.*?\n}\n", page, re.S).group(0)
    script = """
const location = {origin: "https://x.cloudfront.net", href: "https://x.cloudfront.net/#home?player="};
const self = {}, box = {innerHTML: ""}, $ = () => box, siteTitle = () => "RoundLocker", isIOS = () => true;
let top = self;
const window = {self, get top() { return top; }};
""" + fns + """
const seen = [];
const panel = () => { drawAppPanel(); return box.innerHTML.includes('href="https://x.cloudfront.net/#home?player="'); };
seen.push(framed());
top = {location: {origin: "https://x.cloudfront.net"}}; seen.push(framed());
top = {get location() { throw new Error("cross-origin"); }}; seen.push(framed(), panel());
console.log(JSON.stringify(seen));"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == [False, False, True, True]


def test_the_home_tabs_league_arrows_step_through_due_dates():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = "".join(re.search(pat, page, re.S).group(0) for pat in (
        r"\nfunction leagueDate\(.*?\n}\n", r"\nconst andList = .*?\n", r"\nfunction leagueNav\(.*?\n}\n",
        r"\nfunction ctpCard\(.*?\n}\n"))
    ctp = lambda h: {"prize": 5, "holes": [{"hole": h, "player": "Ann", "distance": "9 feet"}]}
    lg = {"current": 1, "dates": [
        {"date": "2026-12-06", "weeks": [{"week": 1, "rows": [], "ctp": ctp(3)}, {"week": 2, "rows": [], "ctp": ctp(14)}]},
        {"date": "2026-12-13", "weeks": [{"week": 3, "rows": [], "ctp": ctp(8)}]}]}
    script = "const esc = s => String(s), state = {};" + _units_js(page) + fns + f"const lg = {json.dumps(lg)};" + """
const seen = [];
for (const at of [null, 0, -3, 9]) {
  state.leagueAt = at;
  const d = leagueDate(lg), nav = leagueNav(lg, d);
  seen.push([d.weeks.map(w => w.week), nav.includes('data-lgstep="-1" title="Earlier weeks" aria-label="Earlier weeks" disabled'),
             nav.includes('data-lgstep="1" title="Later weeks" aria-label="Later weeks" disabled'), nav.replace(/<[^>]+>/g, "")]);
}
state.leagueAt = 0;
const two = ctpCard(leagueDate(lg).weeks);
seen.push([two.includes("<th>Week</th>"), (two.match(/<tr>|<tr /g) || []).length, two.includes("weeks 1 & 2 · $5 a hole")]);
seen.push(leagueDate({week: {week: 4, deadline: "2026-12-20", rows: []}}).weeks.map(w => w.week));
console.log(JSON.stringify(seen));
"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got[:4] == [[[3], False, True, "‹Week 3 due Sun, Dec 13›"],
                       [[1, 2], True, False, "‹Weeks 1 & 2 due Sun, Dec 6›"],
                       [[1, 2], True, False, "‹Weeks 1 & 2 due Sun, Dec 6›"],
                       [[3], False, True, "‹Week 3 due Sun, Dec 13›"]]
    assert got[4] == [True, 3, True]       # the header row and a hole from each week
    assert got[5] == [4]                   # a league.json from before dates: its one week


def test_the_home_tab_links_only_the_shown_dates_recaps():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = "".join(re.search(pat, page, re.S).group(0) for pat in (
        r"\nconst recapList = .*?\n", r"\nconst recapBtn = .*?\n", r"\nconst weekRecaps = .*?\n};\n"))
    recaps = {"2026-12-06-w1": {"week": 1, "end_date": "2026-12-06", "built": "a"},
              "2026-12-06-w2": {"week": 2, "end_date": "2026-12-06", "built": "b"}}
    script = "const esc = s => String(s);" + f"const state = {{recaps: {json.dumps(recaps)}}};" + fns + """
const keys = h => [...h.matchAll(/data-recap="([^"]+)"/g)].map(m => m[1]);
console.log(JSON.stringify([keys(weekRecaps({date: "2026-12-06", weeks: [{week: 1}, {week: 2}]})),
                            weekRecaps({date: "2027-01-03", weeks: [{week: 3}, {week: 4}]}), weekRecaps(null)]));
"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    # Weeks 3 and 4, not recapped yet: no link, not the latest week's.
    assert got == [["2026-12-06-w2", "2026-12-06-w1"], "", ""]


def test_the_pages_tab_switch_leaves_a_back_entry():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nfunction remember\(.*?\n}\n", page, re.S).group(0) \
        + re.search(r"\nfunction switchTab\(.*?\n}\n", page, re.S).group(0)
    script = """
const state = {tab: "home"}, stack = [{hash: "#home?", st: null}];
const location = {get hash() { return stack[stack.length - 1].hash; }};
const history = {replaceState: (st, _, h) => { stack[stack.length - 1] = {hash: h, st}; },
                 pushState: (st, _, h) => stack.push({hash: h, st})};
const scrollY = 300, window = {scrollTo() {}}, box = {getBoundingClientRect: () => ({top: 0, bottom: 0})};
const $ = () => box, showTabs = () => {}, render = () => history.replaceState(null, "", "#" + state.tab + "?");
""" + fns + """
const seen = [];
switchTab("schedule"); seen.push(stack.map(e => e.hash), stack[0].st);
switchTab("schedule"); seen.push(stack.length);   // the tab already shown: no entry
console.log(JSON.stringify(seen));"""
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got == [["#home?", "#schedule?"], {"y": 300}, 2]


def test_the_pages_watch_links_and_next_shot_go_to_a_second_before_each_swing_shows():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = (re.search(r"\nconst WATCH_LEAD = .*?\nfunction videoAt\(.*?\n}\n", page, re.S).group(0)
           + re.search(r"\nfunction loadMarks\(.*?\nfunction showNext\(.*?\n}\n", page, re.S).group(0))
    # A stream from 1000; shots logged at 1010, 1030 and 1031 (a mulligan), each on it 5 s later.
    script = ("const state = { vods: [{ session: 's', since: 1000, ended: 2000 }] }; let site = { version: 'v1' };"
              "const queryShotTimes = async (lo, hi) => [1010, 1030, 1031].filter(t => t >= lo && t <= hi);"
              + fns +
              "const me = { video: { currentTime: 0 } }; let player = me;"
              "loadMarks(me, state.vods[0]); setTimeout(() => { const seen = [];"
              " for (const t of [0, 14, 14.6, 20, 36]) { me.video.currentTime = t; seen.push([nextMark(me) ?? null, prevMark(me) ?? null]); }"
              " console.log(JSON.stringify([videoAt(1010), me.marks, seen])); }, 10);")
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    # Previous shot: none before the first; 2 s into a shot it's back to its start, before then the one before.
    assert got == [{"session": "s", "at": 14}, [14, 34, 35], [[14, None], [34, None], [34, None], [34, 14], [None, 34]]]


def test_an_alerts_watch_link_plays_its_shot_once_the_videos_are_known():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = (re.search(r"\nconst WATCH_LEAD = .*?\nfunction shotVideo\(.*?\n}\n", page, re.S).group(0)
           + re.search(r"\nfunction watchNow\(.*?\n}\n", page, re.S).group(0))
    # A stream from 1000 to 2000, and a record clip for shot 7.
    script = ("const state = { vods: [{ session: 's', since: 1000, ended: 2000 }], clips: { 7: { at: 3 } } };"
              "const opened = []; const openVideo = w => opened.push(w); const setTimeout = f => f();"
              + fns +
              "state.watch = {}; watchNow(1010, 7); const early = [opened.length, !!state.watch];"
              "state.extrasIn = true; watchNow(1010, 7); watchNow(1010); watchNow(5000);"
              "console.log(JSON.stringify([early, opened, state.watch]));")
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    # Nothing until the videos are known; then the record clip, else the round's video, else nothing.
    assert got == [[0, True], [{"clip": "7", "at": 3}, {"session": "s", "at": 14}], None]


def test_a_rounds_strokes_gained_split_over_two_nights_adds_up_to_the_same_summary():
    rnd = random.Random(7)
    for _ in range(200):
        shots = [{"id": i, "sg": rnd.choice([-0.31, -0.1, 0.0, 0.07, 0.31, 0.1 + 0.2]), "cat": rnd.choice(["putting", "approach"])}
                 for i in range(rnd.randint(1, 12))]

        def totals(part):
            out = {}
            stats_web.add_round_sg(out, {(1, "Ann"): {"cats": {}, "shots": 0, "best": None, "worst": None}})
            for s in part:
                stats_web.add_round_sg(out, {(1, "Ann"): {"cats": {s["cat"]: [s["sg"]]}, "shots": 1, "best": s, "worst": s}})
            return out

        whole = stats_web.round_sg_from(totals(shots)[(1, "Ann")])
        ranked = sorted(shots, key=lambda s: -s["sg"])
        assert whole["best_shot"] is ranked[0]
        assert whole["worst_shot"] is (ranked[-1] if len(ranked) > 1 and ranked[-1]["sg"] < 0 else None)
        k = rnd.randint(0, len(shots))
        merged = totals(shots[:k])
        stats_web.add_round_sg(merged, totals(shots[k:]))
        assert stats_web.round_sg_from(merged[(1, "Ann")]) == whole


def test_the_page_reads_only_the_data_files_a_query_can_find_rows_in_newest_year_first():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    page = (Path(__file__).parent.parent / "commentator" / "stats_web.html").read_text(encoding="utf-8")
    fns = re.search(r"\nlet site = null;.*?\nlet loading = 0;", page, re.S).group(0)
    new = {"year": "2026", "file": "data/new.db", "ts": [1000, 2000], "sessions": [5, 9], "rounds": [10, 20]}
    old = {"year": "2025", "file": "data/old.db", "ts": [0, 999], "sessions": [1, 5], "rounds": [1, 10]}
    empty = {"year": "2024", "file": "data/empty.db", "ts": None, "sessions": None, "rounds": None}
    script = fns + """
const asked = [];
let gone = null;
async function runQuery(file, sql, args) {
  asked.push(file);
  if (file === gone) throw new Error("404");
  return file === "data/new.db" ? [] : [{ json: "[1]" }];
}
let latest = null;
const getJSON = async () => latest;
const out = {};
(async () => {
  const data = %s;
  site = siteOf({ version: "v1", data });
  const pick = w => pickFiles(data, w).map(e => e.year);
  out.pick = [pick({ round: 10 }), pick({ session: 7 }), pick({ ts: [990, 1001] }), pick({ ts: [5000, 6000] })];
  out.transcript = [await queryTranscript(5), asked.splice(0)];
  gone = "data/new.db";   // open across a publish that dropped it
  latest = { version: "v2", data: [{ year: "2026", file: "data/next.db", sessions: [5, 10] }] };
  out.moved = [await queryTranscript(5), site.version, asked.splice(0)];
  out.legacy = siteOf({ version: "v0" }).data;
  console.log(JSON.stringify(out));
})();
""" % json.dumps([new, old, empty])
    got = json.loads(subprocess.run([node], input=script, capture_output=True, encoding="utf-8", check=True).stdout)
    assert got["pick"] == [["2026", "2025"], ["2026"], ["2026", "2025"], []]
    assert got["transcript"] == [[1], ["data/new.db", "data/old.db"]]
    assert got["moved"] == [[1], "v2", ["data/new.db", "data/next.db"]]
    assert got["legacy"] == [{"file": "v/v0/stats.db"}]


def test_the_page_shows_the_league_file_s_names_for_courses_and_players(tmp_path):
    from commentator import stats_cache
    from commentator.league import League

    path, db = _db(tmp_path)
    nine = {h: PARS[str(h)] for h in range(1, 10)}
    _player_round(db, "Winks", nine)
    _shot(db, "Winks", club="DR", shot_number=1, lie_before="tee", total_yards=250, course="Pebble")
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, players, team, holes, is_league,"
               " is_tournament, complete, excluded) VALUES (1, 0, '2026-11-01', 'Pebble', 'Winks',"
               " '[\"Winks\", \"O''Neil\"]', NULL, 9, 0, 0, 1, 0)")
    db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, players, team, holes, is_league,"
               " is_tournament, complete, excluded) VALUES (1, 1, '2026-11-01', 'Pebble', 'O''Neil',"
               " '[\"O''Neil\"]', 'O''Neil', 9, 1, 0, 1, 0)")
    db.execute("INSERT INTO hole_layouts (course, hole) VALUES ('Pebble', 1)")
    db.commit()
    league = League({"teams": [{"name": "Winker", "players": [{"name": "Lucas Winker", "aliases": ["Winks"]},
                                                               {"name": "Sam Smith"}]},
                               {"name": "O'Neil", "players": [{"name": "Pat O'Neil", "aliases": ["O'Neil"]}]}],
                     "schedule": [{"week": 1, "course": "Pebble Beach Golf Links", "gspro_course": "Pebble - Spring"}]})
    with stats_web.connect(path, league) as ro:
        assert stats_web.player(ro, "Lucas Winker")["rounds"] == 1
        assert ro.execute("SELECT DISTINCT course FROM shots").fetchone()[0] == "Pebble Beach Golf Links"
        r = ro.execute("SELECT course, side, team, players FROM rounds ORDER BY ended_at").fetchone()
        assert tuple(r) == ("Pebble Beach Golf Links", "Lucas Winker", "Winker", '["Lucas Winker","Pat O\'Neil"]')
        # A one-player team's name would only repeat its player's ("Pat O'Neil O'Neil"): none shown.
        assert [(r["side"], r["team"]) for r in stats_web.rounds(ro)] == [("Pat O'Neil", None), ("Lucas Winker", "Winker")]
        assert ro.execute("SELECT course FROM hole_layouts").fetchone()[0] == "Pebble Beach Golf Links"
        assert ro.execute("SELECT player FROM main.shots").fetchone()[0] == "Winks"   # the file is untouched
        named = stats_cache._stamp(ro)
    with stats_web.connect(path) as ro:
        assert stats_web.player(ro, "Winks")["rounds"] == 1
        assert stats_cache._stamp(ro) != named   # results under the other names aren't reused
    # Weeks naming one course differently: neither name is the course's.
    two = League({"schedule": [{"week": 1, "course": "A", "gspro_course": "Pebble"},
                               {"week": 2, "course": "B", "gspro_course": "Pebble"}]})
    assert two.course_shown("Pebble") is None and two.course_shown("A") == "A"
