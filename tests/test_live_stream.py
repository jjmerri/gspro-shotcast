import asyncio
import os
import json

import pytest

from commentator import live_stream
from commentator.live_stream import Mirror, parse_playlist


class FakeS3:
    def __init__(self):
        self.objects, self.deleted = {}, []

    def put_object(self, Bucket, Key, Body, CacheControl, ContentType):
        self.objects[Key] = (Body, CacheControl, ContentType)

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.deleted.append(o["Key"])
            self.objects.pop(o["Key"], None)

    def get_paginator(self, _):
        objects = self.objects

        class P:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k} for k in objects if k.startswith(Prefix)]}]
        return P()


def _playlist(folder, seq, names, ended=False, mtime=None):
    body = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:6", f"#EXT-X-MEDIA-SEQUENCE:{seq}"]
    for n in names:
        if not (folder / n).exists():
            (folder / n).write_bytes(n.encode())
        body += ["#EXTINF:6.0,", n]
    body += ["#EXT-X-ENDLIST"] if ended else []
    pl = folder / "stream.m3u8"
    pl.write_text("\n".join(body) + "\n")
    if mtime is not None:
        import os
        os.utime(pl, (mtime, mtime))


def test_parse_playlist_waits_for_a_whole_one():
    assert parse_playlist("#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:3\n#EXTINF:6,\na3.ts\n#EXTINF:6,\na4.ts\n") == (3, ["a3.ts", "a4.ts"], False)
    assert parse_playlist("#EXTM3U\n#EXTINF:6,\na0.ts\n#EXT-X-ENDLIST\n") == (0, ["a0.ts"], True)
    assert parse_playlist("#EXTM3U\n#EXTINF:6,\na0.ts\n#EXTINF:6,\n") is None   # cut off mid-write
    assert parse_playlist("") is None
    assert parse_playlist("#EXTM3U\n#EXTINF:6,\n../secret.ts\n") is None       # only files beside it


def test_mirror_uploads_the_stream_as_it_goes_and_leaves_nothing_behind(tmp_path):
    s3, now = FakeS3(), [1000.0]
    s3.objects["live/s/old/stream3.ts"] = (b"", "", "")   # a crashed stream's leftovers
    status = tmp_path / "live.json"
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=status, clock=lambda: now[0])
    m.folder.mkdir()
    m.clear()
    assert "live/s/old/stream3.ts" not in s3.objects
    assert json.loads(s3.objects["live/status.json"][0]) == {"live": False}

    _playlist(m.folder, 0, ["stream0.ts", "stream1.ts"], mtime=now[0])
    m.step()
    sid = m.session
    on = json.loads(s3.objects["live/status.json"][0])
    assert on["live"] and on["session"] == sid and json.loads(status.read_text())["live"]
    assert s3.objects[f"live/s/{sid}/stream0.ts"][1:] == ("public, max-age=86400, immutable", "video/mp2t")
    assert s3.objects[f"live/s/{sid}/stream.m3u8"][1:] == ("max-age=1", "application/vnd.apple.mpegurl")

    now[0] += 6
    _playlist(m.folder, 1, ["stream1.ts", "stream2.ts"], mtime=now[0])
    m.step()
    assert f"live/s/{sid}/stream0.ts" not in s3.objects            # rolled off the playlist: gone
    assert f"live/s/{sid}/stream2.ts" in s3.objects

    now[0] += 6
    _playlist(m.folder, 1, ["stream1.ts", "stream2.ts"], ended=True, mtime=now[0])
    m.step()                                                         # OBS stopped
    assert json.loads(s3.objects["live/status.json"][0]) == {"live": False}
    assert not [k for k in s3.objects if k.startswith("live/s/")]
    assert not list(m.folder.iterdir())                              # and the PC's copy too


def test_mirror_says_when_a_moment_in_a_segment_was_recorded(tmp_path):
    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path, "bkt", client=s3, clock=lambda: now[0])
    _playlist(tmp_path, 0, ["stream0.ts"], mtime=now[0])
    os.utime(tmp_path / "stream0.ts", (994.0, 994.0))               # finished at 994, 6 s long
    m.step()
    assert m.watched_at(m.session, "stream0.ts", 2.5) == 990.5
    assert m.watched_at(m.session, "stream0.ts", 30) == 994.0       # never past its end
    assert m.watched_at("another", "stream0.ts", 2.5) is None        # not this stream
    assert m.watched_at(m.session, "stream9.ts", 2.5) is None


def test_mirror_publishes_a_renamed_playlist_where_the_page_looks(tmp_path):
    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path, "bkt", playlist="obs.m3u8", client=s3, clock=lambda: now[0])
    _playlist(tmp_path, 0, ["obs0.ts"], mtime=now[0])
    (tmp_path / "stream.m3u8").rename(tmp_path / "obs.m3u8")
    m.step()
    assert f"live/s/{m.session}/stream.m3u8" in s3.objects


def test_mirror_goes_off_air_when_obs_stops_writing_and_ignores_an_old_playlist(tmp_path):
    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path, "bkt", prefix="stats", client=s3, clock=lambda: now[0], stale_seconds=20)
    _playlist(tmp_path, 4, ["stream4.ts"], mtime=now[0] - 300)   # left from a stream days ago
    m.step()
    assert m.session is None and not s3.objects

    _playlist(tmp_path, 0, ["stream0.ts"], mtime=now[0])
    m.step()
    assert m.session and "stats/live/status.json" in s3.objects
    now[0] += 1                                                     # its last playlist names a segment
    _playlist(tmp_path, 0, ["stream0.ts", "stream1.ts"], mtime=now[0])   # that never got written:
    (tmp_path / "stream1.ts").unlink()
    m.step()
    assert m.session
    now[0] += 30                                                    # OBS crashed, no ENDLIST
    m.step()
    assert m.session is None and json.loads(s3.objects["stats/live/status.json"][0]) == {"live": False}


def test_mirror_starts_a_new_session_when_obs_restarts_between_passes(tmp_path):
    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path, "bkt", client=s3, clock=lambda: now[0])
    _playlist(tmp_path, 7, ["stream7.ts"], mtime=now[0])
    m.step()
    first = m.session
    now[0] += 1
    _playlist(tmp_path, 0, ["stream0.ts"], mtime=now[0])
    m.step()
    assert m.session != first and f"live/s/{first}/stream7.ts" not in s3.objects
    assert json.loads(s3.objects["live/status.json"][0])["session"] == m.session

    second = m.session                                     # and again, from 0 to 0: the files are new
    now[0] += 1
    import os
    (tmp_path / "stream0.ts").write_bytes(b"new video")
    os.utime(tmp_path / "stream0.ts", ns=(10**18, 10**18))
    _playlist(tmp_path, 0, ["stream0.ts"], mtime=now[0])
    m.step()
    assert m.session != second and s3.objects[f"live/s/{m.session}/stream0.ts"][0] == b"new video"


async def test_the_stream_starts_with_a_round_and_stops_after_the_sign_off(tmp_path, monkeypatch):
    from tests.test_round import _engine as make

    calls = []

    class FakeObs:
        def __init__(self, *a):
            pass

        def start(self):
            calls.append("start")
            return True

        def stop(self):
            calls.append("stop")
            return True
    monkeypatch.setattr(live_stream, "Obs", FakeObs)
    eng = make(tmp_path)
    eng.cfg.source.type = "connector_log"
    eng.cfg.publish.bucket = "bkt"
    eng.cfg.live.stop_after_seconds = 0.05
    eng._live_round_start()
    await asyncio.sleep(0.05)
    assert calls == []                                    # not set up
    eng.cfg.live.enabled = True
    eng._live_round_start()
    await asyncio.sleep(0.05)
    assert calls == ["start"]
    eng._schedule_live_stop()
    eng._live_round_start()                               # the next round starts before it stops
    await asyncio.sleep(0.2)
    assert calls == ["start", "start"]
    eng._schedule_live_stop()
    await asyncio.wait_for(eng._live_stop_task, 2)
    assert calls == ["start", "start", "stop"]
    # The next course's setup screen: on air before its round starts (its opening tee shot can come
    # first), and a stop still pending from the round before is called off.
    eng._schedule_live_stop()
    eng._live_preroll()
    await asyncio.sleep(0.2)
    assert calls == ["start", "start", "stop", "start"] and eng._live_stop_task.cancelled()
    eng._schedule_live_stop()                             # the last round's sign-off, finishing after it
    await asyncio.sleep(0.2)
    assert calls == ["start", "start", "stop", "start"]
    eng._live_round_start()                               # once that round's on, its own sign-off stops it
    eng._schedule_live_stop()
    await asyncio.wait_for(eng._live_stop_task, 2)
    assert calls[-1] == "stop"
    eng.set_commentary(False)
    await asyncio.sleep(0.05)
    calls.clear()
    eng._live_preroll()                                   # off air: the stream still comes on, silent
    await asyncio.sleep(0.05)
    assert calls == ["start"]


def test_mirror_keeps_saying_its_live_so_the_page_can_tell_a_killed_booth(tmp_path):
    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path, "bkt", client=s3, clock=lambda: now[0])
    _playlist(tmp_path, 0, ["stream0.ts"], mtime=now[0])
    m.step()
    assert json.loads(s3.objects["live/status.json"][0])["at"] == 1000
    for i in range(1, 9):                                            # 32 seconds of 4-second segments
        now[0] += 4
        _playlist(tmp_path, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
    assert json.loads(s3.objects["live/status.json"][0])["at"] == 1032


def test_mirror_puts_the_week_board_up_for_its_stream_only_when_it_changes(tmp_path):
    s3, now = FakeS3(), [1000.0]
    puts = []
    put = s3.put_object
    s3.put_object = lambda **kw: (puts.append(kw["Key"]), put(**kw))
    m = Mirror(tmp_path, "bkt", client=s3, clock=lambda: now[0])
    m.week({"week": 6})
    m.step()                                     # off air: nothing to show it with
    assert "live/week.json" not in s3.objects
    _playlist(tmp_path, 0, ["stream0.ts"], mtime=now[0])
    m.step()
    assert json.loads(s3.objects["live/week.json"][0]) == {"session": m.session, "week": {"week": 6}}
    for i, body in enumerate(({"week": 6}, None), 1):
        now[0] += 4
        _playlist(tmp_path, i, [f"stream{i}.ts"], mtime=now[0])
        m.week(body)
        m.step()
    assert puts.count("live/week.json") == 2     # once more, for the round that ended
    assert json.loads(s3.objects["live/week.json"][0]) == {"session": m.session, "week": None}


async def _until(ok, timeout=5.0):
    """Waits for an OBS call made on a worker thread (slow CI runners take longer than a fixed sleep)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not ok() and loop.time() < end:
        await asyncio.sleep(0.01)
    assert ok()


async def test_off_air_keeps_the_stream_and_idle_stops_it_till_a_shot(tmp_path, monkeypatch):
    from tests.test_round import _engine as make

    calls = []

    class FakeObs:
        def __init__(self, *a):
            pass

        def start(self):
            calls.append("start")
            return True

        def stop(self):
            calls.append("stop")
            return True
    monkeypatch.setattr(live_stream, "Obs", FakeObs)
    eng = make(tmp_path)
    eng.cfg.source.type = "connector_log"
    eng.cfg.publish.bucket = "bkt"
    eng.cfg.live.enabled = True
    round_on = [True]
    monkeypatch.setattr(eng, "_round_on", lambda: round_on[0])

    eng._live_round_start()
    await _until(lambda: calls == ["start"])
    eng.set_commentary(False)                                        # the booth off air mid-round
    await asyncio.sleep(0.05)
    assert calls == ["start"]                                        # the stream carries on
    eng.set_commentary(True)
    await asyncio.sleep(0.05)
    assert calls == ["start"]

    calls.clear()
    now = [5000.0]
    eng.live_mirror = Mirror(tmp_path, "bkt", client=FakeS3(), clock=lambda: now[0])
    eng.live_mirror.session, eng.live_mirror.since = "s1", now[0] - 3600
    eng.cfg.live.idle_minutes = 20
    eng._live_last_shot -= 19 * 60
    watch = asyncio.create_task(eng._live_idle_watch(every=0.01))
    await asyncio.sleep(0.05)
    assert calls == []                                               # 19 minutes since the last shot
    eng._live_last_shot -= 2 * 60
    await _until(lambda: calls == ["stop"])
    await asyncio.sleep(0.05)
    assert calls == ["stop"]                                         # once, not every pass
    eng._live_shot()                                                 # play goes on
    await _until(lambda: calls == ["stop", "start"])
    eng._live_shot()
    await asyncio.sleep(0.05)
    assert calls == ["stop", "start"]

    calls.clear()                                                    # started by hand an hour after the
    eng.live_mirror.session, eng.live_mirror.since = "s2", now[0] - 60   # last shot: a minute on air
    eng._live_last_shot -= 3600
    round_on[0] = False
    await asyncio.sleep(0.05)
    assert calls == []
    now[0] += 20 * 60
    await _until(lambda: calls == ["stop"])
    await asyncio.sleep(0.05)
    assert calls == ["stop"]
    eng._live_shot()                                                 # no round: a shot doesn't restart it
    await asyncio.sleep(0.05)
    assert calls == ["stop"]
    watch.cancel()

def _obs_zip(tmp_path):
    import hashlib
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("bin/64bit/obs64.exe", b"exe")
        z.writestr("bin/64bit/obs64.pdb", b"symbols")
    data = buf.getvalue()

    class Response(io.BytesIO):
        def __enter__(self):
            return self

    return (lambda url, timeout: Response(data)), hashlib.sha256(data).hexdigest()


def test_obs_download_is_checked_and_keeps_an_earlier_setup(tmp_path):
    import pytest

    from commentator import obs_setup

    opener, sha = _obs_zip(tmp_path)
    with pytest.raises(RuntimeError, match="checksum"):
        obs_setup.download(tmp_path, sha256="0" * 64, opener=opener)
    assert list(tmp_path.iterdir()) == []

    obs_setup.download(tmp_path, sha256=sha, opener=opener)
    assert obs_setup.installed(tmp_path) and not (tmp_path / "obs/bin/64bit/obs64.pdb").exists()
    (tmp_path / "obs/config/obs-studio").mkdir(parents=True)
    (tmp_path / "obs/config/obs-studio/user.ini").write_text("[Basic]\nProfile=RoundLocker\n")
    obs_setup.download(tmp_path, sha256=sha, opener=opener)          # a newer OBS: same scenes
    assert "RoundLocker" in (tmp_path / "obs/config/obs-studio/user.ini").read_text()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["obs"]


def test_obs_settings_make_its_recording_the_stream_and_keep_its_own(tmp_path):
    from commentator import obs_setup

    profile = tmp_path / "obs/config/obs-studio/basic/profiles/Shotcast/basic.ini"
    profile.parent.mkdir(parents=True)
    profile.write_text("\ufeff[Video]\r\nBaseCX=1920\r\n[Hotkeys]\r\nOBSBasic.StartRecording={\"bindings\":[]}\r\n",
                       encoding="utf-8")
    playlist = tmp_path / "live" / "stream.m3u8"
    obs_setup.write_settings(tmp_path, "pw", playlist, 4456, encoder=("h264_nvenc", "preset=p4"))
    assert not profile.exists()   # (an earlier setup's profile, under the name from before the rename)
    profile = profile.parent.with_name("RoundLocker") / "basic.ini"
    text = profile.read_text(encoding="utf-8-sig")
    assert f"FFURL={playlist}\n" in text and "RecType=FFmpeg" in text and "FFFormat=hls" in text
    assert "BaseCX=1920" in text and 'OBSBasic.StartRecording={"bindings":[]}' in text
    ws = json.loads((tmp_path / "obs/config/obs-studio/plugin_config/obs-websocket/config.json").read_text())
    assert ws["server_password"] == "pw" and ws["server_port"] == 4456 and ws["server_enabled"]
    assert (tmp_path / "obs/portable_mode.txt").exists()
    assert "LastVersion=" in (tmp_path / "obs/config/obs-studio/global.ini").read_text(encoding="utf-8-sig")


def test_obs_configure_fits_gspro_to_a_720p_stream_once(tmp_path):
    from commentator import obs_setup

    class FakeObs:
        def __init__(self):
            self.calls, self.inputs = [], ["Desktop Audio", "Mic/Aux"]

        def call(self, request, data=None):
            self.calls.append((request, data))
            return {"GetVideoSettings": {"baseWidth": 3840, "baseHeight": 2160},
                    "GetCurrentProgramScene": {"currentProgramSceneName": "Scene"},
                    "GetInputList": {"inputs": [{"inputName": n} for n in self.inputs]},
                    "CreateInput": {"sceneItemId": 7}, "GetSceneItemId": {"sceneItemId": 7},
                    "GetSpecialInputs": {"mic1": "Mic/Aux"}}.get(request, {})

    obs = FakeObs()
    obs_setup.configure(obs)
    sent = dict(obs.calls)
    assert sent["SetVideoSettings"] == {"fpsNumerator": 30, "fpsDenominator": 1, "baseWidth": 1920,
                                        "baseHeight": 1080, "outputWidth": 1280, "outputHeight": 720}
    assert sent["CreateInput"]["inputKind"] == "game_capture"
    assert sent["SetSceneItemTransform"]["sceneItemTransform"]["boundsWidth"] == 1920
    assert sent["SetInputMute"] == {"inputName": "Mic/Aux", "inputMuted": True}

    obs.inputs.append("GSPro")
    obs.calls.clear()
    obs_setup.configure(obs)                                         # set up again: no second GSPro
    assert "CreateInput" not in dict(obs.calls) and "SetSceneItemTransform" in dict(obs.calls)


def test_launching_obs_clears_its_crash_flag(tmp_path):
    root = tmp_path / "obs"
    exe = root / "bin" / "64bit" / "obs64.exe"
    exe.parent.mkdir(parents=True)
    (root / "portable_mode.txt").touch()
    sentinel = root / "config" / "obs-studio" / ".sentinel"
    sentinel.mkdir(parents=True)
    (sentinel / "run_1234").touch()
    live_stream.clear_crash_flag(exe)
    assert list(sentinel.iterdir()) == []


def test_tray_sets_up_the_live_stream(tmp_path, monkeypatch):
    from commentator import obs_setup, tray
    from commentator.config import load_config

    home, _ = tray.prepare_home(tmp_path / "RoundLocker")
    (home / "obs").mkdir()                                           # as downloaded
    monkeypatch.delenv(live_stream.PASSWORD_ENV, raising=False)
    monkeypatch.setattr(live_stream, "obs_running", lambda: False)
    monkeypatch.setattr(obs_setup, "installed", lambda home: True)
    monkeypatch.setattr(obs_setup, "launch", lambda home: None)
    monkeypatch.setattr(obs_setup, "wait_for", lambda obs: None)
    configured, said = [], []
    monkeypatch.setattr(obs_setup, "configure", lambda obs: configured.append(obs.password))
    t = tray.Tray(home, load_config(home / "config.yaml"))
    monkeypatch.setattr(t, "restart_booth", lambda: said.append("restart"))
    monkeypatch.setattr(t, "info", said.append)
    monkeypatch.setattr(t, "error", said.append)
    monkeypatch.setattr(t, "notify", said.append)
    with t._live_setup:
        t.setup_live()                                               # a second click while it runs
    assert said == ["The live stream is already being set up."]
    said.clear()
    t.setup_live()
    with t._live_setup:                                              # held until the setup thread ends
        pass
    password = (home / ".env").read_text().split(f"{live_stream.PASSWORD_ENV}=")[1].split("\n")[0]
    assert password and configured == [password] and os.environ[live_stream.PASSWORD_ENV] == password
    assert t.cfg.live.enabled and (home / "live").is_dir()
    assert said[0] == "restart" and "set up" in said[1]
    assert f"FFURL={home / 'live' / 'stream.m3u8'}" in (
        home / "obs/config/obs-studio/basic/profiles/RoundLocker/basic.ini").read_text(encoding="utf-8-sig")


def _kept(s3, sid):
    return json.loads(s3.objects["live/recordings.json"][0])["recordings"], s3.objects[f"live/s/{sid}/full.m3u8"][0].decode()


def test_a_kept_stream_plays_from_the_start_with_its_rounds_marked(tmp_path):
    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=tmp_path / "live.json", clock=lambda: now[0], keep_days=7)
    m.folder.mkdir()
    m.clear()
    m.mark("Tobacco Road · Dan, Dave")                               # the round starts before OBS does
    _playlist(m.folder, 0, ["stream0.ts", "stream1.ts"], mtime=now[0])
    m.step()
    sid = m.session
    for i in range(2, 30):                                          # three minutes, rolling off the live playlist
        now[0] += 6
        _playlist(m.folder, i - 1, [f"stream{i - 1}.ts", f"stream{i}.ts"], mtime=now[0])
        m.step()
        if i == 20:
            m.mark("Pebble Beach · Dan")                            # back to back: the same stream
            m.shot()
    m.mark("Pebble Beach · Dan, Jim", replace=True)                # the players as the round ended
    now[0] += 6
    _playlist(m.folder, 28, ["stream28.ts", "stream29.ts"], ended=True, mtime=now[0])
    m.step()
    recs, full = _kept(s3, sid)
    assert f"live/s/{sid}/stream0.ts" in s3.objects and f"live/s/{sid}/stream.m3u8" not in s3.objects
    assert full.count("#EXTINF:6.000,") == 30 and full.rstrip().endswith("#EXT-X-ENDLIST") and "stream0.ts" in full
    assert recs == [{"session": sid, "since": 1000, "ended": 1180, "duration": 180, "shots": True,
                     "rounds": [{"at": 0, "label": "Tobacco Road · Dan, Dave"}, {"at": 114, "label": "Pebble Beach · Dan, Jim"}]}]

    now[0] += 8 * 86400                                              # a week on, the next stream deletes it
    _playlist(m.folder, 0, ["stream0.ts"], mtime=now[0])
    m.step()
    now[0] += 6
    _playlist(m.folder, 0, ["stream0.ts"], ended=True, mtime=now[0])
    m.step()                                                         # too short to keep, and the old one's past
    assert not [k for k in s3.objects if k.startswith("live/s/")]
    assert json.loads(s3.objects["live/recordings.json"][0])["recordings"] == []


def test_a_kept_stream_deleted_on_the_stats_page_goes_from_the_bucket(tmp_path):
    from commentator.live_stream import request_delete

    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=tmp_path / "live.json", clock=lambda: now[0], keep_days=7)
    m.folder.mkdir()
    m.clear()
    sessions = []
    for start in (0, 1000):                                          # two kept streams
        now[0] = 1000.0 + start
        for i in range(12):
            _playlist(m.folder, i, [f"stream{i}.ts"], ended=i == 11, mtime=now[0])
            m.step()
            if i == 0:
                sessions.append(m.session)
                m.shot()
            now[0] += 6
    assert [r["session"] for r in m.recordings] == sessions[::-1]
    now[0] = 3000.0
    _playlist(m.folder, 0, ["stream0.ts"], mtime=now[0])               # a third, on air
    m.step()
    on_air = m.session
    m.recordings[1]["since"] -= 950                                   # the second ran up to the first's end + 16 s
    request_delete(tmp_path, "pc-copy", 965, 1069)                    # the PC's copy of the first: named apart,
    request_delete(tmp_path, "pc-copy-b", 3002, 3100)                 # and seen 35 s earlier; the one on air waits
    put = s3.put_object
    s3.put_object = lambda **kw: (_ for _ in ()).throw(OSError("offline")) if kw["Key"].endswith("recordings.json") else put(**kw)
    m.step()                                                         # the list can't go up: tried again later
    assert [r["session"] for r in m.recordings] == [on_air, sessions[1], sessions[0]]
    s3.put_object = put
    now[0] += 61
    _playlist(m.folder, 1, ["stream1.ts"], mtime=now[0])               # still on air
    m.step()
    assert not [k for k in s3.objects if k.startswith(f"live/s/{sessions[0]}/")]
    assert [k for k in s3.objects if k.startswith(f"live/s/{sessions[1]}/")]
    recs, _ = _kept(s3, sessions[1])
    assert [r["session"] for r in recs] == [on_air, sessions[1]]
    assert [p.name for p in (tmp_path / "live-delete").iterdir()] == ["pc-copy-b.json"]
    request_delete(tmp_path, "gone-already", 100, 700)                  # nothing left to delete: just dropped
    request_delete(tmp_path, "not-kept-there", 2060, 2160)             # only a neighbour's last seconds: not it
    retry = tmp_path / "live-delete" / "retry.json"                    # one already done, its note left behind:
    retry.write_text(json.dumps({"session": "x", "since": 2000, "ended": 2072, "resolved": [sessions[0]]}))
    m.step()                                                           # it doesn't match the next best
    assert [r["session"] for r in m.recordings] == [on_air, sessions[1]]
    assert sorted(p.name for p in (tmp_path / "live-delete").iterdir()) == ["pc-copy-b.json"]


def test_a_stream_cut_off_by_a_crash_is_closed_and_kept_on_the_next_start(tmp_path):
    s3, now = FakeS3(), [1000.0]
    status = tmp_path / "live.json"
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=status, clock=lambda: now[0], keep_days=7)
    m.folder.mkdir()
    m.clear()
    m.shot()                                                         # just before OBS starts: counts
    for i in range(20):
        _playlist(m.folder, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
        now[0] += 6
    sid = m.session                                                  # the booth is killed here
    s3.objects["live/s/lost/stream3.ts"] = (b"", "", "")            # not in the PC's record: can't be listed
    m2 = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=status, clock=lambda: now[0], keep_days=7)
    m2.clear()
    recs, full = _kept(s3, sid)
    assert recs[0]["session"] == sid and recs[0]["duration"] == 120 and recs[0]["ended"] == 1120
    assert full.rstrip().endswith("#EXT-X-ENDLIST") and full.count("#EXTINF") == 20
    assert "live/s/lost/stream3.ts" not in s3.objects
    assert json.loads(s3.objects["live/status.json"][0]) == {"live": False}


def test_a_stream_with_no_shots_on_it_isnt_kept(tmp_path):
    s3, now = FakeS3(), [1000.0]
    status = tmp_path / "live.json"
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=status, clock=lambda: now[0], keep_days=7)
    m.folder.mkdir()
    m.clear()
    m.shot()                                                         # the last round's, long before
    now[0] += 600
    m.mark("GAME MENU · Josh")                                       # a round that never got going
    for i in range(20):
        _playlist(m.folder, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
        now[0] += 6
    _playlist(m.folder, 19, ["stream19.ts"], ended=True, mtime=now[0])
    m.step()
    assert not [k for k in s3.objects if k.startswith("live/s/")]
    assert json.loads(s3.objects["live/recordings.json"][0])["recordings"] == []

    for i in range(20):                                              # again, and the booth's killed
        _playlist(m.folder, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
        now[0] += 6
    m2 = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=status, clock=lambda: now[0], keep_days=7)
    m2.clear()
    assert not [k for k in s3.objects if k.startswith("live/s/")]
    assert json.loads(s3.objects["live/recordings.json"][0])["recordings"] == []


def test_kept_streams_wait_for_the_start_up_tidy_before_streaming(tmp_path):
    import threading

    s3, calls = FakeS3(), []
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=tmp_path / "live.json", keep_days=7)
    m.retry_seconds = 0.01
    real_clear = m.clear

    def clear():
        calls.append("clear")
        if len(calls) < 3:
            raise OSError("S3 unreachable")   # listing failed: the week's streams are unknown
        real_clear()
    m.clear = clear
    m.step = lambda: (calls.append("step"), m._stop.set())
    t = threading.Thread(target=m.run, args=(0.01,))
    t.start()
    t.join(5)
    assert calls == ["clear", "clear", "clear", "step"]   # nothing streamed (or the record overwritten) till it worked


def test_week_old_streams_are_pruned_as_a_stream_ends_not_while_it_starts(tmp_path):
    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=tmp_path / "live.json", clock=lambda: now[0], keep_days=7)
    m.folder.mkdir()
    m.clear()
    m.recordings = [{"session": "old", "since": 0, "ended": 100, "duration": 100, "rounds": []}]
    now[0] += 8 * 86400
    real, listed = s3.get_paginator, []
    # (a slow prune as the stream started held up its first upload: OBS dropped its opening meanwhile)
    s3.get_paginator = lambda _: listed.append(now[0]) or real(_)
    for i in range(20):
        _playlist(m.folder, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
        now[0] += 6
    assert listed == [] and f"live/s/{m.session}/stream0.ts" in s3.objects
    sid = m.session
    m.shot()
    now[0] += 1
    _playlist(m.folder, 19, ["stream19.ts"], ended=True, mtime=now[0])
    m.step()
    recs, full = _kept(s3, sid)
    assert m.session is None and [r["session"] for r in recs] == [sid] and recs[0]["duration"] == 120   # kept, and the old one pruned
    assert listed


def test_a_kept_streams_times_start_at_its_first_segment_uploaded(tmp_path, monkeypatch):
    from pathlib import Path

    s3, now = FakeS3(), [1000.0]
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=tmp_path / "live.json", clock=lambda: now[0], keep_days=7)
    m.folder.mkdir()
    m.clear()

    def segments(first, last, t0):
        for i in range(first, last + 1):
            (m.folder / f"stream{i}.ts").write_bytes(b"x")
            os.utime(m.folder / f"stream{i}.ts", (t0 + 6 * i, t0 + 6 * i))
    segments(0, 0, now[0])
    _playlist(m.folder, 0, ["stream0.ts"], mtime=now[0])
    read = Path.read_bytes
    # A stalled first pass: stream0 is seen, but gone (OBS's short playlist moved on) before it goes up.
    monkeypatch.setattr(Path, "read_bytes", lambda p: (_ for _ in ()).throw(FileNotFoundError(p))
                        if p.name == "stream0.ts" else read(p))
    m.step()
    sid = m.session
    segments(1, 3, now[0])
    now[0] += 18
    _playlist(m.folder, 2, ["stream2.ts", "stream3.ts"], mtime=now[0])
    put = s3.put_object
    s3.put_object = lambda **kw: (_ for _ in ()).throw(OSError("offline")) if kw["Key"].endswith("stream2.ts") else put(**kw)
    with pytest.raises(OSError):
        m.step()                                 # (and run() tries again: moved once, not twice)
    s3.put_object = put
    m.step()
    m.shot()
    for i in range(4, 22):
        now[0] += 6
        segments(i, i, 1000.0)
        _playlist(m.folder, i, [f"stream{i}.ts"], ended=i == 21, mtime=now[0])
        m.step()
    recs, full = _kept(s3, sid)
    assert "stream0.ts" not in full and "stream1.ts" not in full and "stream2.ts" in full
    assert recs[0]["since"] == 1012 and recs[0]["ended"] == 1012 + 20 * 6   # where stream2 starts on the PC's clock

    monkeypatch.undo()
    s3, now = FakeS3(), [5000.0]                  # the booth started with OBS already streaming
    m = Mirror(tmp_path / "hls2", "bkt", client=s3, status_file=tmp_path / "live2.json", clock=lambda: now[0], keep_days=7)
    m.folder.mkdir()
    m.clear()
    segments(0, 2, now[0] - 12)
    _playlist(m.folder, 0, ["stream0.ts", "stream1.ts", "stream2.ts"], mtime=now[0])
    now[0] += 3                                   # (read a while after OBS wrote it)
    m.step()
    assert m.recordings[0]["since"] == 4988       # stream0, two segments before the playlist's newest

def test_game_sound_records_the_named_output_and_keeps_its_fader(caplog):
    from commentator import obs_setup

    devices = [{"itemName": "Default", "itemValue": "default"},
               {"itemName": "BenQ PJ (NVIDIA High Definition Audio)", "itemValue": "benq"},
               {"itemName": "Realtek Digital Output (Realtek(R) Audio)", "itemValue": "spdif"},
               {"itemName": "Speakers (Realtek(R) Audio)", "itemValue": "spk"}]

    class FakeObs:
        def __init__(self):
            self.calls, self.device = [], None
            self.inputs = {"Desktop Audio": "wasapi_output_capture"}
            self.in_scene = set()

        def call(self, request, data=None):
            self.calls.append((request, data))
            if request == "CreateInput":
                self.inputs[data["inputName"]] = data["inputKind"]
                self.in_scene.add(data["inputName"])
                self.device = data["inputSettings"]["device_id"]
            if request == "CreateSceneItem":
                self.in_scene.add(data["sourceName"])
            if request == "GetSceneItemId" and data["sourceName"] not in self.in_scene:
                raise live_stream.ObsError("No source was found")
            return {"GetInputList": {"inputs": [{"inputName": n, "unversionedInputKind": k}
                                                for n, k in self.inputs.items()]},
                    "GetSpecialInputs": {"desktop1": "Desktop Audio"},
                    "GetCurrentProgramScene": {"currentProgramSceneName": "Scene"},
                    "GetInputPropertiesListPropertyItems": {"propertyItems": devices},
                    "GetInputSettings": {"inputSettings": {"device_id": self.device}}}.get(request, {})

    obs = FakeObs()
    assert obs_setup.game_sound(obs, "realtek digital output", -12)
    sent = dict(obs.calls)
    assert sent["CreateInput"]["inputSettings"] == {"device_id": "spdif"}
    assert sent["SetInputVolume"] == {"inputName": "Game sound", "inputVolumeDb": -12}

    obs.calls.clear()
    assert obs_setup.game_sound(obs, "Realtek Digital Output")      # already there: fader left alone
    assert [r for r, _ in obs.calls if r.startswith("Set") or r == "CreateInput"] == []
    obs.device = "benq"                                              # pointed elsewhere: pointed back
    obs.calls.clear()
    assert obs_setup.game_sound(obs, "Realtek Digital Output")
    assert dict(obs.calls)["SetInputSettings"]["inputSettings"] == {"device_id": "spdif"}
    assert "SetInputVolume" not in dict(obs.calls)

    obs.calls.clear()
    assert not obs_setup.game_sound(obs, "Realtek")                  # two outputs match: neither
    assert not obs_setup.game_sound(obs, "Optical")
    assert [r for r, _ in obs.calls if r.startswith("Set") or r == "CreateInput"] == []
    assert "more than one" in caplog.text and "no output" in caplog.text

    obs.in_scene.clear()                                             # another scene on air: added to it
    assert obs_setup.game_sound(obs, "Realtek Digital Output")
    assert dict(obs.calls)["CreateSceneItem"]["sourceName"] == "Game sound"
    obs.inputs["Game sound"] = "wasapi_process_output_capture"      # the name taken by another kind
    obs.calls.clear()
    assert not obs_setup.game_sound(obs, "Realtek Digital Output")
    assert [r for r, _ in obs.calls if r.startswith(("Set", "Create"))] == []


async def test_a_rounds_stream_checks_the_game_sound_first_and_starts_anyway(tmp_path, monkeypatch):
    from commentator import obs_setup
    from tests.test_round import _engine as make

    calls = []

    class FakeObs:
        def __init__(self, *a):
            pass

        def start(self):
            calls.append("start")
            return True

    def game_sound(obs, device, db):
        calls.append(("game sound", device, db))
        raise RuntimeError("OBS said no")
    monkeypatch.setattr(live_stream, "Obs", FakeObs)
    monkeypatch.setattr(obs_setup, "game_sound", game_sound)
    eng = make(tmp_path)
    eng.cfg.source.type = "connector_log"
    eng.cfg.publish.bucket = "bkt"
    eng.cfg.live.enabled = True
    eng._live_round_start()
    await asyncio.sleep(0.05)
    assert calls == ["start"]                                        # not configured: not checked
    calls.clear()
    eng.cfg.live.game_sound_device = "Realtek Digital Output"
    eng._live_round_start()
    await asyncio.sleep(0.05)
    assert calls == [("game sound", "Realtek Digital Output", -10.0), "start"]


def test_downloads_trust_certifis_roots_when_the_system_store_has_none(tmp_path, monkeypatch):
    # A Windows PC that hasn't fetched a site's root yet: the default context's store comes up empty.
    import ssl

    from commentator import tls

    empty = tmp_path / "none.pem"
    empty.write_text("")
    monkeypatch.setenv("SSL_CERT_FILE", str(empty))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", lambda self, purpose=None: None)
    assert tls.context().cert_store_stats()["x509_ca"] > 50


def test_without_a_bucket_each_stream_is_kept_on_the_pc_as_one_file(tmp_path):
    from commentator.local_video import LocalRecorder, recordings

    now = [1000.0]
    videos = tmp_path / "recordings"
    rec = LocalRecorder(videos, 14, clock=lambda: now[0])
    m = Mirror(tmp_path / "hls", None, status_file=tmp_path / "live.json", clock=lambda: now[0], local=rec)
    m.folder.mkdir()
    m.clear()
    m.mark("Pebble Beach · Dan")
    _playlist(m.folder, 0, ["stream0.ts"], mtime=now[0])
    m.step()
    sid = m.session
    for i in range(1, 20):                                          # two minutes, rolling off the live playlist
        now[0] += 6
        _playlist(m.folder, i - 1, [f"stream{i - 1}.ts", f"stream{i}.ts"], mtime=now[0])
        m.step()
        if i == 5:
            m.shot()
    assert json.loads((videos / f"{sid}.json").read_bytes())["ended"] is None   # playable while it records
    now[0] += 6
    _playlist(m.folder, 19, ["stream19.ts"], ended=True, mtime=now[0])
    m.step()
    assert (videos / f"{sid}.ts").read_bytes() == b"".join(f"stream{i}.ts".encode() for i in range(20))
    [kept] = recordings(videos)
    assert {k: kept[k] for k in ("session", "since", "ended", "duration", "shots", "rounds")} == {
        "session": sid, "since": 1000, "ended": 1120, "duration": 120, "shots": True,
        "rounds": [{"at": 0, "label": "Pebble Beach · Dan"}]}
    assert kept["segments"][1] == [len(b"stream0.ts"), len(b"stream1.ts"), 6.0]
    assert not list(m.folder.glob("*.ts"))                          # OBS's own files still tidied

    for i in range(20):                                              # no shots on this one: not kept
        _playlist(m.folder, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
        now[0] += 6
    _playlist(m.folder, 19, ["stream19.ts"], ended=True, mtime=now[0])
    m.step()
    assert [r["session"] for r in recordings(videos)] == [sid]

    m.shot()                                                         # one the booth's killed in the middle of
    for i in range(20):
        _playlist(m.folder, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
        now[0] += 6
    cut = m.session
    now[0] += 15 * 86400                                             # two weeks on, the booth starts again
    m2 = Mirror(tmp_path / "hls", None, status_file=tmp_path / "live.json", clock=lambda: now[0],
                local=LocalRecorder(videos, 14, clock=lambda: now[0]))
    m2.clear()
    assert recordings(videos) == [] and not list(videos.iterdir())   # both past 14 days
    assert cut != sid


def test_a_stream_cut_off_is_closed_on_the_pc_on_the_next_start(tmp_path):
    from commentator.local_video import LocalRecorder, recordings

    now = [1000.0]
    videos = tmp_path / "recordings"
    m = Mirror(tmp_path / "hls", None, clock=lambda: now[0], local=LocalRecorder(videos, 14, clock=lambda: now[0]))
    m.folder.mkdir()
    m.clear()
    m.shot()
    for i in range(20):
        _playlist(m.folder, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
        now[0] += 6
    sid = m.session
    Mirror(tmp_path / "hls", None, clock=lambda: now[0], local=LocalRecorder(videos, 14, clock=lambda: now[0])).clear()
    [kept] = recordings(videos)
    assert (kept["session"], kept["ended"], kept["duration"], kept["shots"]) == (sid, 1120, 120, True)


def test_the_local_copy_goes_on_with_the_bucket_keeping_nothing(tmp_path):
    from commentator.local_video import LocalRecorder, recordings

    s3, now = FakeS3(), [1000.0]
    videos = tmp_path / "recordings"
    m = Mirror(tmp_path / "hls", "bkt", client=s3, clock=lambda: now[0], keep_days=0,
               local=LocalRecorder(videos, 14, clock=lambda: now[0]))
    m.folder.mkdir()
    m.clear()
    m.shot()
    for i in range(20):
        _playlist(m.folder, i, [f"stream{i}.ts"], mtime=now[0])
        m.step()
        now[0] += 6
    _playlist(m.folder, 19, ["stream19.ts"], ended=True, mtime=now[0])
    m.step()
    assert not [k for k in s3.objects if k.startswith("live/s/")] and "live/recordings.json" not in s3.objects
    assert recordings(videos)[0]["duration"] == 120 and m.recordings == []


def test_obs_folder_is_emptied_once_both_copies_are_done_and_a_failing_bucket_doesnt_stop_the_pcs(tmp_path):
    from commentator.local_video import LocalRecorder, recordings

    class Down(FakeS3):
        def put_object(self, **kw):
            raise ConnectionError("no internet")

    now = [1000.0]
    videos = tmp_path / "recordings"
    s3m = Mirror(tmp_path / "hls", "bkt", client=Down(), clock=lambda: now[0])
    pc = Mirror(tmp_path / "hls", None, clock=lambda: now[0], local=LocalRecorder(videos, 14, clock=lambda: now[0]))
    s3m.peers, pc.peers = [pc], [s3m]
    pc.folder.mkdir()
    pc.clear()
    pc.shot()
    for i in range(20):
        _playlist(pc.folder, i, [f"stream{i}.ts"], mtime=now[0])
        pc.step()
        try:
            s3m.step()
        except ConnectionError:
            pass
        now[0] += 6
    _playlist(pc.folder, 19, ["stream19.ts"], ended=True, mtime=now[0])
    pc.step()
    assert recordings(videos)[0]["duration"] == 120
    assert s3m.session and (pc.folder / "stream19.ts").exists()     # left for the bucket's copy
    s3m.client = FakeS3()                                            # the internet's back
    s3m.step()
    assert s3m.session is None and json.loads(s3m.client.objects["live/status.json"][0]) == {"live": False}
    assert not list(pc.folder.iterdir())


def test_a_video_windows_wont_let_go_of_stays_till_the_next_prune(tmp_path, monkeypatch):
    from pathlib import Path

    from commentator.local_video import LocalRecorder, recordings

    now = [1000.0]
    rec = LocalRecorder(tmp_path, 14, clock=lambda: now[0])
    rec.begin("19700101-001640-aaaaaa", now[0])
    rec.rec["shots"] = True
    for _ in range(20):
        rec.add(b"x", 6.0)
    rec.end()
    now[0] += 15 * 86400
    real = Path.unlink

    def locked(self, missing_ok=False):
        if self.suffix == ".ts" and "aaaaaa" in self.name:
            raise PermissionError("being watched")
        real(self, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", locked)
    rec.begin("19700116-001640-bbbbbb", now[0])                     # the new stream records all the same
    rec.add(b"y", 6.0)
    assert rec.rec["segments"] == [[0, 1, 6.0]]
    assert [r["session"] for r in recordings(tmp_path)] == ["19700116-001640-bbbbbb", "19700101-001640-aaaaaa"]
    monkeypatch.setattr(Path, "unlink", real)
    rec.prune()
    assert [r["session"] for r in recordings(tmp_path)] == ["19700116-001640-bbbbbb"]


def test_a_league_rounds_stream_is_kept_till_its_weeks_deadline(tmp_path):
    import time as _t

    day = 86400
    start = _t.mktime(_t.strptime("2026-11-01", "%Y-%m-%d"))
    s3, now = FakeS3(), [start]
    status = tmp_path / "live.json"
    m = Mirror(tmp_path / "hls", "bkt", client=s3, status_file=status, clock=lambda: now[0], keep_days=7)
    m.folder.mkdir()
    m.clear()
    m.league("2026-12-06")                                          # played five weeks early (no board needed)
    for i in range(20):
        _playlist(m.folder, i, [f"stream{i}.ts"], ended=i == 19, mtime=now[0])
        m.step()
        if i == 0:
            sid = m.session
            m.shot()
        now[0] += 6
    recs, _ = _kept(s3, sid)
    assert recs[0]["keep_until"] == "2026-12-06"
    for days, kept in ((30, True), (35 + 7, True), (35 + 9, False)):   # past keep_days, till a week past the deadline
        now[0] = start + days * day
        Mirror(tmp_path / "hls", "bkt", client=s3, status_file=status, clock=lambda: now[0], keep_days=7).clear()
        assert bool([k for k in s3.objects if k.startswith(f"live/s/{sid}/")]) is kept, days


def test_a_stream_is_on_the_page_only_once_its_playlist_is_up(tmp_path):
    class Flaky(FakeS3):
        fail = True

        def put_object(self, Bucket, Key, **kw):
            if self.fail and Key.endswith("stream.m3u8"):
                raise OSError("S3 unreachable")
            super().put_object(Bucket, Key, **kw)

    s3, now = Flaky(), [1000.0]
    m = Mirror(tmp_path / "hls", "bkt", client=s3, clock=lambda: now[0])
    m.folder.mkdir()
    _playlist(m.folder, 0, ["stream0.ts"], mtime=now[0])
    try:
        m.step()
    except OSError:
        pass
    assert m.session and not m.on_page
    s3.fail = False
    now[0] += 6
    _playlist(m.folder, 1, ["stream0.ts", "stream1.ts"], mtime=now[0])
    m.step()
    assert m.on_page



def test_a_failing_upload_is_retried_at_once_and_logged_once_then_now_and_then(tmp_path, caplog, monkeypatch):
    import logging
    import threading
    import time

    caplog.set_level(logging.INFO)
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    s3 = FakeS3()
    m = Mirror(tmp_path / "hls", "bkt", client=s3)
    m.upload_retry, m.upload_log_every = 1.0, 100.0
    waits, calls = [], []
    m.clear = lambda: None

    def wait(t):
        waits.append(t)
        now[0] += 40
        return len(calls) >= 7
    m._stop.wait = wait

    def step():
        calls.append(1)
        if len(calls) in (1, 2, 3, 5):
            raise OSError("S3 unreachable")
        if len(calls) == 6:
            m._put("stream0.ts", b"x", "no-cache")   # the 4th pass had nothing to send: not a recovery
    m.step = step
    t = threading.Thread(target=m.run, args=(0.5,))
    t.start()
    t.join(5)
    assert waits == [0.5, 1.0] * 3 + [0.5] + [0.5, 1.0] + [0.5] * 3   # (no longer than the playlist keeps a segment)
    assert caplog.text.count("Live stream upload failed") == 1
    assert caplog.text.count("still failing (3 tries)") == 1   # (once it's been upload_log_every)
    assert "working again" not in caplog.text.split("still failing (4 tries)")[0]
    assert caplog.text.count("working again after 4 failed tries") == 1


def _tidy_tries(tmp_path, monkeypatch, fresh_from=None):
    """When each start-up clear() was tried (fake monotonic seconds); OBS starts writing a stream at
    `fresh_from`."""
    import threading
    import time

    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    m = Mirror(tmp_path / "hls", "bkt", client=FakeS3(), keep_days=7, clock=lambda: now[0])
    m.retry_seconds, m.retry_max, m.upload_retry = 10.0, 40.0, 5.0
    tried = []

    def clear():
        tried.append(now[0])
        if len(tried) < 5:
            raise OSError("S3 unreachable")
    m.clear = clear
    m.step = lambda: None
    m._fresh = lambda: fresh_from is not None and now[0] >= fresh_from

    def wait(t):
        now[0] += t
        return len(tried) >= 5
    m._stop.wait = wait
    t = threading.Thread(target=m.run, args=(1.0,))
    t.start()
    t.join(5)
    return tried


def test_the_start_up_tidy_backs_off(tmp_path, monkeypatch):
    assert _tidy_tries(tmp_path, monkeypatch) == [0, 10, 30, 70, 110]


def test_the_start_up_tidy_is_tried_soon_once_obs_is_streaming(tmp_path, monkeypatch):
    # (OBS's playlist only keeps the last few segments: the tidy has to work before they're gone)
    assert _tidy_tries(tmp_path, monkeypatch, fresh_from=33) == [0, 10, 30, 35, 40]


def test_a_fresh_playlist_is_one_obs_wrote_lately(tmp_path):
    now = [1000.0]
    m = Mirror(tmp_path / "hls", "bkt", client=FakeS3(), clock=lambda: now[0], stale_seconds=20)
    assert not m._fresh()
    m.folder.mkdir()
    _playlist(m.folder, 0, ["stream0.ts"], mtime=990)
    assert m._fresh()
    now[0] = 1011
    assert not m._fresh()


def test_old_local_recordings_go_as_a_stream_ends_not_while_it_starts(tmp_path):
    from commentator.local_video import LocalRecorder, recordings

    now = [1000.0]
    rec = LocalRecorder(tmp_path, 14, clock=lambda: now[0])
    rec.begin("19700101-001640-aaaaaa", now[0])
    rec.rec["shots"] = True
    for _ in range(20):
        rec.add(b"x", 6.0)
    rec.end()
    now[0] += 15 * 86400
    rec.begin("19700116-001640-bbbbbb", now[0])
    assert len(recordings(tmp_path)) == 2
    rec.rec["shots"] = True
    for _ in range(20):
        rec.add(b"y", 6.0)
    rec.end()
    assert [r["session"] for r in recordings(tmp_path)] == ["19700116-001640-bbbbbb"]
