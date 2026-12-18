"""The move from Shotcast to RoundLocker on a PC that ran Shotcast: its folders, the paths written
into them, OBS's profile and scene collection, the Start-with-Windows value and the environment."""
import configparser
import json
import sys
import types
from pathlib import Path, PureWindowsPath

import pytest

from commentator import appdir, cloud, obs_setup, tray
from commentator.config import load_config


@pytest.fixture(autouse=True)
def _no_real_registry(monkeypatch):
    """An empty HKCU in place of the real one (on Windows, tray.migrate would move the machine's own
    settings and Run value); a test with its own fake sets it over this."""
    monkeypatch.setitem(sys.modules, "winreg", _Keys({}))


def _ini(path: Path) -> configparser.ConfigParser:
    ini = configparser.ConfigParser(interpolation=None, strict=False, delimiters=("=",))
    ini.optionxform = str
    ini.read(path, encoding="utf-8-sig")
    return ini


def test_the_folder_is_the_old_one_until_its_moved_and_the_new_one_after(tmp_path):
    assert appdir.folder(tmp_path) == tmp_path / "RoundLocker"   # (a new PC)
    (tmp_path / "Shotcast" / "logs").mkdir(parents=True)
    (tmp_path / "Shotcast" / "season.db").write_text("rounds")
    assert appdir.folder(tmp_path) == tmp_path / "Shotcast"
    assert appdir.migrate(tmp_path) == (tmp_path / "Shotcast", tmp_path / "RoundLocker")
    assert appdir.folder(tmp_path) == tmp_path / "RoundLocker" and not (tmp_path / "Shotcast").exists()
    assert (tmp_path / "RoundLocker" / "season.db").read_text() == "rounds"
    assert appdir.migrate(tmp_path) is None   # (done)


def test_a_folder_that_cant_be_moved_stays_in_use_whole(tmp_path, monkeypatch):
    (tmp_path / "Shotcast").mkdir()
    (tmp_path / "Shotcast" / "season.db").write_text("rounds")
    monkeypatch.setattr(appdir.os, "rename", lambda *a: (_ for _ in ()).throw(PermissionError("in use")))
    monkeypatch.setattr(appdir, "notes", [])
    assert appdir.migrate(tmp_path) is None
    assert appdir.folder(tmp_path) == tmp_path / "Shotcast" and not (tmp_path / "RoundLocker").exists()
    assert (tmp_path / "Shotcast" / "season.db").read_text() == "rounds"
    assert "in use" in appdir.notes[0] and "trying again" in appdir.notes[0]


def test_an_empty_new_folder_gives_way_and_a_used_one_is_kept(tmp_path):
    (tmp_path / "Shotcast").mkdir()
    (tmp_path / "RoundLocker").mkdir()
    assert appdir.migrate(tmp_path) and (tmp_path / "RoundLocker").is_dir() and not (tmp_path / "Shotcast").exists()
    (tmp_path / "Shotcast").mkdir()
    (tmp_path / "Shotcast" / "a").write_text("old")
    (tmp_path / "RoundLocker" / "b").write_text("new")
    assert appdir.migrate(tmp_path) is None   # (both in use: neither is touched)
    assert appdir.folder(tmp_path) == tmp_path / "RoundLocker" and (tmp_path / "Shotcast" / "a").exists()
    (tmp_path / "Shotcast" / "config.yaml").write_text("x: 1\n")   # (settings in the old one, a stray file in the new)
    assert appdir.migrate(tmp_path) is None and appdir.folder(tmp_path) == tmp_path / "Shotcast"
    (tmp_path / "RoundLocker" / "config.yaml").write_text("x: 2\n")
    assert appdir.folder(tmp_path) == tmp_path / "RoundLocker"
    (tmp_path / "Shotcast" / "cloud").mkdir()
    (tmp_path / "Shotcast" / "cloud" / "device.json").write_text("{}")   # (a pairing comes first)
    assert appdir.folder(tmp_path) == tmp_path / "Shotcast"


def test_the_environment_is_read_under_the_new_names_first_then_the_old(monkeypatch):
    monkeypatch.delenv("ROUNDLOCKER_READY_FILE", raising=False)
    monkeypatch.delenv("SHOTCAST_READY_FILE", raising=False)
    assert appdir.env("READY_FILE") is None and appdir.env("READY_FILE", "x") == "x"
    monkeypatch.setenv("SHOTCAST_READY_FILE", "old")
    assert appdir.env("READY_FILE") == "old"
    monkeypatch.setenv("ROUNDLOCKER_READY_FILE", "new")
    assert appdir.env("READY_FILE") == "new"
    monkeypatch.setenv("SHOTCAST_CLOUD_PREVIEW", "1")
    monkeypatch.setattr(cloud, "ENABLED", False)
    assert cloud.enabled()


def test_paths_into_the_old_folder_are_pointed_at_the_new_one_however_theyre_written():
    old, new = PureWindowsPath(r"C:\Users\Al\AppData\Local\Shotcast"), PureWindowsPath(r"C:\Users\Al\AppData\Local\RoundLocker")
    text = ("a: C:\\Users\\Al\\AppData\\Local\\Shotcast\\obs\\obs64.exe\n"
            'b: "c:\\\\users\\\\al\\\\appdata\\\\local\\\\shotcast\\\\videos"\n'
            "c: C:/Users/Al/AppData/Local/Shotcast/live\n"
            "d: C:\\Users\\Al\\AppData\\Local\\Shotcast\n"
            "e: C:\\Users\\Al\\AppData\\Local\\Shotcast2\\x\n"
        "f: C:\\Users\\Al\\AppData\\Local\\Shotcast Archive\\season.db\n"
        "g: C:\\Users\\Al\\AppData\\Local\\Shotcast  # my folder\n"
            "h: C:\\Users\\Al\\AppData\\Local/Shotcast/logs/season.db\n"
            "i: C:/Users/Al/AppData/Local\\Shotcast\\live\n")
    assert appdir.repoint(text, old, new) == (
        "a: C:\\Users\\Al\\AppData\\Local\\RoundLocker\\obs\\obs64.exe\n"
        'b: "C:\\\\Users\\\\Al\\\\AppData\\\\Local\\\\RoundLocker\\\\videos"\n'
        "c: C:/Users/Al/AppData/Local/RoundLocker/live\n"
        "d: C:\\Users\\Al\\AppData\\Local\\RoundLocker\n"
        "e: C:\\Users\\Al\\AppData\\Local\\Shotcast2\\x\n"
        "f: C:\\Users\\Al\\AppData\\Local\\Shotcast Archive\\season.db\n"
        "g: C:\\Users\\Al\\AppData\\Local\\RoundLocker  # my folder\n"
        "h: C:/Users/Al/AppData/Local/RoundLocker/logs/season.db\n"
        "i: C:\\Users\\Al\\AppData\\Local\\RoundLocker\\live\n")


def _old_obs(home: Path, playlist: Path) -> Path:
    """OBS as an earlier setup left it, with the user's own changes."""
    cfg = obs_setup.obs_folder(home) / "config" / "obs-studio"
    obs_setup._ini(cfg / "user.ini", {"Basic": {"Profile": "Shotcast", "ProfileDir": "Shotcast",
                                                "SceneCollection": "Shotcast", "SceneCollectionFile": "Shotcast"},
                                      "General": {"Theme": "Mine"}})
    obs_setup._ini(cfg / "basic" / "profiles" / "Shotcast" / "basic.ini",
                   {"General": {"Name": "Shotcast"}, "AdvOut": {"FFURL": str(playlist), "FFVBitrate": 4000}})
    obs_setup._ini(cfg / "basic" / "profiles" / "Mine" / "basic.ini", {"General": {"Name": "Mine"}})
    scenes = cfg / "basic" / "scenes"
    scenes.mkdir(parents=True)
    for name in ("Shotcast.json", "Shotcast.json.bak"):
        (scenes / name).write_text(json.dumps({"name": "Shotcast", "sources": [{"name": "My camera"}]}))
    return cfg


def test_obs_keeps_the_users_profile_and_scenes_under_the_new_name(tmp_path):
    cfg = _old_obs(tmp_path, tmp_path / "live" / "stream.m3u8")
    assert obs_setup.rename(tmp_path) and not obs_setup.rename(tmp_path)
    profile = _ini(cfg / "basic" / "profiles" / "RoundLocker" / "basic.ini")
    assert profile["General"]["Name"] == "RoundLocker" and profile["AdvOut"]["FFVBitrate"] == "4000"
    assert not (cfg / "basic" / "profiles" / "Shotcast").exists() and (cfg / "basic" / "profiles" / "Mine").exists()
    for name in ("RoundLocker.json", "RoundLocker.json.bak"):
        assert json.loads((cfg / "basic" / "scenes" / name).read_text()) == {
            "name": "RoundLocker", "sources": [{"name": "My camera"}]}
    assert not list((cfg / "basic" / "scenes").glob("Shotcast*"))
    user = _ini(cfg / "user.ini")
    assert dict(user["Basic"]) == {"Profile": "RoundLocker", "ProfileDir": "RoundLocker",
                                   "SceneCollection": "RoundLocker", "SceneCollectionFile": "RoundLocker"}
    assert user["General"]["Theme"] == "Mine"


def test_obs_renames_are_put_back_when_user_ini_cant_follow(tmp_path, monkeypatch):
    cfg = _old_obs(tmp_path, tmp_path / "x.m3u8")

    def fails(*_):
        raise PermissionError("user.ini locked")
    monkeypatch.setattr(obs_setup, "_select", fails)
    with pytest.raises(PermissionError):
        obs_setup.rename(tmp_path)
    assert (cfg / "basic" / "profiles" / "Shotcast").is_dir() and not (cfg / "basic" / "profiles" / "RoundLocker").exists()
    assert sorted(p.name for p in (cfg / "basic" / "scenes").iterdir()) == ["Shotcast.json", "Shotcast.json.bak"]
    assert _ini(cfg / "basic" / "profiles" / "Shotcast" / "basic.ini")["General"]["Name"] == "Shotcast"
    for name in ("Shotcast.json", "Shotcast.json.bak"):
        assert json.loads((cfg / "basic" / "scenes" / name).read_text())["name"] == "Shotcast"


def test_obs_left_on_another_profile_stays_on_it(tmp_path):
    cfg = _old_obs(tmp_path, tmp_path / "x.m3u8")
    obs_setup._ini(cfg / "user.ini", {"Basic": {"Profile": "Mine", "ProfileDir": "Mine"}})
    obs_setup.rename(tmp_path)
    basic = _ini(cfg / "user.ini")["Basic"]
    assert (basic["Profile"], basic["ProfileDir"], basic["SceneCollection"]) == ("Mine", "Mine", "RoundLocker")


def test_obs_with_both_names_already_stays_on_the_one_chosen(tmp_path):
    cfg = _old_obs(tmp_path, tmp_path / "x.m3u8")
    obs_setup._ini(cfg / "basic" / "profiles" / "RoundLocker" / "basic.ini", {"General": {"Name": "RoundLocker"}})
    (cfg / "basic" / "scenes" / "RoundLocker.json").write_text(json.dumps({"name": "RoundLocker", "sources": []}))
    obs_setup.rename(tmp_path)
    assert (cfg / "basic" / "profiles" / "Shotcast").is_dir() and (cfg / "basic" / "scenes" / "Shotcast.json").exists()
    assert set(dict(_ini(cfg / "user.ini")["Basic"]).values()) == {"Shotcast"}


def test_the_trays_first_start_moves_everything_over(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(cloud, "root_base", lambda: tmp_path)
    monkeypatch.setattr(appdir, "notes", [])
    old, new = tmp_path / "Shotcast", tmp_path / "RoundLocker"
    (old / "cloud").mkdir(parents=True)
    (old / "cloud" / "device.json").write_text("{}")
    (old / "config.yaml").write_text(f"live:\n  obs_path: {old}/obs/bin/64bit/obs64.exe\n  other: {old}2/x\n")
    cfg = _old_obs(old, old / "live" / "stream.m3u8")
    assert tray.default_home() == old
    tray.migrate()
    assert tray.default_home() == new and not old.exists() and (new / "cloud" / "device.json").exists()
    assert (new / "config.yaml").read_text() == (
        f"live:\n  obs_path: {new}/obs/bin/64bit/obs64.exe\n  other: {old}2/x\n")
    cfg = new / cfg.relative_to(old)
    assert _ini(cfg / "basic" / "profiles" / "RoundLocker" / "basic.ini")["AdvOut"]["FFURL"] == str(
        new / "live" / "stream.m3u8")
    assert any("Moved" in n for n in appdir.notes) and any("OBS" in n for n in appdir.notes)


def test_paths_left_pointing_into_the_old_folder_are_fixed_at_a_later_start(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(cloud, "root_base", lambda: tmp_path)
    old, new = tmp_path / "Shotcast", tmp_path / "RoundLocker"
    old.mkdir()
    (old / "config.yaml").write_text(f"log_dir: {old}/logs\n")
    (old / "cloud" / "bay-1").mkdir(parents=True)
    (old / "cloud" / "bay-1" / "config.yaml").write_text(f"live:\n  dir: {old}/obs/out\n")
    monkeypatch.setattr(tray, "_repoint", lambda *a, **k: False)   # (stopped right after the move)
    tray.migrate()
    assert (new / "config.yaml").read_text() == f"log_dir: {old}/logs\n"
    (old / "logs").mkdir(parents=True)   # (made again meanwhile by the stale path)
    monkeypatch.undo()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(cloud, "root_base", lambda: tmp_path)
    tray.migrate()
    assert (new / "config.yaml").read_text() == f"log_dir: {new}/logs\n"
    assert (new / "cloud" / "bay-1" / "config.yaml").read_text() == f"live:\n  dir: {new}/obs/out\n"
    assert not (new / appdir.MOVED_MARK).exists()   # (all done)


def test_obs_settings_wait_while_obs_is_running(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(obs_setup, "repoint", lambda *a: calls.append(a))
    (tmp_path / "RoundLocker").mkdir()
    assert not tray._repoint(tmp_path / "Shotcast", tmp_path / "RoundLocker", obs=False) and not calls
    assert tray._repoint(tmp_path / "Shotcast", tmp_path / "RoundLocker") and calls


def test_a_home_given_in_the_old_folder_follows_it_once_moved(tmp_path):
    old, new = tmp_path / "Shotcast", tmp_path / "RoundLocker"
    (old / "mine").mkdir(parents=True)
    assert appdir.follow(old / "mine", tmp_path) == old / "mine"   # (not moved yet)
    appdir.migrate(tmp_path)
    assert appdir.follow(old / "mine", tmp_path) == new / "mine"
    assert appdir.follow(old / "other", tmp_path) == old / "other"   # (nothing there to follow)
    (old / "logs").mkdir(parents=True)   # (made again by a stale path)
    assert appdir.follow(old / "mine", tmp_path) == new / "mine"
    assert appdir.follow(tmp_path / "elsewhere", tmp_path) == tmp_path / "elsewhere"


def test_the_old_home_made_again_by_a_stale_path_still_follows_the_moved_one(tmp_path):
    old, new = tmp_path / "Shotcast", tmp_path / "RoundLocker"
    new.mkdir()
    (new / "config.yaml").write_text("x: 1\n")
    (old / "logs").mkdir(parents=True)   # (a log path still into it)
    assert appdir.follow(old, tmp_path) == new
    (old / "config.yaml").write_text("x: 2\n")   # (a home of its own: kept)
    assert appdir.follow(old, tmp_path) == old


def test_a_config_its_move_couldnt_save_is_read_with_its_paths_moved(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "elsewhere"))
    old, new = tmp_path / "Shotcast", tmp_path / "RoundLocker"
    new.mkdir()
    (new / "config.yaml").write_text(f"db_path: '{old / 'season.db'}'\n")
    assert load_config(new / "config.yaml").db_path == str(old / "season.db")   # (no move under way)
    (new / appdir.MOVED_MARK).write_text(str(old))
    assert load_config(new / "config.yaml").db_path == str(new / "season.db")


def test_a_home_inside_the_old_folder_keeps_it_where_it_is(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(cloud, "root_base", lambda: tmp_path)
    (tmp_path / "Shotcast" / "mine").mkdir(parents=True)
    tray.migrate(tmp_path / "Shotcast" / "mine")
    assert (tmp_path / "Shotcast" / "mine").is_dir() and not (tmp_path / "RoundLocker").exists()


class _Registry:
    HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_SET_VALUE, REG_SZ = 1, 2, 4, 1

    def __init__(self, values, approved=None):
        self.values, self.approved = values, approved

    def OpenKey(self, root, sub, *a):
        values = self.values if sub == tray.RUN_KEY else self.approved
        if values is None:
            raise FileNotFoundError(sub)

        class Key:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        key = Key()
        key.values = values
        return key

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        return key.values[name]

    def SetValueEx(self, key, name, _, kind, value):
        key.values[name] = (value, kind)

    def DeleteValue(self, key, name):
        del key.values[name]


@pytest.mark.parametrize("before, after", [
    ({"Shotcast": ('"C:\\py\\pythonw.exe" -m commentator tray', 1)},
     {"RoundLocker": ('"C:\\py\\pythonw.exe" -m commentator tray', 1)}),
    ({"Shotcast": ("old", 1), "RoundLocker": ("new", 1)}, {"RoundLocker": ("new", 1)}),
    ({"Other": ("x", 1)}, {"Other": ("x", 1)}),
])
def test_start_with_windows_moves_to_the_new_name_with_its_command(monkeypatch, before, after):
    reg = _Registry(dict(before))
    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(**{
        k: getattr(reg, k) for k in ("HKEY_CURRENT_USER", "KEY_QUERY_VALUE", "KEY_SET_VALUE", "REG_SZ", "OpenKey",
                                     "QueryValueEx", "SetValueEx", "DeleteValue")}))
    assert tray.migrate_run_value() == ("Shotcast" in before)
    assert reg.values == after


def test_no_run_key_at_all_is_nothing_to_move(monkeypatch):
    monkeypatch.setitem(sys.modules, "winreg", _Keys({}))
    assert not tray.migrate_run_value((Path(r"C:\Local\Shotcast"), Path(r"C:\Local\RoundLocker")))


def test_start_with_windows_turned_off_in_windows_stays_off(monkeypatch):
    reg = _Registry({"Shotcast": ("cmd", 1)}, {"Shotcast": (b"\x03" + bytes(11), 3), "Other": (b"\x02", 3)})
    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(**{
        k: getattr(reg, k) for k in ("HKEY_CURRENT_USER", "KEY_QUERY_VALUE", "KEY_SET_VALUE", "REG_SZ", "OpenKey",
                                     "QueryValueEx", "SetValueEx", "DeleteValue")}))
    assert tray.migrate_run_value()
    assert reg.values == {"RoundLocker": ("cmd", 1)}
    assert reg.approved == {"RoundLocker": (b"\x03" + bytes(11), 3), "Other": (b"\x02", 3)}


def test_start_with_windows_turned_off_stays_off_if_its_move_stops_halfway(monkeypatch):
    reg = _Registry({"Shotcast": ("cmd", 1)}, {"Shotcast": (b"\x03" + bytes(11), 3)})

    def fail(key, name, _, kind, value):
        if name == "RoundLocker" and key.values is reg.values:
            raise OSError("can't write")
        key.values[name] = (value, kind)
    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(**{
        k: getattr(reg, k) for k in ("HKEY_CURRENT_USER", "KEY_QUERY_VALUE", "KEY_SET_VALUE", "REG_SZ", "OpenKey",
                                     "QueryValueEx", "DeleteValue")}, SetValueEx=fail))
    with pytest.raises(OSError):
        tray.migrate_run_value()
    assert reg.values == {"Shotcast": ("cmd", 1)} and reg.approved["Shotcast"] == (b"\x03" + bytes(11), 3)


def test_start_with_windows_follows_its_home_into_the_moved_folder(monkeypatch):
    old, new = Path(r"C:\Users\Al\AppData\Local\Shotcast"), Path(r"C:\Users\Al\AppData\Local\RoundLocker")
    reg = _Registry({"Shotcast": (f'"C:\\py\\pythonw.exe" -m commentator tray --home "{old}\\mine"', 1)})
    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(**{
        k: getattr(reg, k) for k in ("HKEY_CURRENT_USER", "KEY_QUERY_VALUE", "KEY_SET_VALUE", "REG_SZ", "OpenKey",
                                     "QueryValueEx", "SetValueEx", "DeleteValue")}))
    assert tray.migrate_run_value((old, new))
    assert reg.values == {"RoundLocker": (f'"C:\\py\\pythonw.exe" -m commentator tray --home "{new}\\mine"', 1)}
    assert not tray.migrate_run_value((old, new))   # (done)


class _Keys:
    """HKCU as a dict of keys (each a dict of name -> (value, kind)), for the settings key's move."""
    HKEY_CURRENT_USER, KEY_READ, KEY_QUERY_VALUE, KEY_SET_VALUE, REG_SZ, REG_DWORD = 1, 2, 1, 2, 1, 4

    def __init__(self, keys, fail_at=None):
        self.keys, self.fail_at = keys, fail_at

    def _key(self, sub, values):
        class Key(dict):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        key = Key()
        key.sub, key.values = sub, values
        return key

    def OpenKey(self, root, sub, *a):
        if sub not in self.keys:
            raise FileNotFoundError(sub)
        return self._key(sub, self.keys[sub])

    def CreateKey(self, root, sub):
        return self._key(sub, self.keys.setdefault(sub, {}))

    def EnumValue(self, key, i):
        items = list(key.values.items())
        if i == self.fail_at or i >= len(items):
            e = OSError(22, "Access denied" if i == self.fail_at else "No more data is available")
            e.winerror = 5 if i == self.fail_at else 259
            raise e
        name, (value, kind) = items[i]
        return name, value, kind

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        return key.values[name]

    def SetValueEx(self, key, name, _, kind, value):
        key.values[name] = (value, kind)

    def DeleteKey(self, root, sub):
        del self.keys[sub]


def test_the_settings_move_to_the_new_key_without_overwriting_what_the_installer_wrote(monkeypatch):
    reg = _Keys({r"Software\Shotcast": {"CheckForUpdates": (0, 4), "GSProDir": (r"C:\Old", 1),
                                        "GSProDirApplied": (r"C:\Old", 1), "InstallUpdates": (0, 4)},
                 r"Software\RoundLocker": {"GSProDir": (r"D:\New", 1)}})
    monkeypatch.setitem(sys.modules, "winreg", reg)
    # Before it's moved, each setting is read from either key, the new one first.
    assert not tray.checks_for_updates() and not tray.installs_updates() and tray.notifies_when_ready()
    assert tray.pending_installer_gspro_dir() == r"D:\New"
    assert tray.migrate_settings()
    assert reg.keys == {r"Software\RoundLocker": {"GSProDir": (r"D:\New", 1), "CheckForUpdates": (0, 4),
                                                  "GSProDirApplied": (r"C:\Old", 1), "InstallUpdates": (0, 4)}}
    assert not tray.checks_for_updates() and not tray.installs_updates()
    assert tray.pending_installer_gspro_dir() == r"D:\New"
    assert not tray.migrate_settings()   # (done)
    tray.set_checks_for_updates(True)
    assert tray.checks_for_updates() and r"Software\Shotcast" not in reg.keys


def test_settings_that_cant_all_be_read_stay_in_the_old_key(monkeypatch):
    reg = _Keys({r"Software\Shotcast": {"CheckForUpdates": (0, 4), "InstallUpdates": (0, 4)}}, fail_at=1)
    monkeypatch.setitem(sys.modules, "winreg", reg)
    with pytest.raises(OSError):
        tray.migrate_settings()
    assert r"Software\Shotcast" in reg.keys and not tray.installs_updates()   # (read from there till then)
    reg.fail_at = None
    assert tray.migrate_settings() and not tray.installs_updates() and r"Software\Shotcast" not in reg.keys


def test_a_folder_that_cant_be_marked_isnt_moved_yet(tmp_path, monkeypatch):
    old = tmp_path / "Shotcast"
    old.mkdir()
    write = Path.write_text

    def full(self, *a, **k):
        if self.name == appdir.MOVED_MARK:
            raise OSError("disk full")   # (so its move couldn't be followed through)
        return write(self, *a, **k)
    monkeypatch.setattr(Path, "write_text", full)
    assert appdir.migrate(tmp_path) is None and old.is_dir() and not (tmp_path / "RoundLocker").exists()
    monkeypatch.setattr(Path, "write_text", write)
    assert appdir.migrate(tmp_path) == (old, tmp_path / "RoundLocker")
    assert (tmp_path / "RoundLocker" / appdir.MOVED_MARK).exists()


def test_turning_start_with_windows_off_also_drops_the_old_value_its_move_left(monkeypatch):
    reg = _Registry({"Shotcast": ("cmd", 1), "RoundLocker": ("cmd", 1), "Other": ("x", 1)})
    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(**{
        k: getattr(reg, k) for k in ("HKEY_CURRENT_USER", "KEY_QUERY_VALUE", "KEY_SET_VALUE", "REG_SZ", "OpenKey",
                                     "QueryValueEx", "SetValueEx", "DeleteValue")}))
    tray.set_starts_with_windows(False)
    assert reg.values == {"Other": ("x", 1)}


def test_obs_settings_that_cant_be_read_are_neither_written_over_nor_taken_as_done(tmp_path, monkeypatch):
    ini = tmp_path / "basic.ini"
    obs_setup._ini(ini, {"AdvOut": {"FFURL": "C:/Shotcast/x.m3u8"}, "Video": {"FPSCommon": "60"}})
    real = open

    def locked(path, *a, **k):
        if Path(path) == ini and k.get("mode", a[0] if a else "r") == "r":
            raise PermissionError("locked")
        return real(path, *a, **k)
    monkeypatch.setattr("builtins.open", locked)
    with pytest.raises(PermissionError):
        obs_setup._ini(ini, {"AdvOut": {"FFURL": "C:/RoundLocker/x.m3u8"}})
    monkeypatch.setattr("builtins.open", real)
    assert _ini(ini)["Video"]["FPSCommon"] == "60"


def test_a_scene_collection_that_cant_be_read_waits_for_the_next_start(tmp_path, monkeypatch):
    _old_obs(tmp_path, tmp_path / "live" / "x.m3u8")
    scenes = obs_setup.obs_folder(tmp_path) / "config" / "obs-studio" / "basic" / "scenes"
    read = Path.read_text

    def locked(self, *a, **k):
        if self.name == "Shotcast.json":
            raise PermissionError("locked")
        return read(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", locked)
    obs_setup.rename(tmp_path)
    assert (scenes / "Shotcast.json").exists() and not (scenes / "RoundLocker.json").exists()
    monkeypatch.setattr(Path, "read_text", read)
    obs_setup.rename(tmp_path)
    assert json.loads((scenes / "RoundLocker.json").read_text(encoding="utf-8-sig"))["name"] == "RoundLocker"


def test_obs_scenes_files_in_the_moved_folder_follow_it_and_a_profile_that_wont_parse_is_left(tmp_path):
    old, new = tmp_path / "Shotcast", tmp_path / "RoundLocker"
    cfg = _old_obs(tmp_path, old / "live" / "stream.m3u8")
    logo = {"name": "Logo", "settings": {"file": (old / "logo.png").as_posix()}}
    (cfg / "basic" / "scenes" / "Mine.json").write_text(json.dumps({"name": "Mine", "sources": [logo]}))
    (cfg / "basic" / "profiles" / "Broken").mkdir()
    (cfg / "basic" / "profiles" / "Broken" / "basic.ini").write_text("no section here\n")
    assert obs_setup.repoint(tmp_path, old, new)
    scene = json.loads((cfg / "basic" / "scenes" / "Mine.json").read_text())
    assert scene["sources"][0]["settings"]["file"] == (new / "logo.png").as_posix()
    assert _ini(cfg / "basic" / "profiles" / "Shotcast" / "basic.ini")["AdvOut"]["FFURL"] == str(new / "live" / "stream.m3u8")
    assert (cfg / "basic" / "profiles" / "Broken" / "basic.ini").read_text() == "no section here\n"
    assert not obs_setup.repoint(tmp_path, old, new)


def test_obs_recording_folders_in_the_moved_folder_follow_it(tmp_path):
    old, new = tmp_path / "Shotcast", tmp_path / "RoundLocker"
    cfg = _old_obs(tmp_path, tmp_path / "elsewhere.m3u8")
    ini = cfg / "basic" / "profiles" / "Shotcast" / "basic.ini"
    obs_setup._ini(ini, {"AdvOut": {"RecFilePath": str(old / "recordings")},
                         "SimpleOutput": {"FilePath": str(old / "recordings")}})
    assert obs_setup.repoint(tmp_path, old, new)
    profile = _ini(ini)
    assert profile["AdvOut"]["RecFilePath"] == profile["SimpleOutput"]["FilePath"] == str(new / "recordings")
    assert profile["AdvOut"]["FFURL"] == str(tmp_path / "elsewhere.m3u8") and profile["AdvOut"]["FFVBitrate"] == "4000"


def test_obs_profile_rename_is_put_back_when_its_name_cant_be_written(tmp_path, monkeypatch):
    cfg = _old_obs(tmp_path, tmp_path / "x.m3u8")
    real = obs_setup._ini

    def fails(path, values):
        if path.name == "basic.ini":
            raise PermissionError("read-only")
        real(path, values)
    monkeypatch.setattr(obs_setup, "_ini", fails)
    with pytest.raises(PermissionError):
        obs_setup.rename(tmp_path)
    assert (cfg / "basic" / "profiles" / "Shotcast").is_dir() and not (cfg / "basic" / "profiles" / "RoundLocker").exists()


def test_a_season_in_the_old_folder_wins_over_settings_alone_in_the_new(tmp_path):
    (tmp_path / "Shotcast" / "logs").mkdir(parents=True)
    (tmp_path / "Shotcast" / "logs" / "season.db").write_text("rounds")
    (tmp_path / "Shotcast" / "config.yaml").write_text("x: 1\n")
    (tmp_path / "RoundLocker").mkdir()
    (tmp_path / "RoundLocker" / "config.yaml").write_text("x: 2\n")
    assert appdir.migrate(tmp_path) is None and appdir.folder(tmp_path) == tmp_path / "Shotcast"


def test_a_path_with_a_yaml_doubled_apostrophe_is_repointed():
    old = PureWindowsPath(r"C:\Users\O'Brien\AppData\Local\Shotcast")
    new = PureWindowsPath(r"C:\Users\O'Brien\AppData\Local\RoundLocker")
    text = "db_path: 'C:\\Users\\O''Brien\\AppData\\Local\\Shotcast\\logs\\season.db'\nlog: \"C:\\\\Users\\\\O'Brien\\\\AppData\\\\Local\\\\Shotcast\"\n"
    assert appdir.repoint(text, old, new) == (
        "db_path: 'C:\\Users\\O''Brien\\AppData\\Local\\RoundLocker\\logs\\season.db'\n"
        "log: \"C:\\\\Users\\\\O'Brien\\\\AppData\\\\Local\\\\RoundLocker\"\n")
