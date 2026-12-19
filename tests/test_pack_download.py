import hashlib
import json
import threading
import zipfile
from contextlib import contextmanager

import pytest

from commentator import pack_download
from commentator.config import CannedConfig


def _pack(path, version):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("manifest.json", json.dumps({"pack": "en-roast", "version": version,
                                                "types": {"flight": {"cells": {}}}}))
        z.writestr("audio/a.ogg", b"x" * 5000)
    return path.read_bytes()


class Resp:
    def __init__(self, status, body=b"", data=None):
        self.status_code, self.body, self.data = status, body, data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.data

    def iter_bytes(self, n):
        for i in range(0, len(self.body), 1000):
            yield self.body[i:i + 1000]


class Client:
    """httpx's get and stream over a published index and pack, honouring Range (or not: `ranges`)."""

    def __init__(self, index, blobs, ranges=True, cut=None):
        self.index, self.blobs, self.ranges, self.cut, self.asked = index, blobs, ranges, cut, []

    def get(self, url, **kw):
        assert url == pack_download.INDEX
        return Resp(200, data=self.index)

    @contextmanager
    def stream(self, method, url, headers=None, **kw):
        body = self.blobs[url]
        rng = (headers or {}).get("Range")
        self.asked.append(rng)
        if rng and self.ranges:
            r = Resp(206, body[int(rng[6:-1]):])
        else:
            r = Resp(200, body)
        if self.cut is not None:   # the connection drops after `cut` bytes
            whole, cut = r.body, self.cut
            self.cut = None

            def broken(n):
                yield whole[:cut]
                raise ConnectionError("dropped")
            r.iter_bytes = broken
        yield r


def _published(tmp_path, version=2):
    data = _pack(tmp_path / "src.zip", version)
    entry = {"file": f"en-roast-v{version}.zip", "version": version, "size": len(data),
             "sha256": hashlib.sha256(data).hexdigest()}
    return data, {"format": 1, "packs": {"en-roast": entry}}, {pack_download.BASE + entry["file"]: data}


def test_a_missing_pack_downloads_resumes_after_a_drop_and_is_checked(tmp_path):
    data, index, blobs = _published(tmp_path)
    folder = tmp_path / "packs"
    client = Client(index, blobs, cut=3000)
    remote = pack_download.wanted(folder, "roast", client)
    assert remote is not None and remote.version == 2
    with pytest.raises(ConnectionError):
        pack_download.fetch(remote, folder, "roast", client=client)
    assert (folder / "en-roast-v2.zip.part").stat().st_size == 3000 and not (folder / "en-roast.zip").exists()
    seen = []
    out = pack_download.fetch(remote, folder, "roast", lambda d, t: seen.append((d, t)), client=client)
    assert client.asked == [None, "bytes=3000-"]
    assert out.read_bytes() == data and seen[-1] == (len(data), len(data))
    assert [p.name for p in folder.iterdir()] == ["en-roast.zip"]
    assert pack_download.installed_version(folder, "roast") == 2
    assert pack_download.wanted(folder, "roast", client) is None   # up to date: nothing to fetch
    _, newer, _ = _published(tmp_path, 3)
    assert pack_download.wanted(folder, "roast", Client(newer, {})).version == 3


def test_a_server_ignoring_the_range_restarts_and_a_bad_hash_is_thrown_away(tmp_path):
    data, index, blobs = _published(tmp_path)
    folder = tmp_path / "packs"
    folder.mkdir()
    (folder / "en-roast-v2.zip.part").write_bytes(b"junk")
    (folder / "en-roast-v1.zip.part").write_bytes(b"old")   # an older version's: dropped
    (folder / "en-adult-v4.zip.part").write_bytes(b"other")   # another pack's: kept to resume
    remote = pack_download.wanted(folder, "roast", Client(index, blobs))
    pack_download.fetch(remote, folder, "roast", client=Client(index, blobs, ranges=False))
    assert (folder / "en-roast.zip").read_bytes() == data
    assert [p.name for p in folder.glob("*.part")] == ["en-adult-v4.zip.part"]
    (folder / "en-adult-v4.zip.part").unlink()
    remote.sha256 = "0" * 64
    (folder / "en-roast.zip").unlink()
    with pytest.raises(RuntimeError, match="hash"):
        pack_download.fetch(remote, folder, "roast", client=Client(index, blobs))
    assert not list(folder.iterdir())


def test_an_index_of_a_newer_format_or_without_the_pack_is_refused(tmp_path):
    _, index, _ = _published(tmp_path)
    with pytest.raises(ValueError, match="format 2"):
        pack_download.wanted(tmp_path, "roast", Client({**index, "format": 2}, {}))
    with pytest.raises(ValueError, match="no adult pack"):
        pack_download.wanted(tmp_path, "adult", Client(index, {}))


def test_the_install_waits_out_a_zip_the_booth_has_open(tmp_path, monkeypatch):
    data, index, blobs = _published(tmp_path)
    folder = tmp_path / "packs"
    remote = pack_download.wanted(folder, "roast", Client(index, blobs))
    real, tries = pack_download.Path.replace, []

    def replace(self, target):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("in use")
        return real(self, target)
    monkeypatch.setattr(pack_download.Path, "replace", replace)
    naps = []
    pack_download.fetch(remote, folder, "roast", client=Client(index, blobs), sleep=naps.append)
    assert len(tries) == 3 and naps == [1, 1] and (folder / "en-roast.zip").read_bytes() == data


def test_the_tray_fetches_the_pack_only_with_canned_lines_on_and_one_at_a_time(tmp_path, monkeypatch):
    from commentator import tray

    t = tray.Tray.__new__(tray.Tray)
    t.home, t._pack_lock, t.pack_progress = tmp_path, threading.Lock(), None
    t._refresh, notes, go, seen = (lambda *a: None), [], threading.Event(), []
    t.notify = notes.append
    t.cfg = type("C", (), {"canned": CannedConfig(pack="roast", preset="best")})()
    assert t.fetch_pack() is False
    t.cfg.canned = CannedConfig(pack="roast", preset="cheaper")
    data, index, blobs = _published(tmp_path)
    remote = pack_download.wanted(tmp_path / "packs", "roast", Client(index, blobs))
    monkeypatch.setattr(pack_download, "wanted", lambda folder, persona: remote)

    def fetch(remote, folder, persona, progress):
        progress(50, 100)
        seen.append(t.pack_progress)
        go.wait(5)
        (folder / "en-roast.zip").parent.mkdir(parents=True, exist_ok=True)
        (folder / "en-roast.zip").write_bytes(data)
    monkeypatch.setattr(pack_download, "fetch", fetch)
    assert t.fetch_pack() is True
    assert t.fetch_pack() is False   # one already downloading
    go.set()
    for _ in range(100):
        if not t._pack_lock.locked():
            break
        threading.Event().wait(0.05)
    assert seen == [("roast", 50, 100)] and t.pack_progress is None and not t._pack_lock.locked()
    assert notes[0].startswith("Downloading the roast pack (0 MB)") and "written live" in notes[0]
    assert notes[-1] == "The roast pack is downloaded and ready."


def test_publish_uploads_the_pack_then_the_index_then_drops_the_old_file(tmp_path):
    import subprocess
    import sys

    sys.path.insert(0, str(pack_download.Path(__file__).resolve().parents[1] / "tools" / "packs"))
    import publish

    zip_ = tmp_path / "en-roast.zip"
    _pack(zip_, 3)
    calls, index = [], {"format": 1, "packs": {"en-roast": {"file": "en-roast-v2.zip", "version": 2,
                                                            "size": 1, "sha256": "x"},
                                               "en-adult": {"file": "en-adult-v1.zip", "version": 1,
                                                            "size": 1, "sha256": "y"}}}

    def run(cmd, **kw):
        calls.append(cmd[1:3] + ([pack_download.Path(cmd[4]).name] if cmd[2] == "upload" else []))
        if cmd[2] == "upload" and cmd[4].endswith("packs.json"):
            calls[-1].append(json.loads(pack_download.Path(cmd[4]).read_text()))
        out = {"view": json.dumps({"assets": [{"name": "packs.json"}, {"name": "en-roast-v2.zip"},
                                              {"name": "en-adult-v1.zip"}]}),
               "download": json.dumps(index)}.get(cmd[2], "")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    dry = publish.publish([zip_], upload=False, run=run)
    assert dry["upload"] == ["en-roast-v3.zip"] and dry["delete"] == ["en-roast-v2.zip"]
    assert [c[1] for c in calls] == ["view", "download"]
    calls.clear()
    publish.publish([zip_], upload=True, run=run)
    assert json.loads((tmp_path / "packs.previous.json").read_text())["packs"] == index["packs"]
    assert [c[1:3] for c in calls[2:]] == [["upload", "en-roast-v3.zip"], ["upload", "packs.json"],
                                           ["delete-asset"]]
    new = calls[3][3]["packs"]
    assert new["en-roast"]["version"] == 3 and new["en-roast"]["file"] == "en-roast-v3.zip"
    assert new["en-roast"]["sha256"] == hashlib.sha256(zip_.read_bytes()).hexdigest()
    assert new["en-adult"] == index["packs"]["en-adult"]
    index["packs"]["en-roast"]["version"] = 3
    with pytest.raises(SystemExit, match="higher --version"):
        publish.publish([zip_], upload=True, run=run)


def test_choosing_another_pack_mid_download_stops_it_and_fetches_the_new_one(tmp_path, monkeypatch):
    from commentator import tray

    t = tray.Tray.__new__(tray.Tray)
    t.home, t._pack_lock, t.pack_progress = tmp_path, threading.Lock(), None
    t._refresh, notes, got, done = (lambda *a: None), [], [], threading.Event()
    t.notify = notes.append
    t.cfg = type("C", (), {"canned": CannedConfig(pack="roast", preset="cheaper")})()
    monkeypatch.setattr(pack_download, "wanted", lambda folder, persona: pack_download.Remote(
        f"en-{persona}", f"en-{persona}-v1.zip", 1, 10, "x"))

    def fetch(remote, folder, persona, progress):
        got.append(persona)
        if persona == "roast":
            t.cfg.canned = CannedConfig(pack="adult", preset="cheaper")
            progress(1, 10)   # raises: adult is chosen now
        else:
            done.set()
    monkeypatch.setattr(pack_download, "fetch", fetch)
    assert t.fetch_pack()
    assert done.wait(5) and got == ["roast", "adult"]
    assert not any("didn't finish" in n for n in notes)


def test_publish_refuses_a_release_whose_index_is_gone(tmp_path):
    import subprocess
    import sys

    sys.path.insert(0, str(pack_download.Path(__file__).resolve().parents[1] / "tools" / "packs"))
    import publish

    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"assets": [{"name": "en-roast-v2.zip"}]}), "")
    with pytest.raises(SystemExit, match="no packs.json"):  # (a first publish uploads an empty one first)
        publish.publish([_pack(tmp_path / "en-roast.zip", 3) and tmp_path / "en-roast.zip"], upload=True, run=run)


def test_a_newer_pack_published_mid_download_is_fetched_instead(tmp_path, monkeypatch):
    from commentator import tray

    t = tray.Tray.__new__(tray.Tray)
    t.home, t._pack_lock, t.pack_progress = tmp_path, threading.Lock(), None
    t._refresh, notes, got = (lambda *a: None), [], []
    t.notify = notes.append
    t.cfg = type("C", (), {"canned": CannedConfig(pack="roast", preset="cheaper")})()
    versions = iter([1, 2])
    monkeypatch.setattr(pack_download, "wanted", lambda folder, persona: (lambda v: pack_download.Remote(
        "en-roast", f"en-roast-v{v}.zip", v, 10, "x"))(next(versions)))

    def fetch(remote, folder, persona, progress):
        got.append(remote.file)
        if remote.version == 1:
            raise RuntimeError("HTTP 404")   # deleted as the newer went up
    monkeypatch.setattr(pack_download, "fetch", fetch)
    t._pack_lock.acquire()   # (as fetch_pack takes it)
    t._fetch_pack("roast", tmp_path / "packs")
    assert got == ["en-roast-v1.zip", "en-roast-v2.zip"] and notes[-1].startswith("The roast pack is downloaded")


def test_a_first_publish_makes_the_release_with_an_index_before_any_pack(tmp_path):
    import subprocess
    import sys

    sys.path.insert(0, str(pack_download.Path(__file__).resolve().parents[1] / "tools" / "packs"))
    import publish

    calls = []

    def run(cmd, **kw):
        step = cmd[2] if cmd[2] != "upload" else pack_download.Path(cmd[4]).name
        if step == "packs.json":
            step += f":{len(json.loads(pack_download.Path(cmd[4]).read_text())['packs'])}"
        calls.append(step)
        return subprocess.CompletedProcess(cmd, 1 if cmd[2] == "view" else 0, "", "")
    zip_ = tmp_path / "en-roast.zip"
    _pack(zip_, 1)
    publish.publish([zip_], upload=True, run=run)
    assert calls == ["view", "create", "packs.json:0", "en-roast-v1.zip", "packs.json:1"]
