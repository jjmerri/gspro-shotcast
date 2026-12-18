"""RoundLocker Cloud from the sim PC: pair it as a bay of a tenant (a home league or a venue).

Hidden for now (there's no sign-up yet): nothing changes until this PC is paired, which is only done
from the command line, and a pairing (or unpairing) takes effect when RoundLocker next starts:

    python -m commentator.cloud pair --api https://app.roundlocker.com [--name "Sim PC"]
    python -m commentator.cloud status
    python -m commentator.cloud upload      send settled rounds now
    python -m commentator.cloud sync        bring the leagues kept here up to date now
    python -m commentator.cloud unpair [--force]

Paired, the PC is a capture device (roundlocker-cloud's docs/dev/thin-pc.md): it records rounds and sends
them up (cloud_rounds), with no league file of its own: the tenant's leagues' setups and packs are
kept in the profile (cloud_leagues, deleted when the PC is unpaired), each round picks its league
from them (cloud_league, engine/leagues.py) and goes up with that pick as a hint; the cloud decides.
As players set up, the booth asks the cloud for their histories (cloud_history), kept in a
file of their own beside the season file and read with it (deleted, with the leagues, when the PC
is unpaired; an unpair without --force also deletes each earlier pairing's profile whose every round
is on RoundLocker Cloud: `_forget_earlier`). It runs as a separate RoundLocker, a cloud
profile: the pairing marker (`marker`, with the tokens) is the machine's, at a fixed place that no
config points to (`root`), and pairing makes the profile's own RoundLocker home beside it (`home_for`):
its config.yaml, .env, season file and logs.
Everything (the booth, the tray, the command line) looks for the marker first, as it starts
(`locate`): with none, it's the self-hosted RoundLocker, exactly as before; with one, it runs from the
profile's home and never opens the self-hosted config.yaml or .env, nor uses the service keys it was
started with (`clean_env`). A marker that's there but can't be trusted (unreadable, edited, made on
another PC, its profile or season file missing or another pairing's, its config.yaml invalid) is
damage (`Damaged`): nothing starts, and it never falls back to the self-hosted RoundLocker; only `cloud
status` and `cloud unpair --force` run, to repair it. A pairing the API no longer accepts (a refused
refresh) still captures in its profile, sending nothing, and the tray says so. While RoundLocker runs
paired it holds its profile's lifecycle lock (`running`), so it isn't unpaired from under it. The
profile's config.yaml was seeded at pair time from the self-hosted one's allow-list (`CARRIED`, less
private bits) and is read through `booth_config`, which applies the allow-list again and forces the
self-hosted booth's outbound jobs off, so a feature added later is off when paired unless it's added
to the list on purpose.

The PC never holds AWS credentials. It has a device refresh token (stored with Windows DPAPI, so only
this Windows user can read it, protected together with the API address, tenant and device it was
issued for, and the machine it was paired on) that it trades for 10-minute access tokens, rotating it each time under a lock shared by
every process (the booth's, the tray's, the command line's).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from threading import Lock
from typing import Any, Callable
from urllib.parse import urlsplit

from . import appdir

log = logging.getLogger(__name__)

TEST_ROOT: Path | None = None        # (tests only: tests/cloud_isolation.py) where the marker and profiles are
INSTALL_ID = "install-id"            # in root(): this install's own id, for a machine with none (machine_id)
FINGERPRINT_SALT = "fingerprint-salt" # in root(): this install's own salt for the fingerprint it pairs with
EXPECT_ENV = "ROUNDLOCKER_CLOUD_EXPECT"   # set by the tray for the booth it starts: the pairing the tray started in
MARKER = "device.json"               # in root(): this PC's pairing, with its tokens
FOLDER_FILE = "pairing.json"         # in a profile's home: the folder_key it was made for
DEVICE_HEADER = "X-RoundLocker-Device"
MIN_VERSION_HEADER = "X-RoundLocker-Min-Version"
OLD_HEADER_PREFIX = "X-Shotcast-"    # the headers' names before the rename, sent too while the API moves over
BODY_HASH = "x-amz-content-sha256"   # CloudFront's signed hop to the API needs every POST/PUT body's hash
REFRESH_EARLY_S = 60                 # refresh an access token this long before it runs out
REFRESH_WINDOW_S = 40                # how long one refresh keeps retrying before its caller is told to wait
UPLOAD_LOOK_S = 5.0                  # `cloud upload`: how often it looks again while rounds are settling
COLLECT_S = 600                      # how long after approving a pairing the API still hands out its first pass
REFRESH_TIMEOUT_S = 10.0
STORE_VERSION = 3                    # 3: the API, tenant, device and machine are protected with the tokens
_ENTROPY = b"roundlocker-cloud-device"
_OLD_ENTROPY = b"shotcast-cloud-device"   # a pass protected before the rename: read, then protected anew

# What a paired booth's config keeps from config.yaml (booth_config, and the profile's seed): capture
# (the GSPro connection and the screen read), commentary and voice (the personas, their asides'
# inbound feeds), the AI and voice services, the on-screen overlay and the booth's own health checks,
# and the PC's resource limits. Cross-checked with settings_owner's map, which doesn't fit as is: it
# says who edits a setting, not whether it's the self-hosted booth's (minimap and llm are "service",
# squabbit and live are "pc").
CARRIED = ("personas", "llm", "tts", "source", "screen", "commentary", "news", "weather", "scores", "trivia",
           "putt_read", "minimap", "overlay", "health", "process_priority", "max_cpu_cores", "perf_log")
# Legacy provider keys to strip from environments handed to child processes. Never loaded or seeded.
ENV_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_TTS_API_KEY", "AZURE_SPEECH_KEY", "OPENROUTER_API_KEY")
# Also read from a profile's .env (never seeded into it, nor offered in the paired tray's settings): the
# PC's own OBS's WebSocket password, for the live stream to RoundLocker Cloud (cloud_stream), set there by hand.
LOCAL_ENV_KEYS = ("OBS_WEBSOCKET_PASSWORD",)
FIX = ("To repair it: `python -m commentator.cloud unpair --force`, then pair this PC again "
       "(`python -m commentator.cloud pair --api https://...`).")
REPAIR = ("RoundLocker Cloud no longer accepts this PC: remove it from the sims on the site, then "
          "`python -m commentator.cloud unpair --force` and pair it again")
# The API's error codes that end a pairing (its devices.py): the pass is spent or the PC was removed.
REPAIR_CODES = frozenset({"refresh_token_invalid", "device_not_paired", "device_signed_out"})
SIGNED_OUT = "device_signed_out"     # this PC's own unpair went through (its answer was lost)
NAME_MAX = 64                        # a PC's name on the API (its devices.NAME_MAX)
BACKUP_DAYS = 7                      # paired: the local backups kept (the newest of each of the last 7 days with one)
LIFECYCLE = ("run", "tray")          # <home>/<who>.lock: held by a paired booth (`run`) and tray (`running`)
# Inherited from the environment RoundLocker was started in, and removed from it when paired (clean_env),
# so a paired booth only uses its profile's .env: the AI and voice services' keys and endpoint
# overrides, and the self-hosted booth's services' (AWS, ntfy, Squabbit, SuperSaaS, OBS, TypeSafe).
SCRUBBED = ("OPENAI_", "OPENROUTER_", "ANTHROPIC_", "CLAUDE_", "GOOGLE_", "GEMINI_", "GCLOUD_", "AZURE_", "SPEECH_",
            "ELEVENLABS_", "AWS_", "BOTO_", "NTFY_", "SQUABBIT_", "SUPERSAAS_", "OBS_", "TYPESAFE_")
# The switch for everything RoundLocker Cloud in this app. RoundLocker Cloud isn't open yet, so it's off:
# nothing here runs, a pairing file (a developer's) is ignored, and RoundLocker is the self-hosted one,
# exactly as before. PREVIEW_ENV=1 turns it on for one process and what it starts (development,
# against a test API); a PC paired that way is paired only while it's set.
ENABLED = False
PREVIEW_ENV = "ROUNDLOCKER_CLOUD_PREVIEW"   # (or the old SHOTCAST_CLOUD_PREVIEW: appdir.env)
startup: Profile | None = None       # the pairing RoundLocker started in (set once by __main__): None, self-hosted


class CloudError(Exception):
    """Something to tell the user; the message says what happened."""


class NotPaired(CloudError):
    pass


class Refused(NotPaired):
    """The API turned this PC's pass down (401 on a refresh, with one of REPAIR_CODES: `code`): the
    pairing is kept, marked, till it's paired again."""

    code: str | None = None


class Damaged(CloudError):
    """This PC's pairing or its profile can't be trusted: nothing starts (`locate`)."""

    def __init__(self, problem: str) -> None:
        self.problem = problem
        super().__init__(f"This PC's RoundLocker Cloud pairing can't be used: {problem}. {FIX}")


class Unreachable(CloudError):
    """RoundLocker Cloud couldn't be reached (the network), or stayed busy: tried again later."""


class PairingChanged(CloudError):
    """The PC was unpaired or paired elsewhere while an operation was under way: it stops, so no
    request mixes one pairing's work with another's token or address."""


class TooOld(CloudError):
    """The API needs a newer RoundLocker (426)."""

    def __init__(self, minimum: str | None) -> None:
        self.minimum = minimum or "a newer version"
        super().__init__(f"RoundLocker Cloud needs RoundLocker {self.minimum} or later: update RoundLocker")


def enabled() -> bool:
    """Whether RoundLocker Cloud is switched on in this app (ENABLED, or PREVIEW_ENV=1)."""
    return ENABLED or appdir.env("CLOUD_PREVIEW") == "1"


# ---- where things are -----------------------------------------------------------------------

def root_base() -> Path:
    """Where the app's own folder is on this machine (root's parent's parent)."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def root() -> Path:
    """The machine's RoundLocker Cloud folder, which no config or command line moves, on this machine's
    own disk (never a roaming profile's): %LOCALAPPDATA%\\RoundLocker\\cloud on Windows, ~/Library/
    Application Support/RoundLocker/cloud on a Mac, else ~/.config/RoundLocker/cloud (each in the old
    Shotcast folder until the tray's moved it: appdir). Nothing in the environment moves it either
    (only the tests do, with TEST_ROOT)."""
    if TEST_ROOT is not None:
        return Path(TEST_ROOT)
    return appdir.folder(root_base()) / "cloud"


def marker() -> Path:
    """This PC's pairing: its being there is what makes the PC paired."""
    return root() / MARKER


def store() -> TokenStore:
    return TokenStore(marker())


def _machine_guid() -> str:
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
        return str(winreg.QueryValueEx(k, "MachineGuid")[0])


@cache
def _platform_id() -> str:
    """The operating system's own id for this machine: Windows' MachineGuid, a Mac's hardware UUID,
    else /etc/machine-id; '' when there's none to read."""
    got = ""
    try:
        if sys.platform == "win32":
            got = _machine_guid()
        elif sys.platform == "darwin":
            import subprocess

            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True,
                                 text=True, timeout=10).stdout
            found = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
            got = found[1] if found else ""
        else:
            for p in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
                if p.is_file() and (got := p.read_text(encoding="utf-8").strip()):
                    break
    except Exception:   # noqa: BLE001 - none to read: the install's own id stands in
        got = ""
    return got.strip()


def _install_id() -> str:
    """This install's own id, for a machine whose operating system gives none: made once, at random,
    and kept in root() (this machine's own disk), one process at a time. Never a value that could
    differ from one start to the next (a network card's address, say): that strands a sound pairing."""
    return _kept_hex(INSTALL_ID, 16)


def _read_kept(path: Path) -> str | None:
    """A kept hex file's text, stripped; None when there's no file. Read as bytes, so a damaged one
    (any bytes at all) is text that fails the hex check, never an error here."""
    try:
        return path.read_bytes().decode("ascii", "replace").strip()
    except FileNotFoundError:
        return None


def _kept_hex(name: str, size: int, *, renew_bad: bool = False) -> str:
    """root()/name: `size` random bytes as hex, made once (when there's no file) and kept, one process
    at a time. One that's there but isn't valid (empty, too, or not text) is refused, or made again
    with `renew_bad`."""
    from .locks import file_lock

    path = root() / name
    try:
        with file_lock(path.with_name(path.name + ".lock"), 30.0, "another process has held"):
            got = _read_kept(path)
            if got is None or (renew_bad and not re.fullmatch(rf"[0-9a-f]{{{2 * size}}}", got)):
                got = secrets.token_hex(size)
                _write_new(path, got, 0o600)
    except (OSError, TimeoutError) as e:
        raise CloudError(f"this computer can't be told from another ({path}: {e})") from None
    if not re.fullmatch(rf"[0-9a-f]{{{2 * size}}}", got):
        raise CloudError(f"this computer can't be told from another ({path} isn't valid)")
    return got


_ON_WINDOWS = sys.platform == "win32"


def smbios_uuid(raw: bytes) -> str:
    """The system UUID (SMBIOS type 1, 16 bytes at offset 8, as hex) in a raw SMBIOS table as Windows'
    GetSystemFirmwareTable('RSMB') gives it (an 8-byte header with the table's length, then the
    structures); '' when there's none, it's all 0x00 or all 0xFF (the "not set" values), or the table
    is cut short (shorter than its header says, or a structure not ended inside it). Each structure is
    a formatted area (its type, its length, ...) then its strings, ended by two NULs."""
    if len(raw) < 8:
        return ""
    size = int.from_bytes(raw[4:8], "little")
    table = raw[8:8 + size]
    if len(table) < size:
        return ""
    i = 0
    while i + 4 <= len(table):
        kind, length = table[i], table[i + 1]
        if length < 4 or i + length > len(table) or kind == 127:   # (127: the end of the table)
            return ""
        end = table.find(b"\0\0", i + length)
        if end < 0:
            return ""
        if kind == 1:
            if length < 0x19:
                return ""
            got = table[i + 8:i + 24]
            return "" if got in (bytes(16), b"\xff" * 16) else got.hex()
        i = end + 2
    return ""


def _smbios_uuid() -> str:
    """This board's own system UUID, from the firmware's SMBIOS table (GetSystemFirmwareTable, no
    process started); '' if there's none."""
    import ctypes

    rsmb = int.from_bytes(b"RSMB", "big")
    get = ctypes.windll.kernel32.GetSystemFirmwareTable  # type: ignore[attr-defined]
    get.restype = ctypes.c_uint
    get.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    size = get(rsmb, 0, None, 0)
    if not size or size > 1 << 20:
        return ""
    buf = ctypes.create_string_buffer(size)
    got = get(rsmb, 0, buf, size)
    return smbios_uuid(buf.raw[:got]) if 0 < got <= size else ""


def _system_disk_serial() -> str:
    """The serial number of the volume Windows is on (set when it's formatted); '' if none."""
    import ctypes

    drive = (os.environ.get("SystemDrive") or "C:") + "\\"
    serial = ctypes.c_uint32(0)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
        ctypes.c_wchar_p(drive), None, 0, ctypes.byref(serial), None, None, None, 0)
    return f"{serial.value:08x}" if ok else ""


def volume_disk_number(raw: bytes) -> int | None:
    """The first disk a volume is on, from IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS' VOLUME_DISK_EXTENTS (a
    DWORD count, padded to 8, then 24-byte DISK_EXTENTs, each starting with its DWORD disk number);
    None when there's none or it's cut short."""
    if len(raw) < 32 or int.from_bytes(raw[0:4], "little") < 1:   # (a whole first DISK_EXTENT)
        return None
    return int.from_bytes(raw[8:12], "little")


def storage_serial(raw: bytes) -> str:
    """A disk's own serial number from IOCTL_STORAGE_QUERY_PROPERTY's STORAGE_DEVICE_DESCRIPTOR (its
    SerialNumberOffset, a DWORD at 24, points at a NUL-ended string in the descriptor); '' when there's
    none (offset 0), it's outside the descriptor, not ended inside it, or only blanks."""
    if len(raw) < 28:
        return ""
    size = int.from_bytes(raw[4:8], "little")
    if size < 36:   # (a descriptor says it holds at least its fixed fields)
        return ""
    data = raw[:size]   # (or what came back, if that's less)
    at = int.from_bytes(raw[24:28], "little")
    if at < 36 or at >= len(data):   # (past the fixed fields, BusType and RawPropertiesLength)
        return ""
    end = data.find(b"\0", at)
    if end < 0:
        return ""
    return data[at:end].decode("ascii", "replace").strip()


def _system_disk_hardware_serial() -> str:
    """The serial number the disk Windows is on reports itself (its maker's, the same whatever is
    written on it, so a disk image copied onto another disk doesn't carry it); '' if none. Opened with
    no access rights (enough to ask, no administrator needed), and no process started."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    create = k32.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                       wintypes.DWORD, wintypes.HANDLE]
    ioctl = k32.DeviceIoControl
    ioctl.restype = wintypes.BOOL
    ioctl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
                      wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    close = k32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    invalid = ctypes.c_void_p(-1).value
    share, open_existing = 0x1 | 0x2, 3   # (FILE_SHARE_READ | FILE_SHARE_WRITE, OPEN_EXISTING)

    def ask(path: str, code: int, query: bytes | None, room: int) -> bytes | None:
        handle = create(path, 0, share, None, open_existing, 0, None)
        if not handle or handle == invalid:
            return None
        try:
            out = ctypes.create_string_buffer(room)
            got = wintypes.DWORD(0)
            inp = ctypes.create_string_buffer(query, len(query)) if query else None
            ok = ioctl(handle, code, inp, len(query) if query else 0, out, room, ctypes.byref(got), None)
            return out.raw[:got.value] if ok and 0 < got.value <= room else None
        finally:
            close(handle)

    drive = (os.environ.get("SystemDrive") or "C:").rstrip("\\")
    extents = ask(f"\\\\.\\{drive}", 0x00560000, None, 1024)   # (IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS)
    disk = volume_disk_number(extents) if extents else None
    if disk is None:   # (no guess: disk 0 may not be the one Windows is on)
        return ""
    # (StorageDeviceProperty, PropertyStandardQuery: a STORAGE_PROPERTY_QUERY of 12 bytes, all 0)
    got = ask(f"\\\\.\\PhysicalDrive{disk}", 0x002D1400, bytes(12), 4096)
    return storage_serial(got) if got else ""


# What a Windows PC's fingerprint is made from, besides the install's salt: its MachineGuid, its board's
# SMBIOS system UUID, its system volume's serial and its system disk's own serial number. None starts a
# process (no window can flash up on the sim's screen), and none is ever logged or sent as it is.
_WINDOWS_READERS: tuple[Callable[[], str], ...] = (_platform_id, _smbios_uuid, _system_disk_serial,
                                                    _system_disk_hardware_serial)


def fingerprint() -> str:
    """The fingerprint this PC pairs with (shown to the owner, who checks it against the site's): the
    same every time this install pairs, so the site knows it's the same PC when it's paired to another
    bay (it then leaves the one it was on). SHA-256 of this install's salt (made once in root(), kept
    across unpairing and pairing again; a damaged one is made again, so the site just sees a PC it
    hasn't seen) and, on Windows, its MachineGuid, its board's SMBIOS system UUID, its system volume's
    serial and its system disk's own serial number, each read as far as it can be; elsewhere
    (development) the salt alone. The ids themselves never leave the PC.

    What can still match: copies of one disk image, made after a pairing attempt (so they carry its
    salt), on machines where every one of those reads the same: cloned virtual machines whose virtual
    disks report the same serial, or PCs where none of the hardware ids can be read. Some boards give
    every unit the same placeholder UUID; the disk's own serial still tells those apart. A reader that
    fails now and then gives another fingerprint for that pairing, which only means the site doesn't
    see it's the PC that was on another bay (a read failing alone doesn't sign another PC out; clones
    whose reads all fail, or all read the same, still can, as above). The pairing page shows the
    fingerprint (its first 8 hex digits) for the owner to compare with the PC's, and the site should say
    which PC an approval replaces."""
    parts: list[str] = []
    if _ON_WINDOWS:
        for read in _WINDOWS_READERS:
            try:
                parts.append(str(read() or "").strip())
            except Exception:   # noqa: BLE001 - one that can't be read: the others (and the salt) still tell
                parts.append("")
    salt = _kept_hex(FINGERPRINT_SALT, 32, renew_bad=True)
    # (Its label was "shotcast-fingerprint" before the rename: a PC paired then gives another fingerprint
    # as it's next paired, so the site takes it for a new PC rather than the one it was. Accepted: it's
    # sent only as a PC pairs. machine_id and hardware_ids keep their old labels: a stored pairing is
    # bound to the one, and the cloud's records of a PC to the other.)
    return hashlib.sha256("\0".join(["roundlocker-fingerprint", salt, *parts]).encode()).hexdigest()


_hardware_digests: dict[str, str] = {}
_hardware_lock = Lock()
_HARDWARE_PLACEHOLDERS = {
    # The same placeholder UUID in display and SMBIOS byte order.
    "03000200040005000006000700080009", "00020003000400050006000700080009",
    "to be filled by o.e.m.", "default string", "system serial number", "unknown", "none", "n/a",
}


def hardware_ids() -> list[str]:
    """Reinstall-stable digests for a paired Windows booth. Retry missing pieces; retain only hashes."""
    if not _ON_WINDOWS:
        return []
    readers = (("board", _smbios_uuid), ("disk", _system_disk_hardware_serial), ("machine", _machine_guid))
    with _hardware_lock:
        for kind, read in readers:
            if kind in _hardware_digests:
                continue
            try:
                value = read().strip()
                key = value.lower().strip("{}").replace("-", "")
                if not key or key in _HARDWARE_PLACEHOLDERS or re.fullmatch(r"0+|f+", key):
                    continue
                _hardware_digests[kind] = hashlib.sha256(f"shotcast-hw\0{kind}\0{value}".encode()).hexdigest()
            except Exception:   # noqa: BLE001 - a failed read must not break a pass or hole admission
                continue
        return [_hardware_digests[kind] for kind, _ in readers if kind in _hardware_digests]


def machine_id() -> str:
    """This machine, as a pairing is bound to it: the operating system's id for it (_platform_id), else
    this install's own stored one (_install_id), hashed."""
    got = _platform_id() or f"install:{_install_id()}"
    return hashlib.sha256(f"shotcast-machine:{got}".encode()).hexdigest()[:32]


def clean_env() -> list[str]:
    """Paired, as RoundLocker starts: drop the service keys and endpoint overrides it inherited (SCRUBBED),
    so only the profile's .env sets them. Returns the names dropped."""
    gone = [k for k in os.environ if k.upper().startswith(SCRUBBED)]
    for k in gone:
        os.environ.pop(k, None)
    return gone


def both(name: str, value: str) -> dict[str, str]:
    """A RoundLocker header, and its old name (X-Shotcast-...) too while the API takes either."""
    return {name: value, OLD_HEADER_PREFIX + name.removeprefix("X-RoundLocker-"): value}


def answered(r: Any, name: str) -> str | None:
    """An API answer's RoundLocker header, else its old name's."""
    got = r.headers.get(name)
    return got if got is not None else r.headers.get(OLD_HEADER_PREFIX + name.removeprefix("X-RoundLocker-"))


# The site's addresses before it moved to roundlocker.com, and where each is now: a pairing made with
# one is kept as it was made (its address is part of what its pass is bound to), and reaches the
# site at its new address (`moved`), since requests here don't follow redirects.
MOVED = {f"https://{host}.shotcastgolf.com": f"https://{host}.roundlocker.com"
         for host in ("app", "staging", "demo", "demo-staging", "self-hosted-demo")}


def moved(api: str) -> str:
    """Where an API origin is now: its roundlocker.com twin for one of the old shotcastgolf.com
    addresses (exactly those), else itself."""
    return MOVED.get(canon(api), api)


def canon(api: str) -> str:
    """An API origin as it's kept and compared: lower-case scheme and host, no default port, no
    trailing slash."""
    u = urlsplit(str(api).strip())
    scheme, host = (u.scheme or "").lower(), (u.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    try:
        port = u.port
    except ValueError:
        port = None
    keep = port is not None and port != {"https": 443, "http": 80}.get(scheme)
    path = u.path.rstrip("/")
    return f"{scheme}://{host}{f':{port}' if keep else ''}{path}"


def pairing() -> dict[str, Any]:
    """The marker's clear part (no tokens); empty unpaired or unreadable."""
    try:
        rec = json.loads(marker().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(rec, dict):
        return {}
    rec.pop("secret", None)
    return rec


def identity(rec: dict[str, Any]) -> tuple:
    """Which pairing a record is: its API, tenant, device and bay. Work started under one is never
    finished under another."""
    return (canon(rec.get("api") or ""), rec.get("tenant_id"), rec.get("device_id"), bay_of(rec))


def bay_of(rec: dict[str, Any]) -> str | None:
    """The pairing's bay: its server id when the API gives one, else its exact name on the tenant as
    the API returned it (the API keeps bay names unique per tenant, ignoring case; the name is used
    as returned, never folded)."""
    if rec.get("bay_id"):
        return f"id:{rec['bay_id']}"
    return f"name:{rec['sim_name']}" if rec.get("sim_name") is not None else None


def _safe(text: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text))[:40] or "_"


def folder_key(rec: dict[str, Any]) -> tuple:
    """What a profile is for: the pairing's API, tenant and device. (RoundLocker Cloud binds a device to
    one bay for good, so the device is the bay; a bay renamed on the site is the same profile.)"""
    return identity(rec)[:3]


def home_for(key: tuple | list) -> Path:
    """A pairing's profile home: root()/<tenant>-<device>-<hash of folder_key>. Pairing again (another
    device), or to another API or tenant, is another profile."""
    key = list(key)
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:10]
    return root() / f"{_safe(key[1])}-{_safe(key[2])}-{digest}"


def folder_identity(home: str | Path) -> tuple | None:
    """The folder_key a profile home was made for, or None if it isn't one."""
    try:
        got = json.loads((Path(home) / FOLDER_FILE).read_text(encoding="utf-8"))["key"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return tuple(got) if isinstance(got, list) else None


@dataclass
class Profile:
    """This PC's pairing and its cloud profile, as checked (`inspect`): its home, the marker's clear
    part and the verified, protected binding (`bound`: the API origin, tenant and device its tokens
    were issued for). `damage`: why it can't be used (nothing starts; `home` may be None). `problem`:
    it's sound but the API no longer accepts it (a refused refresh): the booth captures in it and
    sends nothing."""
    home: Path | None
    rec: dict[str, Any] = field(default_factory=dict)
    bound: tuple | None = None
    problem: str | None = None
    damage: str | None = None
    seen: str | None = None   # a hash of the marker file as it was inspected (forget: a damaged one's)

    @property
    def connected(self) -> bool:
        return self.problem is None and self.damage is None

    @property
    def origin(self) -> str | None:
        """The verified API origin (the protected binding's, never the marker's clear part)."""
        return moved(self.bound[0]) if self.bound and not self.damage else None

    @property
    def config(self) -> Path:
        return self.home / "config.yaml"

    @property
    def env(self) -> Path:
        return self.home / ".env"

    @property
    def logs(self) -> Path:
        return self.home / "logs"

    @property
    def db(self) -> Path:
        return self.logs / "season.db"

    @property
    def paired_at(self) -> float | None:
        got = self.rec.get("paired_at")
        return float(got) if isinstance(got, (int, float)) and not isinstance(got, bool) else None


# The tables a season file has for a paired booth to capture into and upload from (cloud_rounds.body).
SEASON_TABLES = ("meta", "sessions", "shots", "shot_tracks", "lines", "rounds", "player_rounds", "week_results",
                 "round_records", "round_slots", "cloud_pairing")


def _db_binding(db: Path) -> tuple | None:
    """The pairing a profile's season file is bound to (cloud_rounds.bind), once the whole file has
    been checked, read only: SQLite's own check of every table and index, and the tables a booth
    needs. Raises sqlite3.Error for a file that isn't a season file, or is damaged anywhere."""
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        found = [str(r[0]) for r in con.execute("PRAGMA quick_check(5)")]
        if found != ["ok"]:
            raise sqlite3.DatabaseError("it's damaged: " + "; ".join(found))
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if missing := [t for t in SEASON_TABLES if t not in have]:
            raise sqlite3.DatabaseError(f"it has no {', '.join(missing)} table")
        row = con.execute("SELECT api, tenant_id, device_id FROM cloud_pairing WHERE one = 1").fetchone()
    finally:
        con.close()
    return tuple(row) if row else None


class _Bad(Exception):
    """Why a marker or profile can't be trusted. `changed`: it reads, but isn't the pairing its pass
    was issued for, on this computer."""

    def __init__(self, why: str, changed: bool = False) -> None:
        self.changed = changed
        super().__init__(why)


def _text(rec: dict[str, Any], name: str, optional: bool = False) -> None:
    v = rec.get(name)
    if not (isinstance(v, str) and v) and not (optional and v is None):
        raise _Bad(f"its {name} isn't valid")


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _open_marker(raw: Any, path: Path) -> tuple[dict[str, Any], dict[str, Any], tuple, bool]:
    """(clear part, tokens, protected binding, whether it was protected with the entropy from before
    the rename) of a marker's parsed JSON, the one check of every field for whoever reads it (inspect,
    TokenStore.read): what comes back needs no checking further on. Else _Bad (why)."""
    if not isinstance(raw, dict):
        raise _Bad(f"{path} isn't a pairing")
    if raw.get("v") != STORE_VERSION:
        raise _Bad(f"{path} is from another version of RoundLocker")
    clear = {k: v for k, v in raw.items() if k != "secret"}
    for name in ("api", "tenant_id", "device_id", "sim_name"):
        _text(clear, name)
    for name in ("league_id", "bay_id"):
        _text(clear, name, optional=True)
    try:
        opened, old = _unprotect(raw["secret"])
        secret = json.loads(opened)
        tokens, bound, machine = secret["tokens"], secret["bind"], secret["machine"]
        if not (isinstance(bound, list) and len(bound) == 3 and all(isinstance(x, str) and x for x in bound)):
            raise ValueError("no binding")
        if not (isinstance(tokens, dict) and _number(tokens.get("access_exp"))
                and all(isinstance(tokens.get(k), str) and tokens[k] for k in ("refresh_token", "access_token"))):
            raise ValueError("its tokens aren't whole")
        if not (isinstance(machine, str) and machine):
            raise ValueError("no computer")
    except Exception as e:   # noqa: BLE001 - a damaged file, or another Windows user's
        raise _Bad(f"this PC's RoundLocker Cloud pass can't be read ({e})") from None
    try:   # (each address checked as one before it's put in its compared form)
        same = check_api(bound[0]) == bound[0] and [check_api(clear["api"]), clear["tenant_id"],
                                                    clear["device_id"]] == bound
    except CloudError:
        same = False
    if not same:
        raise _Bad(f"{path} was changed outside RoundLocker (its address, tenant or device isn't the one its "
                   "pass was issued for)", changed=True)
    if machine != machine_id():
        raise _Bad(f"{path} was paired on another computer", changed=True)
    return clear, tokens, tuple(bound), old


def _verify_profile(home: Path, bound: tuple) -> None:
    """That the pairing's profile is there, its own, with its season file bound to it and a config.yaml
    that loads; else _Bad (why). Nothing is made or changed here: that's pairing's (make_profile)."""
    from .config import load_config

    if not home.is_dir():
        raise _Bad(f"its RoundLocker profile ({home}) is missing")
    if folder_identity(home) != bound:
        raise _Bad(f"{home} was made for another RoundLocker Cloud pairing")
    db = home / "logs" / "season.db"
    if not db.is_file():
        raise _Bad(f"its season file ({db}) is missing")
    try:
        got = _db_binding(db)
    except sqlite3.Error as e:
        raise _Bad(f"its season file ({db}) can't be read ({e})") from None
    if got != bound:
        raise _Bad(f"{db} isn't this RoundLocker Cloud pairing's")
    if not (home / "config.yaml").is_file():
        raise _Bad(f"its config.yaml ({home / 'config.yaml'}) is missing")
    try:
        load_config(home / "config.yaml")
    except Exception as e:   # noqa: BLE001 - not YAML, or a setting that isn't valid
        raise _Bad(f"its config.yaml ({home / 'config.yaml'}) isn't valid ({e})") from None


def _seen(path: Path) -> str | None:
    """A hash of the marker file as it is (None: it can't be read)."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def inspect() -> Profile | None:
    """This PC's pairing as it stands: None with no marker (the self-hosted RoundLocker), else its Profile,
    with `damage` set when it can't be trusted. Every field is checked here, so a damaged marker is
    damage, never an error further on. Reads only: nothing is made. With RoundLocker Cloud switched
    off (`enabled`), None whatever is there."""
    if not enabled():
        return None
    path = marker()
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        return Profile(None, damage=f"{path} can't be read ({e})")
    seen = hashlib.sha256(data).hexdigest()
    clear: dict[str, Any] = {}
    home = None
    try:
        try:
            raw = json.loads(data.decode("utf-8"))
        except ValueError as e:
            raise _Bad(f"{path} can't be read ({e})") from None
        if isinstance(raw, dict):
            clear = {k: v for k, v in raw.items() if k != "secret"}
        clear, _tokens, bound, _old = _open_marker(raw, path)
        home = home_for(bound)
        _verify_profile(home, bound)
    except _Bad as e:
        return Profile(home, clear, damage=str(e), seen=seen)
    except Exception as e:   # noqa: BLE001 - anything else about it is damage too
        return Profile(home, clear, damage=f"{path} can't be used ({e})", seen=seen)
    return Profile(home, clear, bound, problem=REPAIR if clear.get("refused") else None, seen=seen)


def locate() -> Profile | None:
    """The cloud profile to run in, or None: no marker, so this is the self-hosted RoundLocker. Checked
    before anything is logged or captured. Raises Damaged for a pairing that can't be trusted: nothing
    starts then, and nothing falls back to the self-hosted RoundLocker."""
    prof = inspect()
    if prof is not None and prof.damage:
        raise Damaged(prof.damage)
    return prof


def expectation(prof: Profile | None) -> str:
    """The pairing a process started in, as the tray hands it to the booth it starts (EXPECT_ENV)."""
    return json.dumps(list(prof.bound)) if prof is not None and prof.bound else "self-hosted"


def check_expected(prof: Profile | None) -> None:
    """A booth started by the tray runs only in the pairing the tray started in: PairingChanged when
    this PC was paired or unpaired since (else a booth restarted after an unpair would run as the
    self-hosted RoundLocker inside the cloud profile, and one restarted after a pairing, in a profile
    its tray knows nothing of)."""
    want = appdir.env("CLOUD_EXPECT")
    if enabled() and want is not None and want != expectation(prof):
        raise PairingChanged("this PC was paired with RoundLocker Cloud, or unpaired, since RoundLocker started: "
                             "quit RoundLocker and start it again")


def _lifecycle(home: Path, who: str, timeout: float):
    from .locks import file_lock

    return file_lock(home / f"{who}.lock", timeout, "RoundLocker is running with this pairing: it holds")


@contextmanager
def running(prof: Profile, who: str, wait: float = 30.0):
    """Held while a paired booth (`run`) or tray (`tray`) runs in the profile, so it isn't unpaired from
    under it (`unpair` without --force refuses meanwhile). Taken before anything is logged or captured,
    and the pairing is looked at again once it's held, as an unpair may have finished between `prof`
    being checked and the lock being taken: yields the pairing as it stands, the same one as `prof`,
    else raises PairingChanged (unpaired, or paired again) or Damaged. TimeoutError: another holds it."""
    with _lifecycle(prof.home, who, wait):
        now = inspect()
        if now is None:
            raise PairingChanged("this PC was unpaired from RoundLocker Cloud as RoundLocker started: start it again")
        if now.damage:
            raise Damaged(now.damage)
        if now.bound != prof.bound or now.home != prof.home:
            raise PairingChanged("this PC's RoundLocker Cloud pairing changed as RoundLocker started: start it again")
        yield now


def load_profile_env(path: Path) -> list[str]:
    """Paired: set the profile .env's PC-local keys (OBS's password) in
    this process, and nothing else that's in the file (a self-hosted .env copied over it, say: its AWS
    and other service keys stay out). Returns the names set."""
    from .report import env_pairs

    names, left = [], []
    for k, v in env_pairs(path):
        if k in LOCAL_ENV_KEYS:
            os.environ[k] = v
            names.append(k)
        else:
            left.append(k)
    if left:
        log.warning("Not used while paired with RoundLocker Cloud (%s): %s", path, ", ".join(dict.fromkeys(left)))
    return names


# ---- making a profile -----------------------------------------------------------------------

def seed_config(cfg: Any) -> dict[str, Any]:
    """A profile's config.yaml: the CARRIED settings of `cfg`, less the private bits (the news feeds
    added, the shed's location: weather is off, as it needs one; set it in the profile to have it)."""
    data = cfg.model_dump(mode="json", include=set(CARRIED))
    data.get("news", {}).pop("feeds", None)
    weather = data.get("weather", {})
    for k in ("location", "country", "place", "latitude", "longitude"):
        weather.pop(k, None)
    weather["enabled"] = False
    return data


def _write_new(path: Path, text: str, mode: int = 0o644) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def make_profile(key: tuple | list, rec: dict[str, Any], seed: dict[str, Any] | None = None) -> Path:
    """Make a pairing's profile home, as it's paired (only then: startup never makes one), one process
    at a time and checked again under the lock: pairing.json, config.yaml (`seed`, else the defaults'
    CARRIED settings), an empty .env and logs/season.db bound to the pairing. What's there already is
    kept: nothing is replaced."""
    import yaml

    from .config import Config
    from .locks import file_lock

    home = home_for(key)
    root().mkdir(parents=True, exist_ok=True)
    with file_lock(root() / f"{home.name}.lock", 120.0, "another process has held"):
        home.mkdir(parents=True, exist_ok=True)
        mark = home / FOLDER_FILE
        if not mark.exists():
            _write_new(mark, json.dumps({"key": list(key), "sim_name": rec.get("sim_name"),
                                         "made_at": time.time()}, indent=1))
        elif folder_identity(home) != tuple(key):
            raise CloudError(f"{home} was made for another RoundLocker Cloud pairing")
        if not (home / "config.yaml").exists():
            body = yaml.safe_dump(seed if seed is not None else seed_config(Config()), sort_keys=False,
                                  allow_unicode=True)
            _write_new(home / "config.yaml", "# RoundLocker Cloud profile: this PC's booth while it's paired.\n" + body)
        if not (home / ".env").exists():
            _write_new(home / ".env", "", 0o600)
        logs = home / "logs"
        logs.mkdir(exist_ok=True)
        if not (logs / "season.db").exists():
            _new_season(logs, key)
    return home


def _new_season(logs: Path, key: tuple | list) -> None:
    """An empty season file bound to the pairing before it's the season file, so it's never there unbound."""
    from . import cloud_rounds
    from .store import Store

    new = logs / "season.db.new"
    for leftover in logs.glob("season.db.new*"):
        leftover.unlink()
    Store(str(new), new_session=False).db.close()
    cloud_rounds.bind(str(new), tuple(key))
    one = sqlite3.connect(new)
    try:   # (one file, with nothing of it left in a WAL beside it, to rename; the booth makes it WAL again)
        one.execute("PRAGMA journal_mode = DELETE")
    finally:
        one.close()
    for side in logs.glob("season.db.new-*"):
        side.unlink()
    if (logs / "season.db").exists():
        raise CloudError(f"{logs / 'season.db'} appeared meanwhile; it's kept")
    os.replace(new, logs / "season.db")


def booth_config(cfg: Any, prof: Profile | None, replay: bool = False) -> Any:
    """The config a process runs with: `cfg` itself unpaired (prof None). Paired, one built from
    scratch: the profile config's CARRIED settings, every other one its default, working in the
    profile's home with no league (every round practice), and the self-hosted booth's jobs off: the
    stats page, publishing, the league page and recaps, S3 backups, the live stream's bucket and the
    recordings kept on the PC, the site table's chat and alerts, Squabbit, bookings and phone pushes;
    the local backups shortened to BACKUP_DAYS daily copies, none weekly; and all AI through the
    paired booth proxy.
    The live stream itself (OBS, its folder and when it's on air) is the profile config's own `live`
    settings: on there, it goes to RoundLocker Cloud (cloud_stream), never to a bucket; off by default.
    With it on, the booth reads and answers the cloud's chat (cloud_chat), at the chat's defaults.
    The booth settings kept from the website (cloud_settings), once there are any, are laid over the
    profile config's website-owned settings first (the chat's among them; it's on with the stream
    unless they turn it off; the stream itself stays the profile's, each bay's own); not for a replay
    (`replay`, or the profile's source a replay)."""
    if prof is None:
        return cfg
    src = cfg.model_copy(deep=True)
    web = None
    if (kept := sys.modules.get(f"{__package__}.cloud_settings")) is not None:
        kept.started = None   # (this config's own: a replay's, or one laid with nothing, has none)
    if not replay and src.source.type != "replay" and prof.bound is not None and not prof.damage:
        from . import cloud_settings

        web = cloud_settings.lay(src, prof)
    out = type(cfg)()
    for name in CARRIED:
        setattr(out, name, getattr(src, name))
    out.log_dir = str(prof.logs)                 # logs, prompt logs, screens, round files, problem reports
    out.db_path = str(prof.db)
    out.history_file = str(prof.home / "data" / "history.json")
    out.league_file = None
    out.publish.enabled, out.publish.bucket, out.publish.recaps = False, None, False
    out.backup.s3, out.backup.dir = False, None                       # (local copies, in the profile)
    # Their job paired is tonight's file and the rounds not yet sent, not history the cloud has: a week.
    out.backup.daily, out.backup.weekly = BACKUP_DAYS, 0
    if src.live.enabled:   # (streamed to RoundLocker Cloud: nothing kept on the PC, no bucket)
        out.live = src.live
        out.live.keep_days, out.live.local_keep_days = 0, 0
    else:
        out.live.enabled, out.live.with_rounds, out.live.launch_obs, out.live.local_keep_days = False, False, False, 0
    # The chat is the cloud's (its members', on the Live tab), while the stream goes there; no table, no alerts.
    said = (web or {}).get("chat")
    if web is not None:
        out.chat = src.chat
    out.chat.enabled = bool(src.live.enabled) and (not isinstance(said, dict) or "enabled" not in said
                                                   or src.chat.enabled)
    out.chat.table, out.chat.alerts = None, False
    out.squabbit.enabled = out.booking.enabled = False
    out.notify.provider = "none"
    from .cloud_ai import configure

    configure(out)
    return out


def web_stats_url(prof: Profile | None) -> str | None:
    """The stats page on RoundLocker Cloud for a pairing's default league (a home tenant's league), at its
    verified API origin (Profile.origin) only: none for a pairing that can't be trusted."""
    if prof is None or not prof.origin:
        return None
    league = prof.rec.get("league_id")
    if not isinstance(league, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", league):
        return None
    return f"{prof.origin}/leagues/{league}/"


def web_booth_url(prof: Profile | None) -> str | None:
    """The booth settings on RoundLocker Cloud for a pairing's default league (web_stats_url's page)."""
    url = web_stats_url(prof)
    return url and url + "#booth"


def check_api(api: str) -> str:
    """The API's origin (canon): https, or http only to this computer."""
    raw = str(api).strip()
    try:
        u = urlsplit(raw)
        local = u.hostname in ("localhost", "127.0.0.1", "::1")
        u.port
    except ValueError:
        raise CloudError(f"{api!r} isn't a RoundLocker Cloud address (https://host)") from None
    if not u.hostname or u.scheme.lower() not in ("https", "http") or (u.scheme.lower() == "http" and not local) \
            or u.path.strip("/") or u.query or u.fragment or u.username or u.password:
        raise CloudError(f"{api!r} isn't a RoundLocker Cloud address (https://host)")
    return canon(raw)


def show_fingerprint(fingerprint: str) -> str:
    """As the pairing page shows it, so the owner can match the two."""
    return f"{fingerprint[:4]} {fingerprint[4:8]}".upper()


# ---- the token store ------------------------------------------------------------------------

def _dpapi(data: bytes, protect: bool, entropy: bytes = _ENTROPY) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32   # type: ignore[attr-defined]
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.POINTER(Blob), ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    def blob(b: bytes) -> tuple[Blob, Any]:
        buf = ctypes.create_string_buffer(b, len(b))
        return Blob(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    src, _keep = blob(data)
    ent, _keep2 = blob(entropy)
    out = Blob()
    UI_FORBIDDEN = 0x1
    if not fn(ctypes.byref(src), "RoundLocker Cloud" if protect else None, ctypes.byref(ent), None, None,
              UI_FORBIDDEN, ctypes.byref(out)):
        raise ctypes.WinError()   # type: ignore[attr-defined]
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def protect(data: bytes) -> str:
    """Encrypt for this Windows user (DPAPI). Elsewhere (development) it's only encoded; the file is
    still readable by its owner alone."""
    if sys.platform == "win32":
        return "dpapi:" + base64.b64encode(_dpapi(data, True)).decode()
    return "plain:" + base64.b64encode(data).decode()


def unprotect(text: str) -> bytes:
    """On Windows only what DPAPI protected for this user is read: never a `plain:` one (development's,
    elsewhere), which anyone could have written."""
    return _unprotect(text)[0]


def _unprotect(text: str) -> tuple[bytes, bool]:
    """unprotect's, and whether it took the entropy from before the rename (_OLD_ENTROPY): a pass
    protected then is still read, and protected anew (TokenStore.old) as it's next used."""
    kind, _, body = str(text).partition(":")
    raw = base64.b64decode(body)
    if sys.platform == "win32":
        if kind == "dpapi":
            try:
                return _dpapi(raw, False), False
            except OSError:
                try:
                    return _dpapi(raw, False, _OLD_ENTROPY), True
                except OSError:
                    pass
                raise
    elif kind == "plain":
        return raw, False
    raise CloudError("this PC's RoundLocker Cloud pairing can't be read here; pair it again")


def binding(rec: dict[str, Any]) -> list:
    """What a pairing's tokens were issued for: its API, tenant and device (folder_key)."""
    return list(folder_key(rec))


class TokenStore:
    """This PC's pairing in one JSON file: who it is (tenant, bay, device, API) in the clear, and,
    protected, the tokens with the API, tenant and device they were issued for. A clear part that no
    longer says the same (an edit to its `api`, say) is refused, so the tokens never go elsewhere.
    Every read-modify-write happens under `lock()`, across processes; writes are atomic."""

    revision = 0  # process-local invalidation; other processes must still poll

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.old = False   # the last read's pass was protected as before the rename (Cloud.access_token renews it)

    def lock(self, timeout: float = 120.0):
        from .locks import file_lock

        return file_lock(self.path.with_name(self.path.name + ".lock"), timeout, "another process has held")

    def read(self) -> dict | None:
        """The pairing with its tokens, every field checked (_open_marker); None unpaired."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raise CloudError(f"couldn't read {self.path} ({e}); pair this PC again") from None
        try:
            clear, tokens, _bound, self.old = _open_marker(raw, self.path)
        except _Bad as e:
            raise (PairingChanged if e.changed else CloudError)(f"{e}; pair this PC again") from None
        return clear | {"tokens": tokens}

    def write(self, rec: dict) -> None:
        body = {k: v for k, v in rec.items() if k != "tokens"}
        body["v"] = STORE_VERSION
        body["secret"] = protect(json.dumps({"tokens": rec["tokens"], "bind": binding(rec),
                                             "machine": machine_id()}).encode())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + f".{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(body, f, indent=1)
            # Its contents on the disk before it takes the old file's name: after a power cut the
            # pairing is the old file or the new one, whole, never a part of either. Which of the
            # two doesn't matter: the API hands the old refresh token the new one again until the
            # new one has been used, and that's ten minutes off (the next refresh), by when the
            # rename below has long been on the disk too.
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        TokenStore.revision += 1
        _sync_name(self.path)

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)
        TokenStore.revision += 1


# ---- talking to the API ---------------------------------------------------------------------

def _http(api: str, http: Any = None) -> Any:
    if http is not None:
        return http
    import httpx

    from .updater import current_version

    # The environment's proxy and certificate settings apply, as to any program on the PC: a venue
    # whose network goes through a proxy reaches RoundLocker Cloud through it. (What that lets the PC's
    # own operator see is their own pass; the API limits what a pass can do.) A client that can't be
    # made at all (a stale SSL_CERT_FILE, say) is the network failing, not a crash. The User-Agent
    # carries the old name's version too, for an API that only knows that one (its minimum version check).
    try:
        return httpx.Client(base_url=api, timeout=30.0, follow_redirects=False,
                            headers={"User-Agent": f"RoundLocker/{current_version()} Shotcast/{current_version()}"})
    except Exception as e:   # noqa: BLE001 - no client at all (its certificates can't be loaded, say)
        raise Unreachable(f"couldn't reach RoundLocker Cloud: {e}") from None


def _message(r: Any) -> str:
    """The API's own words for a refusal."""
    try:
        body = r.json()
    except ValueError:
        return f"HTTP {r.status_code}"
    detail = body.get("detail", body) if isinstance(body, dict) else body
    if isinstance(detail, dict):
        fields = detail.get("fields")
        if isinstance(fields, list) and fields:   # (what in a body was refused)
            said = "; ".join(f"{'.'.join(str(p) for p in f.get('loc') or [])}: {f.get('msg')}" for f in fields[:5]
                             if isinstance(f, dict))
            return f"{detail.get('message') or detail.get('error')} ({said})"
        return str(detail.get("message") or detail.get("error") or detail)
    if isinstance(detail, list):   # a validation error
        return "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
    return str(detail)


def _send(http: Any, method: str, path: str, body: Any = None, headers: dict | None = None,
          params: dict | None = None, timeout: float | None = None, raw: bytes | None = None) -> Any:
    """`body` is sent as JSON; `raw`, bytes already encoded (with the caller's Content-Type)."""
    data = raw if raw is not None else b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
    h = dict(headers or {})
    if method != "GET":
        h[BODY_HASH] = hashlib.sha256(data).hexdigest()
        if body is not None:
            h["Content-Type"] = "application/json"
    extra = {} if timeout is None else {"timeout": timeout}
    import httpx

    try:
        return http.request(method, path, content=data if method != "GET" else None, headers=h, params=params,
                            **extra)
    except (httpx.TransportError, OSError) as e:   # (the network: no answer at all)
        raise Unreachable(f"couldn't reach RoundLocker Cloud: {e}") from None


def _sync_name(path: Path) -> None:
    """Ask for a rename to `path` to be on the disk now: by syncing its folder where a folder can be
    opened (not Windows), and the renamed file itself on Windows (which flushes the file's own
    record). Best effort: nothing depends on it (TokenStore.write), and it isn't checked on Windows."""
    for target, flags in ((path.parent, os.O_RDONLY),) if os.name != "nt" else ((path, os.O_RDWR),):
        try:
            fd = os.open(target, flags)
        except OSError:
            continue
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)


def _tokens(got: Any) -> dict | None:
    """A token answer, if it's a whole one: every field this PC stores from it, each as the stored
    pairing must have it to be read back (_open_marker's own rules: what is written can always be
    read). Else None, and nothing this PC holds is replaced by it."""
    if not isinstance(got, dict):
        return None
    try:
        for name in ("refresh_token", "access_token", "device_id", "tenant_id", "sim_name"):
            _text(got, name)
        for name in ("league_id", "bay_id"):
            _text(got, name, optional=True)
    except _Bad:
        return None
    # httpx sends this as an ASCII header value. Never persist one it cannot send safely.
    if not re.fullmatch(r"[!-~](?:[ -~]*[!-~])?", got["access_token"]):
        return None
    life = got.get("access_expires_in")
    if isinstance(life, bool) or not isinstance(life, int) or life <= 0:
        return None
    return got


def _fresh(got: dict) -> dict:
    """What a token answer says about the pairing (the bay's id only if the API gives one)."""
    out = {"league_id": got.get("league_id"), "tenant_id": got["tenant_id"], "sim_name": got["sim_name"]}
    if got.get("bay_id"):
        out["bay_id"] = got["bay_id"]
    return out


class Cloud:
    """The paired PC's view of the API: device-authenticated requests, refreshing as needed. Bound to
    the pairing it was made for (`identity`): once the stored pairing is another, every request it
    would make raises PairingChanged. `expect`: the protected binding it must be (a Profile's
    `bound`, as checked), else PairingChanged. The network's failures raise Unreachable."""

    def __init__(self, store: TokenStore, http: Any = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, expect: tuple | None = None) -> None:
        self.store, self.clock, self.sleep = store, clock, sleep
        # (how long a wait has lasted is counted in elapsed seconds, not by the time of day; a test's
        # own clock serves for both)
        self.elapsed = time.monotonic if clock is time.time else clock
        rec = store.read()
        if rec is None:
            raise NotPaired("this PC isn't paired with RoundLocker Cloud")
        if expect is not None and tuple(binding(rec)) != tuple(expect):
            raise PairingChanged("this PC's RoundLocker Cloud pairing isn't the one checked; nothing sent")
        if rec.get("refused"):
            refused = Refused(REPAIR)
            refused.code = rec.get("refused_code")
            raise refused
        self.device = {k: v for k, v in rec.items() if k != "tokens"}
        self.identity = identity(self.device)
        self.bound = binding(rec)   # (the protected binding: TokenStore.read checked the clear part against it)
        self.http = _http(moved(self.bound[0]), http)

    def _send(self, method: str, path: str, *args: Any, **kw: Any) -> Any:
        """Every request that carries a token: only to the API the tokens were issued for."""
        base = canon(str(getattr(self.http, "base_url", "") or ""))
        if base != canon(moved(self.bound[0])):
            raise PairingChanged(f"this PC's RoundLocker Cloud pass is for {self.bound[0]}, not {base or 'this address'}; "
                                 "nothing sent")
        return _send(self.http, method, path, *args, **kw)

    @property
    def league(self) -> str | None:
        """The tenant's default league: a home tenant's one league; often none at a venue."""
        return self.device.get("league_id")

    def _mine(self) -> dict:
        """The stored pairing, read under the store's lock, if it's still this one."""
        rec = self.store.read()
        if rec is None:
            raise NotPaired("this PC was unpaired from RoundLocker Cloud")
        if identity(rec) != self.identity or binding(rec) != self.bound:
            raise PairingChanged("this PC's RoundLocker Cloud pairing changed meanwhile; stopped")
        return rec

    def access_token(self, stale: str | None = None) -> str:
        """A current access token for this pairing. `stale`: one the API just refused, so a fresh one
        is needed even if it hasn't run out (unless another process has already replaced it)."""
        with self.store.lock():
            rec = self._mine()
            if self.store.old:   # (protected as before the rename: protected anew, its tokens as they are)
                try:
                    self.store.write(rec)
                except OSError:
                    pass   # (it's still read as it is: tried again next time)
            tok = rec["tokens"]
            if tok["access_token"] != stale and tok["access_exp"] - REFRESH_EARLY_S > self.clock():
                return tok["access_token"]
            # The API hands a spent refresh token the same new one again until that new one has been
            # used. So if this answer never gets saved (a lost connection, a crash, a power cut before
            # the file is on the disk), the token still stored is simply sent again, whenever this PC
            # next runs: nothing here has to be remembered about a refresh under way.
            try:
                got = self._refresh(tok["refresh_token"])
            except Refused as e:
                rec["refused"] = self.clock()   # kept, marked: `locate` says it needs pairing again
                rec["refused_code"] = e.code
                self._save(rec)
                raise
            rec["tokens"] = {"refresh_token": got["refresh_token"], "access_token": got["access_token"],
                             "access_exp": self.clock() + got["access_expires_in"]}
            fresh = _fresh(got)
            rec |= fresh
            self._save(rec)   # before using it: on the disk before any request is made with the new pass
            if identity(rec) != self.identity:
                raise PairingChanged("RoundLocker Cloud now has this PC as another bay or tenant; stopped")
            self.device |= fresh
            return got["access_token"]

    def _save(self, rec: dict) -> None:
        # The store holds the only copy of the new refresh token, so a passing failure (antivirus
        # holding the file, say) is retried rather than losing it.
        for attempt in range(6):
            try:
                self.store.write(rec)
                return
            except OSError as e:
                if attempt == 5:
                    raise CloudError(f"couldn't save this PC's new RoundLocker Cloud pass: {e}") from None
                self.sleep(0.5 * (attempt + 1))

    def _refresh(self, refresh_token: str) -> dict:
        # A lost response is safe to retry at any time (the API hands back the same new token till it
        # has been used); the window only bounds how long one call keeps its caller waiting.
        deadline = self.elapsed() + REFRESH_WINDOW_S
        attempt = 0
        while True:
            try:
                r = self._send("POST", "/api/devices/refresh",
                               {"refresh_token": refresh_token},
                          timeout=min(REFRESH_TIMEOUT_S, max(deadline - self.elapsed(), 1.0)))
            except Unreachable:
                problem = "RoundLocker Cloud couldn't refresh this PC's pass (unreachable)"
            else:
                # A 5xx can come from a proxy after the API rotated it, so it's retried like a lost answer.
                if r.status_code < 500 and r.status_code != 429:
                    break
                problem = f"RoundLocker Cloud couldn't refresh this PC's pass (http_{r.status_code})"
            attempt += 1
            wait = 2.0 * attempt
            if self.elapsed() + wait + 1.0 >= deadline:
                raise Unreachable(problem)
            self.sleep(wait)
        if r.status_code == 426:
            minimum = answered(r, MIN_VERSION_HEADER) or ""
            raise TooOld(minimum if re.fullmatch(r"\d{1,4}(?:\.\d{1,4}){1,3}", minimum) else None)
        try:
            got = r.json()
        except ValueError:
            got = None
        # Only the API's own word that this pass is finished marks the pairing as needing pairing
        # again; any other refusal (a proxy's 401, a code this app doesn't know) keeps it and is
        # tried again later.
        # (the whole refusal, as the API sends it: its code and that it means pairing again)
        if r.status_code == 401 and isinstance(got, dict) and isinstance(got.get("error"), str) \
                and got["error"] in REPAIR_CODES \
                and got.get("action") == "repair" and isinstance(got.get("message"), str):
            refused = Refused(REPAIR)
            refused.code = got["error"]
            raise refused
        got = _tokens(got) if r.status_code == 200 else None
        if got is None or got["device_id"] != self.device.get("device_id"):
            raise Unreachable("RoundLocker Cloud didn't refresh this PC's pass (invalid_refresh)")
        return got

    def request(self, method: str, path: str, body: Any = None, headers: dict | None = None,
                params: dict | None = None, raw: bytes | None = None, timeout: float | None = None, *,
                before_send: Callable[[], None] | None = None) -> Any:
        """`timeout`: each send's (the client's 30 s otherwise), not a refresh's."""
        token = self.access_token()
        if before_send:
            before_send()
        r = self._send(method, path, body, {**(headers or {}), **both(DEVICE_HEADER, token)}, params, raw=raw,
                       timeout=timeout)
        if r.status_code == 401:   # revoked meanwhile, or the clock is off: refresh once and retry
            token = self.access_token(stale=token)
            if before_send:
                before_send()
            r = self._send(method, path, body, {**(headers or {}), **both(DEVICE_HEADER, token)}, params, raw=raw,
                           timeout=timeout)
        _too_old(r)
        return r

    def me(self) -> dict:
        r = self.request("GET", "/api/devices/me")
        try:
            got = r.json() if r.status_code == 200 else None
        except ValueError:
            got = None
        if not isinstance(got, dict):
            raise CloudError(f"RoundLocker Cloud: {_message(r)}")
        return got

    def revoke(self) -> None:
        """Remove this PC from its tenant on the API (the pairing here is kept: `forget`). Only the API's
        204 confirms it: anything else, a refused refresh (Refused) too, raises."""
        r = self.request("DELETE", "/api/devices/me")
        if r.status_code != 204:
            raise CloudError(f"RoundLocker Cloud didn't confirm removing this PC: {_message(r)}")


def forget(st: TokenStore, bound: tuple | None, seen: str | None = None) -> None:
    """Delete this PC's pairing (its tokens), if it's still the one looked at, checked under the
    store's lock: the one bound to `bound`, or, for a pairing that can't be read (`bound` None), the
    very file that was inspected (`seen`: Profile.seen). A pairing made meanwhile is kept
    (PairingChanged)."""
    with st.lock():
        if bound is not None:
            try:
                rec = st.read()
            except Exception:   # noqa: BLE001 - it can't be read any more: nothing of another pairing's
                rec = None
            if rec is not None and tuple(binding(rec)) != tuple(bound):
                raise PairingChanged("this PC was paired again meanwhile; that pairing is kept")
        elif st.path.exists() and _seen(st.path) != seen:
            raise PairingChanged("this PC's pairing changed meanwhile (it was paired again, or repaired); "
                                 "it's kept: run it again")
        st.delete()


def _too_old(r: Any) -> None:
    if r.status_code == 426:
        raise TooOld(answered(r, MIN_VERSION_HEADER))


# ---- pairing --------------------------------------------------------------------------------

def pair(store: TokenStore, api: str, name: str | None = None, http: Any = None,
         clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
         say: Callable[[str], None] = print, prepare: Callable[[dict], Any] | None = None) -> dict:
    """Pair this PC: show a code for the owner to enter on the site, and wait for them to approve it.
    `prepare(rec)` runs once it's approved, before the pairing is stored (the CLI makes the profile
    then, so the marker is never there without it). Returns the stored pairing (without its tokens)."""
    from .locks import file_lock

    api = moved(check_api(api))   # (a new pairing is made with the site's new address)
    try:   # one pairing of this PC at a time, from its code to its pass being stored: a second one
        # approved for the same sim would revoke the first's device and then not be kept itself
        with file_lock(store.path.with_name("pairing.lock"), 0, "another pairing holds"):
            return _pair(store, api, name, http, clock, sleep, say, prepare)
    except TimeoutError:
        raise CloudError("this PC is being paired already (in another window): finish or stop that one "
                         "first") from None


def _pair(store: TokenStore, api: str, name: str | None, http: Any, clock: Callable[[], float],
          sleep: Callable[[float], None], say: Callable[[str], None], prepare: Callable[[dict], Any] | None) -> dict:
    with store.lock():
        if store.path.exists():
            raise CloudError("this PC is already paired; unpair it first")
    name = " ".join((name or socket.gethostname() or "Sim PC").split())[:NAME_MAX] or "Sim PC"
    mine = fingerprint()
    http = _http(api, http)
    r = _send(http, "POST", "/api/devices/pair", {"name": name, "fingerprint": mine})
    _too_old(r)
    if r.status_code != 201:
        wait = r.headers.get("Retry-After")
        raise CloudError(f"RoundLocker Cloud didn't start pairing: {_message(r)}"
                         + (f" (try again in {wait}s)" if wait else ""))
    start = r.json()
    say(f"On a phone or computer signed in to RoundLocker Cloud as the owner, open\n"
        f"  {start['verification_uri_complete']}\n"
        f"and check the code {start['user_code']} and this PC's fingerprint {show_fingerprint(mine)}.\n"
        f"Waiting for approval (the code lasts {start['expires_in'] // 60} minutes)...")
    interval = max(1, int(start["interval"]))
    # Past the code's own time by both of the API's windows (COLLECT_S each): an approved pairing can
    # be collected for one, and the pass, once collected, is handed out again for another (an answer
    # that was lost). The API's own "turned down" or "ran out" ends it at once.
    deadline = clock() + start["expires_in"] + 2 * COLLECT_S
    while clock() < deadline:
        sleep(interval)
        try:
            r = _send(http, "POST", "/api/devices/token", {"device_code": start["device_code"]})
        except Unreachable:   # (the network: keep polling)
            continue
        _too_old(r)
        if r.status_code == 200:
            try:
                got = _tokens(r.json())
            except ValueError:
                got = None
            if got is None:   # (not the API's whole answer: a proxy's page, say; ask again)
                continue
            rec = {"api": api, "device_id": got["device_id"], **_fresh(got), "name": name,
                   "fingerprint": mine,
                   "paired_at": time.time(),
                   "tokens": {"refresh_token": got["refresh_token"], "access_token": got["access_token"],
                              "access_exp": clock() + got["access_expires_in"]}}
            with store.lock():
                if store.path.exists():   # another pairing finished while this one waited
                    raise CloudError("this PC was paired meanwhile by another pairing; this one wasn't "
                                     "kept (remove it from the sims on the site)")
                if prepare is not None:
                    prepare(rec)
                store.write(rec)
            return {k: v for k, v in rec.items() if k != "tokens"}
        error = _error(r)
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        if error == "access_denied":
            raise CloudError("the owner turned this PC down")
        if error == "expired_token":
            raise CloudError("the code ran out before it was approved; start again")
        # Anything else (the API busy, a proxy's page, a code this app doesn't know) isn't a no: the
        # code is still good till it runs out.
        continue
    raise CloudError("the code ran out before it was approved; start again")


def _error(r: Any) -> str | None:
    if r.status_code != 400:
        return None
    try:
        body = r.json()
    except ValueError:
        return None
    return body.get("error") if isinstance(body, dict) else None


# ---- the command line -----------------------------------------------------------------------

def _default_league(d: dict) -> str:
    return f"with default league {d['league_id']}" if d.get("league_id") else "with no default league"


def _self_hosted_config(config: str | None) -> Path | None:
    """The self-hosted config.yaml to seed a profile from, read only here as the PC is paired. `config` None: the one in
    this folder, else the Windows app's."""
    from .tray import default_home

    if config is not None:
        path = Path(config)
        if _in_profile(path):
            raise CloudError(f"{path} is a RoundLocker Cloud profile's (another pairing's settings and keys), not "
                             "the self-hosted RoundLocker's: give that one's config.yaml")
    else:
        path = Path("config.yaml")   # (not a cloud profile's: a prompt left open in one, say)
        if not path.is_file() or _in_profile(path):
            path = default_home() / "config.yaml"
    return path if path.is_file() else None


def check_self_hosted(config: str | Path) -> None:
    """Unpaired, as RoundLocker starts: the self-hosted RoundLocker never runs in a cloud profile's home (a
    prompt left open in one across an unpair, or --home naming one): its season file and keys are a
    pairing's, kept for it, not the self-hosted booth's to carry on in. CloudError says so."""
    if not enabled():
        return
    # The folder it's started in too: with -c naming a config elsewhere, whatever that config leaves
    # relative (logs/season.db, say) would still be the profile's.
    for where in (Path(config), Path.cwd() / "config.yaml"):
        if _in_profile(where):
            raise CloudError(f"{where.resolve().parent} is a RoundLocker Cloud profile, kept from when this PC "
                             "was paired: the self-hosted RoundLocker doesn't run in it. Start RoundLocker from its "
                             "own folder (or its Start menu shortcut).")


def _in_profile(path: Path) -> bool:
    """Whether a file is in a cloud profile's home (this pairing's, or one kept from an earlier one):
    never the seed of another profile, whose settings and keys would then pass from one pairing to
    the next."""
    folder = path.resolve().parent
    return folder_identity(folder) is not None or folder == root().resolve() or root().resolve() in folder.parents


def _seed(config: str | None) -> dict:
    from .config import Config, load_config

    path = _self_hosted_config(config)
    cfg = load_config(path) if path is not None else Config()
    seed = seed_config(cfg)
    _installer_gspro(seed)
    return seed


def _installer_gspro(seed: dict[str, Any]) -> None:
    """The GSPro folder picked in the installer goes into a new profile's settings when the
    self-hosted RoundLocker hasn't taken it up yet (a PC paired straight after installing, before its
    first start: the paired tray never applies the pick). The pick is left pending for the
    self-hosted config.yaml, which this doesn't touch."""
    from . import gspro_dir
    from .tray import pending_installer_gspro_dir

    folder = pending_installer_gspro_dir()
    source = seed.get("source")
    if not folder or not isinstance(source, dict):
        return
    source["connector_log"], source["gspro_courses_dirs"] = gspro_dir.paths(folder)


def _describe(items: list[tuple[str, str]]) -> str:
    return "\n".join(f"  {uuid}: {what}" for uuid, what in items)


def main(argv: list[str] | None = None) -> None:
    import argparse

    p = argparse.ArgumentParser(prog="python -m commentator.cloud", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("pair", help="Pair this PC with RoundLocker Cloud as one of a tenant's sims")
    s.add_argument("--api", required=True, help="the site's address, e.g. https://app.roundlocker.com")
    s.add_argument("--name", help="what the owner sees this PC as (default: its computer name)")
    s.add_argument("--config", help="the self-hosted config.yaml to start the profile's settings from "
                                    "(default: this folder's, else the Windows app's)")
    sub.add_parser("status", help="Which tenant and sim this PC is, and how its rounds stand")
    s = sub.add_parser("upload", help="Send this PC's finished rounds now")
    s.add_argument("--retry-refused", action="store_true",
                   help="try again the rounds RoundLocker Cloud refused too often to be tried again by themselves")
    sub.add_parser("sync", help="Bring the leagues this PC keeps from RoundLocker Cloud up to date now")
    s = sub.add_parser("unpair", help="Stop using RoundLocker Cloud and remove this PC from its tenant")
    s.add_argument("--force", action="store_true",
                   help="unpair even with rounds not yet on RoundLocker Cloud, or if it can't be reached")
    a = p.parse_args(argv)
    if not enabled():
        sys.exit("RoundLocker Cloud isn't available yet: RoundLocker runs self-hosted, on this PC, as it always can.")
    st = store()
    restart = "Restart RoundLocker to apply."
    try:
        if a.cmd == "pair":
            if inspect() is not None:
                sys.exit("This PC is already paired (or its pairing is damaged): unpair it first.")
            seed = _seed(a.config)
            d = pair(st, a.api, a.name, prepare=lambda rec: make_profile(folder_key(rec), rec, seed))
            print(f"Paired as {d['name']!r} (sim {d['sim_name']!r}) {_default_league(d)}; its RoundLocker is in "
                  f"{home_for(folder_key(d))}. No provider keys are copied. "
                  + restart)
            if n := _left_behind(home_for(folder_key(d))):
                # (a pairing's rounds go up under that pairing only: there's no way to move them to this one)
                print(f"Note: {n} round(s) from an earlier pairing of this PC weren't confirmed as on RoundLocker "
                      "Cloud. They can't be sent under this pairing: what didn't arrive stays on this PC only.")
            return
        prof = inspect()   # (damaged, it can still be looked at and unpaired)
        if prof is None:
            sys.exit("This PC isn't paired with RoundLocker Cloud.")
        if a.cmd == "status":
            _status(prof)
        elif a.cmd == "upload":
            from . import cloud_rounds

            if prof.damage:
                raise Damaged(prof.damage)
            if prof.problem:
                sys.exit(f"Nothing sent: {prof.problem}")
            cl = Cloud(st, expect=prof.bound)
            if a.retry_refused:
                print(f"Trying {cloud_rounds.retry_refused(str(prof.db))} refused round(s) again")
            # A round goes once what it would send has stood still for a while (cloud_rounds.QUIET_S),
            # as this run has watched it: so it looks again till none is left settling.
            pace, sent, told = cloud_rounds.Pace(), 0, False
            try:
                while True:
                    out = cloud_rounds.drain(cl, str(prof.db), pace, cloud_rounds.CEILING_S)
                    sent += len(out.sent)
                    if not out.settling or out.waiting:
                        break
                    if not told:
                        print(f"Waiting for {out.settling} round(s) to settle (up to "
                              f"{int(cloud_rounds.QUIET_S)} seconds; {int(cloud_rounds.CEILING_S)} for one still changing)")
                        told = True
                    time.sleep(UPLOAD_LOOK_S)
            except (cloud_rounds.Blocked, cloud_rounds.NotThisPairing, TimeoutError) as e:
                sys.exit(str(e))
            print(f"Sent {sent} round(s); {out.waiting} to retry")
            # How the queue stands now, not only what this run did: any finished round that still
            # isn't on RoundLocker Cloud (one that failed before, too) fails the command.
            left = [(u, what) for u, what in cloud_rounds.outstanding(str(prof.db)) if what != "in progress"]
            if left:
                sys.exit(f"{len(left)} round(s) still aren't on RoundLocker Cloud:\n{_describe(left)}")
        elif a.cmd == "sync":
            from . import cloud_leagues

            if prof.damage:
                raise Damaged(prof.damage)
            if prof.problem:
                sys.exit(f"Nothing asked: {prof.problem}")
            try:
                done = cloud_leagues.sync(Cloud(st, expect=prof.bound), prof.logs)
            except (cloud_leagues.Throttled, cloud_leagues.Bad, TimeoutError) as e:
                sys.exit(str(e))
            except OSError as e:   # (the profile's files: what was kept stays as it was on the disk)
                sys.exit(f"The leagues kept in {prof.logs / cloud_leagues.FOLDER} couldn't be read or written: {e}")
            print(f"Leagues: {len(done.setups)} setup(s) and {len(done.packs)} pack(s) fetched"
                  + (f" (and {len(done.seasons)} seasons part(s))" if done.seasons else "")
                  + f", {len(done.dropped)} forgotten; {done.pairs} ready")
            if done.settings is not None:
                print(f"Booth settings: revision {done.settings} kept; the booth takes them up between rounds")
            if done.held:
                print(f"Not asked for: the {cloud_leagues.held_text(done.held)} is spent; try again in "
                      f"{int(max(done.held.values()))}s")
            if done.failed or done.settings_failed:
                sys.exit("Not brought up to date (what's kept stays): "
                         + ", ".join(done.failed + (["the booth settings"] if done.settings_failed else [])))
        elif a.cmd == "unpair":
            _unpair(prof, st, a.force)
            print("Unpaired: this PC is a self-hosted booth again, with its own data"
                  + (f" (the rest of the profile, its season file, backups, settings and logs, is kept in "
                     f"{prof.home})" if prof.home else "") + ". " + restart)
    except CloudError as e:
        sys.exit(str(e))


def _left_behind(home: Path) -> int:
    """How many rounds in this PC's other profiles (earlier pairings') aren't on RoundLocker Cloud. A
    profile that can't be read counts for none: this is only for a note as the PC is paired."""
    from . import cloud_rounds

    n = 0
    try:
        others = [h for h in root().iterdir() if h.is_dir() and h.resolve() != home.resolve()
                  and folder_identity(h) is not None and (h / "logs" / "season.db").is_file()]
    except OSError:
        return 0
    for other in others:
        try:
            n += len(cloud_rounds.outstanding(str(other / "logs" / "season.db")))
        except Exception:   # noqa: BLE001 - a damaged or busy season file
            log.debug("Couldn't read %s", other, exc_info=True)
    return n


def _local(prof: Profile) -> list[tuple[str, str]] | None:
    """The profile's rounds not yet on RoundLocker Cloud, read here (None when its season file can't be)."""
    from . import cloud_rounds

    if prof.home is None or not prof.db.is_file():
        return None
    try:
        return cloud_rounds.outstanding(str(prof.db))
    except Exception:   # noqa: BLE001 - a damaged season file
        return None


def _status(prof: Profile) -> None:
    from . import cloud_rounds

    if prof.damage:
        print(f"Paired, but the pairing can't be used: {prof.damage}. {FIX}")
    elif prof.problem:
        print(f"Paired, but disconnected: {prof.problem}")
    else:
        try:
            me = Cloud(store(), expect=prof.bound).me()
            print(f"Paired as {me.get('name')!r} (sim {me.get('sim_name')!r}) {_default_league(me)}"
                  + ("; the league is suspended" if me.get("league_active") is False else ""))
        except CloudError as e:
            print(f"Paired as {prof.rec.get('name')!r} (sim {prof.rec.get('sim_name')!r}); "
                  f"RoundLocker Cloud didn't answer: {e}")
    print(f"Profile: {prof.home or 'unknown'}")
    if prof.home is not None and prof.db.is_file():
        try:
            q = cloud_rounds.status(str(prof.db))
            left = cloud_rounds.outstanding(str(prof.db))
        except Exception as e:   # noqa: BLE001 - a damaged season file
            print(f"Rounds: its season file can't be read ({e})")
            return
        print("Rounds: " + ", ".join(f"{q[k]} {what}" for k, what in cloud_rounds.STATUS_WORDS))
        for uuid, what in left:
            if "(" in what:   # (its last try failed: why)
                print(f"  {uuid}: {what}")


def _unpair(prof: Profile, st: TokenStore, force: bool) -> None:
    """Without `force`: refuses while RoundLocker runs with this pairing (its lifecycle lock), and, under
    that lock, unless it's still the pairing checked and every round is acknowledged; then the API
    must confirm removing the PC (204) before the pairing is forgotten here. With `force`: says what's
    left behind, and forgets it here whatever the API said (or a damaged pairing). Either way the
    profile's copies of the cloud's (the history file, the leagues) are deleted and its season file,
    backups, settings and logs kept (`_forget_cloud_copies`); without `force`, each earlier pairing's
    whole profile whose every round is on RoundLocker Cloud is deleted too (`_forget_earlier`)."""
    if prof.damage:
        if not force:
            sys.exit(f"Not unpaired: {prof.damage}. Pass --force to forget this PC's pairing here.")
        left = _local(prof)
        if left:
            print(f"Left on this PC only, never sent ({prof.home}):\n{_describe(left)}")
        print("The pairing couldn't be used, so RoundLocker Cloud wasn't asked to remove this PC: remove it "
              "from the sims on the site.")
        forget(st, None, prof.seen)
        _forget_cloud_copies(prof)
        return
    with ExitStack() as held:
        if not force:
            try:
                for who in LIFECYCLE:
                    held.enter_context(_lifecycle(prof.home, who, 0))
            except TimeoutError:
                sys.exit("Not unpaired: RoundLocker is running with this pairing; stop RoundLocker first.")
            now = inspect()
            if now is None or now.damage or now.bound != prof.bound:
                sys.exit("Not unpaired: this PC's pairing changed meanwhile; run it again.")
        left = _local(prof)
        if left is None:
            left = [("?", "the season file can't be read")]
        if left and not force:
            sys.exit(f"Not unpaired: {len(left)} round(s) aren't on RoundLocker Cloud yet:\n{_describe(left)}\n"
                     "Let them upload (cloud upload), or pass --force to unpair and leave them on this PC only.")
        try:
            Cloud(st, expect=prof.bound).revoke()
        except Refused as e:
            if e.code == SIGNED_OUT:   # (an earlier unpair got through; its answer never arrived)
                print("RoundLocker Cloud had already removed this PC (an earlier unpair).")
            elif not force:
                sys.exit("Not unpaired: RoundLocker Cloud no longer accepts this PC, so it can't confirm removing "
                         "it. Remove this PC from the sims on the site, then unpair with --force.")
            else:
                print("RoundLocker Cloud no longer accepts this PC, so removing it wasn't confirmed: remove it from "
                      "the sims on the site.")
        except CloudError as e:
            if not force:
                sys.exit(f"Not unpaired: {e}. Pass --force to forget the pairing here anyway (then remove this "
                         "PC from the sims on the site).")
            print(f"RoundLocker Cloud didn't confirm removing this PC ({e}): remove it from the sims on the site.")
        except Exception as e:   # noqa: BLE001 - whatever went wrong, a forced unpair still forgets it here
            if not force:
                raise
            print(f"RoundLocker Cloud wasn't asked to remove this PC ({e!r}): remove it from the sims on the site.")
        if left:
            print(f"Left on this PC only, never sent ({prof.home}):\n{_describe(left)}")
        forget(st, prof.bound)
        _forget_cloud_copies(prof)
        if not force:
            _forget_earlier(st, prof.home)


def _forget_cloud_copies(prof: Profile) -> None:
    """The cloud's copies kept in the profile go with the pairing: the history answers (cloud_history,
    with SQLite's files beside it), the leagues (cloud_leagues) and the booth settings (cloud_settings);
    another pairing's are its own. The profile's own season file, its backups, config.yaml and logs
    stay. Says what was deleted; what can't be (a booth still holding it, unpaired with --force, say) is
    said, not raised."""
    if prof.home is None:
        return
    from . import cloud_history, cloud_leagues, cloud_settings

    gone: list[str] = []
    try:
        if cloud_settings.forget(prof.logs):
            gone.append(cloud_settings.FILE)
    except (OSError, TimeoutError) as e:
        print(f"{cloud_settings.path_for(prof.logs)} couldn't be deleted ({e}): delete it by hand once RoundLocker "
              "is stopped.")
    history = prof.logs / cloud_history.FILE
    for path in [history.with_name(history.name + end) for end in ("", "-wal", "-shm", "-journal")]:
        try:
            path.unlink()
            gone.append(path.name)
        except FileNotFoundError:
            pass
        except OSError as e:   # (a booth still running: a forced unpair, on Windows)
            print(f"{path} couldn't be deleted ({e}): delete it by hand once RoundLocker is stopped.")
    folder = prof.logs / cloud_leagues.FOLDER
    there = folder.exists()
    try:
        cloud_leagues.forget(prof.logs)
        if there:
            gone.append(f"{cloud_leagues.FOLDER}{os.sep}")
    except (OSError, TimeoutError) as e:
        print(f"The leagues kept in {folder} couldn't be deleted ({e}): delete that folder by hand.")
    if gone:
        print(f"Deleted RoundLocker Cloud's copies from {prof.logs}: {', '.join(gone)} (the history answers, "
              "leagues and booth settings it gave this PC). Kept: the season file and its backups.")


def _forget_earlier(st: TokenStore, home: Path) -> None:
    """As the PC is unpaired (not --force): each earlier pairing's profile (root()'s other homes) whose
    every round is on RoundLocker Cloud, as `_left_behind` judges it, is deleted whole; one with rounds
    that aren't, whose season file can't be read, or that RoundLocker is running in, is kept. Under the
    store's lock, so a pairing made meanwhile (its profile made before its marker) is never taken for
    an earlier one; a pairing file there that can't be read deletes nothing. Says what was deleted and
    what was kept."""
    with ExitStack() as locked:
        try:
            locked.enter_context(st.lock())
        except TimeoutError as e:
            print(f"This PC is unpaired, but its earlier pairings' profiles weren't looked at ({e}): they're kept.")
            return
        try:
            rec = st.read()
        except Exception as e:   # noqa: BLE001 - a marker there that can't be read: whose it is can't be told
            print(f"This PC's pairing file can't be read ({e}): no earlier pairing's profile was deleted.")
            return
        current = folder_key(rec) if rec is not None else None
        try:
            others = sorted(h for h in root().iterdir() if h.is_dir() and not h.is_symlink()
                            and h.resolve() != home.resolve() and folder_identity(h) is not None
                            and folder_identity(h) != current and (h / "logs" / "season.db").is_file())
        except OSError:
            return
        for other in others:
            _forget_one(other)


def _forget_one(other: Path) -> None:
    """One earlier pairing's profile, deleted whole if every round in it is on RoundLocker Cloud (and nothing
    runs in it); else kept. Says which."""
    import shutil

    from . import cloud_rounds

    try:
        with ExitStack() as held:
            for who in LIFECYCLE:
                held.enter_context(_lifecycle(other, who, 0))
            left = cloud_rounds.outstanding(str(other / "logs" / "season.db"))
    except TimeoutError:
        print(f"Kept {other}, an earlier pairing's profile: RoundLocker is running in it.")
        return
    except Exception as e:   # noqa: BLE001 - a damaged or busy season file
        print(f"Kept {other}, an earlier pairing's profile: its season file can't be read ({e}).")
        return
    if left:
        print(f"Kept {other}, an earlier pairing's profile: {len(left)} round(s) in it aren't on RoundLocker Cloud.")
        return
    shutil.rmtree(other, ignore_errors=True)
    if other.exists():
        print(f"{other}, an earlier pairing's profile with every round on RoundLocker Cloud, couldn't all be deleted "
              "(a file in it held open?): delete that folder by hand.")
        return
    try:
        (root() / f"{other.name}.lock").unlink(missing_ok=True)
    except OSError:
        pass
    print(f"Deleted {other}, an earlier pairing's whole profile (its settings and .env keys, season file with its "
          "practice stretches, backups and logs): every round in it is on RoundLocker Cloud.")

if __name__ == "__main__":
    main()
