import asyncio
import gzip
import itertools
import json
import sqlite3
from contextlib import closing

import pytest

from commentator import season_analytics as A
from commentator import stats_site, stats_web
from commentator.store import Store


def _season(tmp_path):
    path = tmp_path / "season.db"
    Store(str(path)).close()
    db = sqlite3.connect(path)
    db.execute("INSERT INTO sessions (id, started_at, date) VALUES (2, 100, '2026-10-17')")
    ts = 0
    for sid, player, club, lie, league in itertools.product((1, 2), ("Ann", "Bob"), ("DR", "7I", "PT"),
                                                            ("tee", "fairway"), (0, 1)):
        ts += 1
        cur = db.execute("INSERT INTO shots (session_id, ts, player, course, club, lie_before, is_putt, attributed,"
                         " mulligan, is_league, hole, shot_number) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, 1, 1)",
                         (sid, ts, player, "Pebble" if sid == 1 else "Riviera", club, lie, club == "PT", league))
        db.execute("INSERT INTO lines (session_id, shot_id, ts, kind, speaker, text) VALUES (?, ?, ?, 'shot', 'pbp', ?)",
                   (sid, cur.lastrowid, ts, f"{player} with the {club}"))
    db.commit()
    db.close()
    return path


def _data_file(site):
    """The site's only data file (a season in one year)."""
    [entry] = json.loads((site / "latest.json").read_text())["data"]
    return site / entry["file"]


def test_published_transcripts_match_the_live_queries(tmp_path):
    path = _season(tmp_path)
    names = {"pbp": "Nigel"}
    version = stats_site.build(path, tmp_path / "site", names)
    vdir = tmp_path / "site" / "v" / version
    assert json.loads((tmp_path / "site" / "latest.json").read_text())["version"] == version
    for name in ("all", "league", "tournament", "practice"):
        body = json.loads((vdir / f"summary-{name}.json").read_text())
        assert body["context"] == name and body["db"]["name"] == "season.db"
        assert "filters" not in body
    with closing(stats_web.connect(path)) as src, closing(sqlite3.connect(_data_file(tmp_path / "site"))) as pub:
        tables = {t for (t,) in pub.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables.isdisjoint({"pub_shot", "pub_shot_json"})
        for sid in (1, 2):
            got = json.loads(pub.execute("SELECT json FROM pub_transcript WHERE session_id = ?", (sid,)).fetchone()[0])
            assert got == A.transcript(src, sid, names) and got[0]["name"] == "Nigel"
        assert pub.execute("PRAGMA page_size").fetchone()[0] == stats_site.PAGE_SIZE


def test_every_published_swing_but_a_never_struck_gimme_has_its_time_published(tmp_path):
    path = _season(tmp_path)   # shots at ts 1-48
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE shots SET mulligan = 1 WHERE ts = 1")
        db.execute("UPDATE shots SET excluded = 1 WHERE ts = 2")   # (a round left out of the stats)
        db.execute("UPDATE shots SET outcome = 'gimme' WHERE ts = 4")
    stats_site.build(path, tmp_path / "site")
    with closing(sqlite3.connect(_data_file(tmp_path / "site"))) as pub:
        assert [r[0] for r in pub.execute("SELECT ts FROM pub_shot_ts WHERE ts BETWEEN ? AND ? ORDER BY ts", (0, 6))] \
            == [1, 3, 5, 6]


def test_a_rounds_details_leave_the_lists_and_a_context_keeps_only_what_it_has_of_its_own():
    def body(season, sg):
        return {"rounds": [{"id": 7, "round": 7, "date": "2026-11-15", "gross": 36, "card": [{"hole": 1, "par": 4, "score": 3}],
                            "penalties": 0, "summary": {"vs": [{"label": "Greens", "round": 50.0, "of": "gir_pct",
                                                                "season": season}], "sg": {"total": sg}}}]}
    details, bodies = {}, {"all": body(40.0, 1.5), "league": body(45.0, 1.5), "practice": body(30.0, -0.5)}
    # A team format's partners' season figures go too, the page takes those from its players as well.
    for b in bodies.values():
        b["rounds"][0]["summary"]["players"] = [{"name": "Ann", "vs": [{"label": "Fairways", "round": 50.0,
                                                                        "of": "fir_pct", "season": 60.0}]}]
    for name, b in bodies.items():
        stats_site.split_rounds(name, b, details)
    assert all(b["rounds"] == [{"id": 7, "round": 7, "date": "2026-11-15", "gross": 36}] for b in bodies.values())
    row = details[7]["row"]
    # the season's figure is the page's (its players'), so only practice's own strokes gained differ
    ann = [{"name": "Ann", "vs": [{"label": "Fairways", "round": 50.0, "of": "fir_pct"}]}]
    assert row["summary"] == {"vs": [{"label": "Greens", "round": 50.0, "of": "gir_pct"}], "sg": {"total": 1.5},
                              "players": ann}
    assert row["ctx"] == {"practice": {"summary": {"vs": [{"label": "Greens", "round": 50.0, "of": "gir_pct"}],
                                                   "sg": {"total": -0.5}, "players": ann}}}
    assert row["card"] == [{"hole": 1, "par": 4, "score": 3}] and row["penalties"] == 0


def test_a_rounds_details_keep_their_order_in_its_years_file():
    details = {7: {"round": 7, "date": "2026-11-15", "row": {"mulligans": {"Derek": 4, "Dan": 2}, "card": []}}}
    rows = stats_site._round_rows({"2026": ([], [])}, details)
    assert list(json.loads(rows["2026"][0][2])["mulligans"]) == ["Derek", "Dan"]


def test_rebuilding_keeps_only_the_newest_versions(tmp_path):
    path = _season(tmp_path)
    site = tmp_path / "site"
    versions = [stats_site.build(path, site) for _ in range(3)]
    assert sorted(p.name for p in (site / "v").iterdir()) == sorted(versions[-stats_site.KEEP_VERSIONS:])
    assert (site / "index.html").read_bytes() == stats_site.PAGE.read_bytes()
    assert list((site / "vendor").glob("*/sqlite.worker.js"))


def test_a_build_keeps_the_data_files_while_another_builds_the_site(tmp_path):
    path = _season(tmp_path)
    site = tmp_path / "site"
    stats_site.build(path, site)
    theirs = site / "data" / ("f" * 20 + ".db")   # built, its version's data.json not yet written
    theirs.write_bytes(b"")
    (site / "v" / "99999999-999999.999999-ffffff").mkdir()
    stats_site.build(path, site)
    assert theirs.exists()


def test_a_build_can_leave_out_whats_new(tmp_path):
    path = _season(tmp_path)
    news = lambda v: json.loads((tmp_path / v / "v" / stats_site.build(path, tmp_path / v, news=v == "site")
                                 / "summary-all.json").read_text())["news"]
    assert news("site") and news("demo") == []


class FakeS3:
    def __init__(self, keys=()):
        self.keys = set(keys)
        self.calls = []
        self.bodies = {}

    def get_paginator(self, _):
        keys = self.keys

        class P:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k} for k in sorted(keys) if k.startswith(Prefix)]}
        return P()

    def upload_file(self, path, bucket, key, ExtraArgs):
        self.calls.append(("upload", key, ExtraArgs))
        self.keys.add(key)
        if key.endswith("data.json"):
            self.bodies[key] = open(path, "rb").read()

    def put_object(self, Bucket, Key, Body, ContentType, CacheControl, **more):
        self.calls.append(("put", Key, {"ContentType": ContentType, "CacheControl": CacheControl, **more}))
        self.keys.add(Key)
        self.bodies[Key] = Body

    def get_object(self, Bucket, Key):
        import io
        return {"Body": io.BytesIO(self.bodies[Key])}

    def delete_objects(self, Bucket, Delete):
        gone = [o["Key"] for o in Delete["Objects"]]
        self.calls.append(("delete", gone))
        self.keys -= set(gone)


def test_upload_points_latest_at_the_new_version_last_and_prunes_old_ones(tmp_path):
    path = _season(tmp_path)
    site = tmp_path / "site"
    version = stats_site.build(path, site)
    vendor = sorted(p.relative_to(site).as_posix() for p in (site / "vendor").rglob("*") if p.is_file())
    old = ["stats/v/20200101-000000-aaaaaa/stats.db", "stats/v/20200102-000000-bbbbbb/stats.db"]
    s3 = FakeS3([*old, f"stats/{vendor[0]}"])
    assert stats_site.upload(site, "bkt", "/stats/", client=s3) == version
    uploads = [c for c in s3.calls if c[0] == "upload"]
    assert s3.calls[-2][:2] == ("put", "stats/latest.json")      # last write, then the cleanup
    assert s3.calls[-1] == ("delete", [old[0]])                  # keeps the newest previous version
    assert uploads[-1][1] == "stats/index.html" and uploads[-1][2]["CacheControl"] == "no-cache"
    assert f"stats/{vendor[0]}" not in [c[1] for c in uploads]   # already there
    db = next(c for c in uploads if c[1].startswith("stats/data/"))
    assert db[2] == {"ContentType": "application/vnd.sqlite3", "CacheControl": "public, max-age=31536000, immutable"}
    wasm = next(c for c in uploads if c[1].endswith(".wasm"))
    assert wasm[2]["ContentType"] == "application/wasm"
    app = {c[1]: c[2] for c in uploads if c[1] in ("stats/manifest.webmanifest", "stats/sw.js", "stats/icons/icon-192.png")}
    assert app["stats/manifest.webmanifest"]["ContentType"] == "application/manifest+json"
    assert app["stats/icons/icon-192.png"] == {"ContentType": "image/png", "CacheControl": "no-cache"}
    assert app["stats/sw.js"]["CacheControl"] == "no-cache"   # a new service worker reaches phones at once
    key = f"stats/v/{version}/summary-all.json"   # gzipped: CloudFront won't compress one over 10 MB
    put = next(c for c in s3.calls if c[:2] == ("put", key))
    assert put[2] == {"ContentType": "application/json", "ContentEncoding": "gzip",
                      "CacheControl": "public, max-age=31536000, immutable"}
    assert gzip.decompress(s3.bodies[key]) == (site / "v" / version / "summary-all.json").read_bytes()
    assert s3.calls.index(put) < s3.calls.index(next(c for c in s3.calls if c[1] == "stats/index.html"))


def test_upload_sends_only_new_data_files_and_drops_those_no_kept_version_reads(tmp_path):
    path = _season(tmp_path)
    site = tmp_path / "site"
    s3 = FakeS3(["stats/data/0123456789abcdef0123.db"])   # (a file from a version long gone)

    def publish(club=None):
        if club:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE shots SET club = ? WHERE id = 1", (club,))
        version = stats_site.build(path, site)
        s3.calls.clear()
        assert stats_site.upload(site, "bkt", "stats", client=s3) == version
        return _data_file(site).relative_to(site).as_posix(), [c[1] for c in s3.calls if c[0] == "upload"]

    one, sent = publish()
    assert "stats/" + one in sent and "stats/data/0123456789abcdef0123.db" not in s3.keys
    assert publish()[1].count("stats/" + one) == 0   # unchanged: not sent again
    two, sent = publish("3W")
    assert "stats/" + two in sent and {"stats/" + one, "stats/" + two} <= s3.keys   # the version before reads one
    older = sorted((site / "v").iterdir())[-1]   # (kept next time, with its data files read from the bucket)
    (older / "data.json").unlink()
    three, _ = publish("4W")
    assert {k for k in s3.keys if k.startswith("stats/data/")} == {"stats/" + two, "stats/" + three}
    assert json.loads(gzip.decompress(s3.bodies[f"stats/v/{older.name}/data.json"]))[0]["file"] == two


def _engine(tmp_path, **publish):
    from tests.test_round import _engine as make

    eng = make(tmp_path)
    eng.cfg.source.type = "connector_log"
    for k, v in publish.items():
        setattr(eng.cfg.publish, k, v)
    ran = []

    async def fake():
        ran.append(1)
    eng._publish = fake
    return eng, ran


async def test_publish_after_a_round_only_when_set_up_and_once_for_rounds_close_together(tmp_path):
    eng, ran = _engine(tmp_path, enabled=True, bucket=None, delay_seconds=0.05)
    eng._schedule_publish()
    assert eng._publish_task is None                       # no bucket
    eng.cfg.publish.bucket = "bkt"
    eng.cfg.source.type = "replay"
    eng._schedule_publish()
    assert eng._publish_task is None                       # replays don't publish
    eng.cfg.source.type = "connector_log"
    eng._schedule_publish()
    first = eng._publish_task
    eng._schedule_publish()                                # another round ends before it ran
    await asyncio.sleep(0)
    assert first.cancelled()
    await eng._publish_task
    assert ran == [1]


async def test_publish_goes_out_once_the_sign_off_has_aired_with_the_timer_as_a_backup(tmp_path):
    eng, ran = _engine(tmp_path, enabled=True, bucket="bkt", delay_seconds=60)
    talking = [True]
    eng.speech.is_idle = lambda: not talking[0]
    eng._schedule_publish()                                # round over: the backup timer
    backup = eng._publish_task
    eng._schedule_publish(after_speech=True)               # sign-off queued
    await asyncio.sleep(0.3)
    assert backup.cancelled() and ran == []                # still voicing the sign-off
    talking[0] = False
    await asyncio.wait_for(eng._publish_task, 2)
    assert ran == [1]


async def test_the_publish_after_a_round_uses_the_season_start(tmp_path, monkeypatch):
    from tests.test_round import _engine as make

    eng = make(tmp_path)
    eng.cfg.publish.bucket, eng.cfg.publish.season_start = "bkt", "10-01"
    ran = []

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"Published v1", None

    async def fake_exec(*cmd, **kw):
        ran.append(cmd)
        return Proc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    await eng._publish()
    assert ran[0][1:3] == ("-m", "commentator.stats_site")
    got = {}
    monkeypatch.setattr(stats_site, "publish", lambda *a, **k: got.setdefault("args", a) and "v1")
    stats_site.main(list(ran[0][3:]))
    assert got["args"][-1] == "10-01"


def test_shots_are_put_in_the_round_that_ended_next_on_their_course(tmp_path):
    path = tmp_path / "season.db"
    Store(str(path)).close()
    db = sqlite3.connect(path)
    db.execute("INSERT INTO sessions (id, started_at, date) VALUES (2, 50, '2026-10-14')")

    def shot(sid, ts, course):
        return db.execute("INSERT INTO shots (session_id, ts, player, course, is_putt, attributed, mulligan, is_league)"
                          " VALUES (?, ?, 'Ann', ?, 0, 1, 0, 0)", (sid, ts, course)).lastrowid

    def side(sid, ended, course, who):
        return db.execute("INSERT INTO rounds (session_id, ended_at, date, course, side, holes, gross, is_league)"
                          " VALUES (?, ?, '2026-10-14', ?, ?, 9, 40, 0)", (sid, ended, course, who)).lastrowid

    before_restart, after_restart = shot(1, 10, "Pebble"), shot(2, 60, "Pebble")   # the booth restarted mid-round
    ann, bob = side(2, 100, "Pebble", "Ann"), side(2, 100.01, "Pebble", "Bob")       # one round, two sides
    next_round = shot(2, 150, "Riviera")
    shot(2, 400, "Riviera")                                                       # after the last round: none
    riviera = side(2, 200, "Riviera", "Ann")
    abandoned = shot(2, 1000, "Kapalua")                                          # a round never recorded...
    kapalua_shot = shot(2, 2 * 86400, "Kapalua")
    kapalua = side(2, 2 * 86400 + 100, "KAPALUA", "Ann")                          # ...days before this one
    db.commit()
    with closing(stats_web.connect(path)) as ro:
        got = stats_web.shot_rounds(ro)
        assert abandoned not in got and got.pop(kapalua_shot) == kapalua
        assert got == {before_restart: ann, after_restart: ann, next_round: riviera}
        assert {r["id"]: r["round"] for r in stats_web.rounds(ro) if r["id"] != kapalua} == {ann: ann, bob: ann, riviera: riviera}
        # Bob's side counts as his round even with no tracked shots; Ann's shots put her in both sides' rounds
        assert {r["id"]: r["players"] for r in stats_web.rounds(ro) if r["id"] != kapalua} == {ann: ["Ann"], bob: ["Ann", "Bob"], riviera: ["Ann"]}
    db.close()


def test_each_player_gets_a_file_of_just_their_courses_highlights_and_records(tmp_path):
    path = _season(tmp_path)
    db = sqlite3.connect(path)
    for who, strokes in (("Ann", 4), ("Bob", 5)):
        db.execute("INSERT INTO player_rounds (session_id, ended_at, player, course, scores, hole_pars, is_league)"
                   " VALUES (1, 50, ?, 'Pebble', ?, ?, 0)",
                   (who, json.dumps({h: strokes for h in range(1, 10)}), json.dumps({h: 4 for h in range(1, 10)})))
    db.execute("UPDATE shots SET total_yards = 200 + ts WHERE club = 'DR'")
    db.commit()
    db.close()
    site = tmp_path / "site"
    vdir = site / "v" / stats_site.build(path, site)
    body = json.loads((vdir / "summary-all.json").read_text())
    files = {p["name"]: p["file"] for p in body["players"]}
    assert set(files) == {"Ann", "Bob"} and files["Ann"] == stats_site.player_key("Ann") != files["Bob"]
    ann = json.loads((vdir / "player" / "all" / f"{files['Ann']}.json").read_text())
    with closing(stats_web.connect(path)) as src:
        assert ann == stats_site.player_file(src, "Ann", None)
        everyone = stats_web.records(src, None)
    assert ann["name"] == "Ann" and [c["players"] for c in ann["courses"]] == [["Ann"]]
    assert {h["avg"] for h in ann["courses"][0]["holes"]} == {4}
    drives = ann["highlights"]["all"]["drives"]
    assert drives and all(x["player"] == "Ann" for x in drives)
    assert ann["records"]["all"]["longest_drive"]["player"] == "Ann"
    assert everyone["longest_drive"]["player"] == "Bob"   # the last shots are Bob's: the longest drives
    assert (vdir / "player" / "league").is_dir() and (vdir / "player" / "practice").is_dir()
    assert body["season_from"] is None and "season" not in ann["records"]
    vdir = site / "v" / stats_site.build(path, site, season_start="10-01")
    body = json.loads((vdir / "summary-all.json").read_text())
    ann = json.loads((vdir / "player" / "all" / f"{files['Ann']}.json").read_text())
    assert body["season_from"] == stats_web.season_start("10-01") and "season" in body["records"]
    assert "season" in ann["records"] and "season" in ann["highlights"]


def test_a_season_start_is_a_month_and_day():
    import pytest

    from commentator.config import PublishConfig

    assert PublishConfig(season_start="10/1").season_start == "10-01"
    assert PublishConfig(season_start=" ").season_start is None
    assert PublishConfig(season_start="2-29").brand["season_start"] == "02-29"
    for bad in ("13-01", "04-31", "October", "2026-10-01"):
        with pytest.raises(ValueError):
            PublishConfig(season_start=bad)


def test_a_theme_colours_the_page_and_without_one_it_is_as_shipped(tmp_path, monkeypatch):
    import re
    from types import SimpleNamespace

    from commentator.config import PublishConfig

    shipped = stats_site.PAGE.read_text(encoding="utf-8")
    assert stats_site.page() == stats_site.page(theme={}) and 'id="theme"' not in stats_site.page()
    assert stats_site.page().replace("<title>RoundLocker</title>", "") == shipped.replace("<title>RoundLocker</title>", "")
    # The page's own shades are all variables, so a theme reaches every one of them.
    root = shipped[shipped.index(":root {"):shipped.index("}", shipped.index(":root {"))]
    for shade in re.findall(r"--[a-z]+:(#[0-9a-f]{6})", root):
        uses = shipped.count(shade) - root.count(shade)
        assert uses == {"#0f1715": 2, "#e6efe9": 2, "#8fa59b": 1, "#5fc58a": 2}.get(shade, 0), shade

    p = PublishConfig(theme={"background": "3B7C5E", "accent": "#FFD21F", "highlight": "#285941", "text": " "})
    theme = p.theme.colors()
    assert theme == {"background": "#3b7c5e", "accent": "#ffd21f", "highlight": "#285941"}
    assert p.brand["theme"] == theme and PublishConfig().brand["theme"] == {}
    html = stats_site.page(theme=theme)
    css = html[html.index('<style id="theme">'):html.index("</head>")]
    assert html.index('<style id="theme">') > html.index("</style>")   # after the page's own, so it wins
    assert "--bg:#3b7c5e;" in css and "--accent:#ffd21f;" in css and "--hover:#285941;" in css
    assert "--text" not in css.split("--raised")[0]   # unset: RoundLocker's own
    assert '<meta name="theme-color" content="#3b7c5e">' in html
    assert json.loads(stats_site.manifest(theme=theme))["theme_color"] == "#3b7c5e"
    # Without a highlight its shades are mixed here, as plain colours any browser takes.
    mixed = stats_site.theme_css({"background": "#ffffff", "text": "#111111", "accent": "#123456"})
    assert "--raised:#e3e7eb;" in mixed and "color-mix" not in mixed
    assert "--scrim:rgba(255, 255, 255, .92);" in mixed and "--on-accent:#fff;" in mixed and "--glow:#5fc58a;" in mixed   # a dark accent
    assert "--on-accent:#000;" in css
    for bad in ("green", "#12345", "#123456; } body { x"):
        with pytest.raises(ValueError):
            PublishConfig(theme={"accent": bad})
    with pytest.raises(ValueError):
        stats_site.page(theme={"accent": "red;}"})

    # The booth's publish carries it to the page it uploads.
    cfg = SimpleNamespace(publish=p.model_copy(update={"bucket": "b"}), personas={}, db_path="s.db", log_dir=str(tmp_path),
                          league_file=None)
    cmd = stats_site.publish_command(cfg)
    assert json.loads(cmd[cmd.index("--theme") + 1]) == theme
    assert "--theme" not in stats_site.publish_command(SimpleNamespace(**{**vars(cfg), "publish": PublishConfig(bucket="b")}))
    seen = {}
    monkeypatch.setattr(stats_site, "publish", lambda *a, theme=None, **kw: seen.setdefault("theme", theme) and "v1")
    stats_site.main(cmd[3:])
    assert seen["theme"] == theme


def test_the_league_sets_the_pages_units_and_the_page_has_no_menu_for_them(tmp_path, monkeypatch):
    import pytest
    from types import SimpleNamespace

    from commentator.config import PublishConfig

    p = PublishConfig(distance_unit="m", speed_unit="kmh")
    assert p.brand["units"] == "m,kmh" and PublishConfig().brand["units"] == "yd,mph"
    with pytest.raises(ValueError):
        PublishConfig(distance_unit="feet")
    html = stats_site.page(units="m,kmh")
    assert '<meta name="units" content="m,kmh">' in html and 'id="units"' not in html
    assert '<meta name="units" content="yd,mph">' in stats_site.page()
    # The booth's publish carries them to the page it uploads.
    cfg = SimpleNamespace(publish=p.model_copy(update={"bucket": "b"}), personas={}, db_path="s.db", log_dir=str(tmp_path),
                          league_file=None)
    seen = {}
    monkeypatch.setattr(stats_site, "publish", lambda *a, units=None, **kw: seen.setdefault("units", units) and "v1")
    stats_site.main(stats_site.publish_command(cfg)[3:])
    assert seen["units"] == "m,kmh"


def test_one_publish_at_a_time_holds_the_sites_lock(tmp_path):
    import threading

    held, release = threading.Event(), threading.Event()

    def first():
        with stats_site.site_lock(tmp_path / "stats-site"):
            held.set()
            release.wait(5)

    t = threading.Thread(target=first)
    t.start()
    assert held.wait(5)
    with pytest.raises(TimeoutError):   # the booth's publish waits for the tray's
        with stats_site.site_lock(tmp_path / "stats-site", timeout=0.3):
            pass
    release.set()
    t.join()
    with stats_site.site_lock(tmp_path / "stats-site", timeout=1):
        pass


def test_the_cycle_collector_runs_rarely_while_any_build_runs_and_as_usual_after_the_last():
    import gc
    usual = gc.get_threshold()
    first, second = stats_site.gc_paused(), stats_site.gc_paused()
    first.__enter__()
    second.__enter__()          # a publish overlapping the page's build
    first.__exit__(None, None, None)
    assert gc.get_threshold() == stats_site.GC_BUILD_THRESHOLDS   # the other build still running
    assert gc.isenabled()
    second.__exit__(None, None, None)
    assert gc.get_threshold() == usual
    assert stats_site._gc_timer is None


def test_a_build_past_the_time_limit_gets_the_usual_collector_back():
    import gc
    usual = gc.get_threshold()
    with stats_site.gc_paused():
        assert gc.get_threshold() == stats_site.GC_BUILD_THRESHOLDS
        timer = stats_site._gc_timer
        assert timer.interval == stats_site.GC_TIME_LIMIT
        timer.function(*timer.args)                  # the time limit comes
        assert gc.get_threshold() == usual
        assert stats_site._gc_timer is None
        with stats_site.gc_paused():                 # one starting meanwhile leaves it as usual
            assert gc.get_threshold() == usual
    assert gc.get_threshold() == usual
    with stats_site.gc_paused():                     # the next build raises it again
        assert gc.get_threshold() == stats_site.GC_BUILD_THRESHOLDS
    assert gc.get_threshold() == usual


def test_a_timer_that_will_not_start_leaves_the_collector_as_it_was(monkeypatch):
    import gc
    usual = gc.get_threshold()

    def refuse(self):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(stats_site.threading.Timer, "start", refuse)
    with pytest.raises(RuntimeError):
        with stats_site.gc_paused():
            pass
    assert gc.get_threshold() == usual
    assert stats_site._gc_builds == 0 and stats_site._gc_timer is None
