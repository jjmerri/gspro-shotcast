"""A paired booth's leagues from RoundLocker Cloud (commentator/cloud_leagues.py): each league's setup and
pack synced into the profile, only what moved fetched, kept only as a matching pair, forgotten when
the cloud says so, aged out, deleted on unpair, and nothing of it self-hosted or replaying."""
import asyncio
import gzip
import json
import logging
import os
import sys
import threading
import time

import httpx
import pytest

from commentator import cloud, cloud_leagues
from tests.test_cloud import FakeAPI, _pair_cli, base_cfg, mock_http, paired_cfg

L1, L2 = "abcdefghijklmnop", "qrstuvwxyzabcdef"   # (the cloud's league ids: 16 of a-z, 2-7)


class Leagues:
    """The cloud's league routes as roundlocker-cloud's league_setup.py, league_pack.py and
    league_seasons.py answer them (GET /api/sync, GET /api/setup/{id}, GET /api/devices/leagues/{id}/pack
    and .../seasons), on a FakeAPI."""

    def __init__(self, api):
        self.api, self.play, self.booth = api, True, True
        self.leagues = {}       # id -> {name, status, setups: {rev: doc}, gen, pack_rev}
        self.calls = []         # (path, If-None-Match)
        self.answers = {}       # path -> a scripted httpx.Response, once
        self.synced_rev = {}    # id -> the setup_revision sync says (else the newest)
        self.seasons = {}       # id -> its seasons part's {gen, seasons, trimmed} (none: generation 0)
        self.hint_hows = None   # the sync's `hint_hows` (None: an older server, without the field)
        api.hook = self

    def add(self, league, rev=1, gen=1, pack_rev=None, status="active"):
        self.leagues[league] = {"name": f"League {league[:3]}", "status": status,
                                "setups": {r: self.setup_doc(league, r) for r in range(1, rev + 1)},
                                "gen": gen, "pack_rev": rev if pack_rev is None else pack_rev}

    @staticmethod
    def setup_doc(league, rev):
        return {"league_name": f"League {league[:3]} r{rev}", "teams": [{"id": "tm_a", "name": "Aces"}],
                "schedule": []}

    def save(self, league, rebuild=True):
        """An admin saves the setup; with `rebuild`, the worker has built the pack from it too."""
        lg = self.leagues[league]
        rev = max(lg["setups"]) + 1
        lg["setups"][rev] = self.setup_doc(league, rev)
        if rebuild:
            lg["gen"], lg["pack_rev"] = lg["gen"] + 1, rev

    def pack(self, league):
        lg = self.leagues[league]
        out = {"v": 1, "league": league, "generation": lg["gen"], "revision": lg["pack_rev"],
               "built_at": "2026-11-28T00:00:00Z", "timezone": None, "season_start": None, "teams": ["tm_a"],
               "weeks": {"id": [], "week": [], "start": [], "end": [], "closed": [], "played": [],
                         "stroke_index": []},
               "handicaps": {}, "rounds": {"id": [], "week": [], "counted": [], "drive": []}, "trimmed": False}
        if self.booth:
            out |= {"ctp": {}, "longest_drive": None, "holes": {}}
        return out

    def etag(self, league):
        return f'"{self.leagues[league]["gen"]}.{"b" if self.booth else "n"}.abc123abc123"'

    def __call__(self, req):
        path = req.url.path
        if not (path == "/api/sync" or path.startswith(("/api/setup/", "/api/devices/leagues/"))):
            return None
        if req.headers.get("X-RoundLocker-Device") not in self.api.access:
            return httpx.Response(401, json={"error": "access_token_invalid", "action": "retry", "message": "no"})
        self.calls.append((path, req.headers.get("If-None-Match")))
        if path in self.answers:
            return self.answers.pop(path)
        if path == "/api/sync":
            return httpx.Response(200, json={"format": 1, "league_play": self.play, "settings_revision": 0, "leagues": [
                {"id": i, "name": lg["name"], "status": lg["status"],
                 "setup_revision": self.synced_rev.get(i, max(lg["setups"])),
                 "pack_generation": lg["gen"] if self.play else 0,
                 "seasons_generation": self.seasons[i]["gen"] if i in self.seasons and self.play and self.booth else 0}
                for i, lg in sorted(self.leagues.items())]}
                | ({"hint_hows": self.hint_hows} if self.hint_hows is not None else {}))
        if not self.play:
            return httpx.Response(403, json={"error": "not_in_plan", "action": "fix", "message": "no league play"})
        league = path.split("/")[3] if path.startswith("/api/setup/") else path.split("/")[4]
        if league not in self.leagues:
            return httpx.Response(404, json={"error": "not_found", "action": "fix", "message": "no such league"})
        lg = self.leagues[league]
        if path.endswith("/seasons"):
            return self.seasons_answer(league, req.headers.get("If-None-Match"))
        if path.startswith("/api/setup/"):
            rev = max(lg["setups"])
            return httpx.Response(200, json={"format": 1, "revision": rev, "setup": lg["setups"][rev],
                                             "updated_at": None})
        if not lg["gen"]:
            return httpx.Response(404, json={"error": "no_pack", "action": "retry", "message": "not built yet"})
        tag = self.etag(league)
        if req.headers.get("If-None-Match") == tag:
            return httpx.Response(304, headers={"ETag": tag})
        return httpx.Response(200, content=gzip.compress(json.dumps(self.pack(league)).encode()),
                              headers={"Content-Encoding": "gzip", "Content-Type": "application/json", "ETag": tag})

    def seasons_answer(self, league, etag):
        if not self.booth:
            return httpx.Response(403, json={"error": "not_in_plan", "action": "fix", "message": "no booth"})
        part = self.seasons.get(league)
        if part is None:
            return httpx.Response(404, json={"error": "no_seasons", "action": "retry", "message": "none yet"})
        tag = f'"{part["gen"]}"'
        if etag == tag:
            return httpx.Response(304, headers={"ETag": tag})
        body = {"v": 1, "league": league, "generation": part["gen"], "trimmed": part.get("trimmed", False),
                "seasons": part["seasons"]}
        return httpx.Response(200, content=gzip.compress(json.dumps(body).encode()),
                              headers={"Content-Encoding": "gzip", "Content-Type": "application/json", "ETag": tag})

    def fetched(self):
        """What was asked for beyond the sync, and the calls forgotten."""
        out = [(p, inm) for p, inm in self.calls if p != "/api/sync"]
        self.calls.clear()
        return out


@pytest.fixture
def api(monkeypatch):
    fake = FakeAPI()
    mock_http(monkeypatch, fake)
    return fake


@pytest.fixture
def paired_up(tmp_path, api):
    """A paired PC's profile (as the booth has it), with the cloud's league routes."""
    cfg = paired_cfg(tmp_path, api)
    prof = cloud.locate()
    return prof, Leagues(api), cfg


def _cl(prof):
    return cloud.Cloud(cloud.store(), expect=prof.bound)


def _sync(prof, asked=None, now=time.time):
    return cloud_leagues.sync(_cl(prof), prof.logs, asked, now)


def _pairs(prof, now=None):
    return {k: (s["revision"], p["revision"], p["generation"])
            for k, (s, p) in cloud_leagues.kept(prof.logs, prof.bound, now).items()}


def _folder(prof):
    return cloud_leagues.folder_for(prof.logs)


SETUP1, PACK1 = f"/api/setup/{L1}", f"/api/devices/leagues/{L1}/pack"


# ---- only what moved -------------------------------------------------------------------------------

def test_a_sync_fetches_each_leagues_setup_and_pack_and_after_that_only_what_moved(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.add(L2, rev=2, gen=5)
    asked = set()
    done = _sync(prof, asked)
    assert sorted(done.setups) == [L1, L2] and sorted(done.packs) == [L1, L2] and done.pairs == 2
    assert _pairs(prof) == {L1: (1, 1, 1), L2: (2, 2, 5)}
    assert sorted(lg.fetched()) == sorted([(SETUP1, None), (PACK1, None), (f"/api/setup/{L2}", None),
                                           (f"/api/devices/leagues/{L2}/pack", None)])
    kept = json.loads((_folder(prof) / "setups.json").read_text())
    assert kept["bound"] == list(prof.bound) and kept["leagues"][L1]["setup"]["league_name"] == "League abc r1"
    assert json.loads((_folder(prof) / f"{L1}.pack.json").read_text())["revision"] == 1

    _sync(prof, asked)   # (nothing moved, in the same run: only the sync)
    assert lg.fetched() == []
    _sync(prof)          # (a new run: each pack once, with its ETag; a 304)
    assert sorted(lg.fetched()) == sorted([(PACK1, '"1.b.abc123abc123"'),
                                           (f"/api/devices/leagues/{L2}/pack", '"5.b.abc123abc123"')])
    assert _pairs(prof) == {L1: (1, 1, 1), L2: (2, 2, 5)}

    asked = set()
    _sync(prof, asked)
    lg.fetched()
    lg.leagues[L1]["gen"] += 1            # (a round counted: the pack moved, the setup didn't)
    _sync(prof, asked)
    assert lg.fetched() == [(PACK1, '"1.b.abc123abc123"')]
    assert _pairs(prof)[L1] == (1, 1, 2)


def test_the_hint_hows_the_server_takes_are_kept_from_its_last_sync_that_went_through(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    assert cloud_leagues.hint_hows(prof.logs, prof.bound) == {"auto", "asked"}   # (nothing kept)
    _sync(prof)                                     # (an older server: no field)
    assert cloud_leagues.hint_hows(prof.logs, prof.bound) == {"auto", "asked"}
    lg.hint_hows = ["auto", "asked", "unanswered", 7]
    _sync(prof)
    assert cloud_leagues.hint_hows(prof.logs, prof.bound) == {"auto", "asked", "unanswered"}
    lg.leagues[L1]["gen"] += 1
    lg.answers[PACK1] = httpx.Response(500, json={"detail": "boom"})
    _sync(prof)                                     # (a league's failed call: the sync's word stands)
    assert cloud_leagues.hint_hows(prof.logs, prof.bound) == {"auto", "asked", "unanswered"}
    lg.answers["/api/sync"] = httpx.Response(503, json={"detail": "down"})
    with pytest.raises(cloud.CloudError):
        _sync(prof)                                 # (no answer: the last word kept)
    assert cloud_leagues.hint_hows(prof.logs, prof.bound) == {"auto", "asked", "unanswered"}
    assert cloud_leagues.hint_hows(prof.logs, ["elsewhere", "t", "d"]) == {"auto", "asked"}   # (another pairing's)
    lg.hint_hows = None                             # (rolled back)
    _sync(prof)
    assert cloud_leagues.hint_hows(prof.logs, prof.bound) == {"auto", "asked"}


def test_an_account_that_gains_the_booth_gets_the_packs_other_shape_at_the_next_run(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.booth = False
    _sync(prof)
    assert "ctp" not in cloud_leagues.kept(prof.logs, prof.bound)[L1][1]
    lg.booth = True   # (the generation hasn't moved; the ETag has)
    _sync(prof)
    assert "ctp" in cloud_leagues.kept(prof.logs, prof.bound)[L1][1]


# ---- the pair rule -------------------------------------------------------------------------------

def test_a_new_setup_waits_beside_the_old_pair_until_a_pack_built_from_it_is_here(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    asked = set()
    _sync(prof, asked)
    lg.save(L1, rebuild=False)   # (the worker hasn't run yet)
    _sync(prof, asked)
    assert lg.fetched()[-1] == (SETUP1, None)
    assert _pairs(prof) == {L1: (1, 1, 1)}   # (the old pair stands)
    entry = json.loads((_folder(prof) / "setups.json").read_text())["leagues"][L1]
    assert entry["revision"] == 1 and entry["next"]["revision"] == 2
    lg.leagues[L1]["gen"] += 1   # (an upload's rebuild, still from revision 1)
    _sync(prof, asked)
    assert _pairs(prof) == {L1: (1, 1, 2)}
    lg.leagues[L1]["gen"], lg.leagues[L1]["pack_rev"] = 3, 2   # (now from revision 2: the two swap)
    _sync(prof, asked)
    assert _pairs(prof) == {L1: (2, 2, 3)}
    entry = json.loads((_folder(prof) / "setups.json").read_text())["leagues"][L1]
    assert entry["revision"] == 2 and "next" not in entry and entry["setup"]["league_name"] == "League abc r2"


def test_a_pack_newer_than_any_setup_kept_makes_the_pc_fetch_the_setup_first(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    asked = set()
    _sync(prof, asked)
    lg.fetched()
    lg.save(L1)   # (saved and rebuilt between the sync and the pack's call)
    lg.synced_rev[L1] = 1
    _sync(prof, asked)
    assert lg.fetched() == [(PACK1, '"1.b.abc123abc123"'), (SETUP1, None)]
    assert _pairs(prof) == {L1: (2, 2, 2)}


def test_a_pack_that_matches_no_setup_kept_is_dropped_and_the_old_pair_stands(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    asked = set()
    _sync(prof, asked)
    lg.leagues[L1]["gen"], lg.leagues[L1]["pack_rev"] = 2, 3   # (the setup route still says revision 1)
    _sync(prof, asked)
    assert _pairs(prof) == {L1: (1, 1, 1)}
    lg.fetched()
    _sync(prof, asked)   # (its ETag wasn't kept: asked for again)
    assert lg.fetched()[0] == (PACK1, '"1.b.abc123abc123"')


def test_a_first_setup_with_no_pack_yet_is_kept_but_isnt_a_pair(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1, gen=0)
    _sync(prof)
    assert lg.fetched() == [(SETUP1, None)] and _pairs(prof) == {}
    lg.leagues[L1]["gen"] = 1
    _sync(prof)
    assert _pairs(prof) == {L1: (1, 1, 1)}


# ---- forgotten, or kept ----------------------------------------------------------------------------

@pytest.mark.parametrize("route", [SETUP1, PACK1])
@pytest.mark.parametrize("status,error", [(403, "not_in_plan"), (404, "not_found")])
def test_a_403_or_a_404_not_found_drops_that_leagues_copies(paired_up, route, status, error):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.add(L2)
    _sync(prof)
    if route == SETUP1:
        lg.save(L1)
    else:
        lg.leagues[L1]["gen"] += 1
    lg.answers[route] = httpx.Response(status, json={"error": error, "action": "fix", "message": "no"})
    done = _sync(prof, set())
    assert done.dropped == [L1] and set(_pairs(prof)) == {L2}
    assert not (_folder(prof) / f"{L1}.pack.json").exists()
    assert L1 not in json.loads((_folder(prof) / "setups.json").read_text())["leagues"]


@pytest.mark.parametrize("answer", [
    httpx.Response(404, json={"error": "no_pack", "action": "retry", "message": "not built yet"}),
    httpx.Response(404, text="<html>a proxy's page</html>"),
    httpx.Response(403, text="<html>a firewall's page</html>"),
    httpx.Response(403, json={"error": "forbidden", "message": "not the API's"}),
    httpx.Response(500, json={"detail": "boom"}),
    httpx.Response(200, json={"v": 2, "league": L1}),   # (a pack of a format this PC doesn't read)
    httpx.Response(200, text="not json"),
])
def test_a_failed_pack_call_keeps_the_last_good_pair(paired_up, answer, caplog):
    prof, lg, _ = paired_up
    lg.add(L1)
    asked = set()
    _sync(prof, asked)
    before = (_folder(prof) / f"{L1}.pack.json").read_bytes()
    lg.leagues[L1]["gen"] += 1
    lg.answers[PACK1] = answer
    with caplog.at_level(logging.WARNING, logger="commentator.cloud_leagues"):
        done = _sync(prof, asked)
    assert done.failed == [L1] and done.dropped == []
    assert _pairs(prof) == {L1: (1, 1, 1)} and (_folder(prof) / f"{L1}.pack.json").read_bytes() == before
    _sync(prof, asked)   # (and it's asked for again)
    assert _pairs(prof) == {L1: (1, 1, 2)}


def test_offline_or_refused_the_sync_keeps_everything(paired_up, monkeypatch):
    prof, lg, _ = paired_up
    lg.add(L1)
    _sync(prof)
    lg.answers["/api/sync"] = httpx.Response(503, json={"detail": "down"})
    with pytest.raises(cloud.CloudError):
        _sync(prof)
    lg.leagues[L1]["gen"] += 1

    def offline(req):
        raise httpx.ConnectError("offline")
    real = lg.__call__
    lg.api.hook = lambda req: offline(req) if req.url.path == PACK1 else real(req)
    with pytest.raises(cloud.Unreachable):
        _sync(prof, set())
    assert _pairs(prof) == {L1: (1, 1, 1)}


def test_a_league_gone_from_sync_or_not_active_or_no_league_play_is_forgotten(paired_up):
    prof, lg, _ = paired_up
    for league in (L1, L2):
        lg.add(league)
    _sync(prof)
    del lg.leagues[L2]
    assert _sync(prof).dropped == [L2] and set(_pairs(prof)) == {L1}
    lg.leagues[L1]["status"] = "suspended"
    assert _sync(prof).dropped == [L1] and _pairs(prof) == {}
    lg.leagues[L1]["status"] = "active"
    _sync(prof)
    assert set(_pairs(prof)) == {L1}
    lg.play = False
    assert _sync(prof).dropped == [L1] and _pairs(prof) == {}
    assert [p.name for p in _folder(prof).iterdir()] == ["setups.json"]


def _slow(wait="120"):
    return httpx.Response(429, headers={"Retry-After": wait},
                          json={"error": "rate_limited", "action": "retry", "message": "slow"})


def test_a_packs_429_holds_that_leagues_pack_and_the_others_go_on(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.add(L2)
    asked = set()
    _sync(prof, asked)
    lg.fetched()
    for league in (L1, L2):
        lg.leagues[league]["gen"] += 1
    lg.answers[PACK1] = _slow()
    holds = {}
    done = cloud_leagues.sync(_cl(prof), prof.logs, asked, holds=holds)
    assert done.held == {L1: 120} and done.failed == [] and set(holds) == {L1}
    assert _pairs(prof) == {L1: (1, 1, 1), L2: (1, 1, 2)}   # (L1's kept; L2's went on)
    lg.fetched()
    cloud_leagues.sync(_cl(prof), prof.logs, asked, holds=holds)   # (its wait isn't over: not asked)
    assert lg.fetched() == []
    holds[L1] = 0.0
    cloud_leagues.sync(_cl(prof), prof.logs, asked, holds=holds)
    assert _pairs(prof)[L1] == (1, 1, 2)


def test_a_429_from_the_sync_itself_raises_throttled_with_its_wait_and_keeps_everything(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    _sync(prof)
    lg.answers["/api/sync"] = _slow()
    with pytest.raises(cloud_leagues.Throttled) as e:
        _sync(prof, set())
    assert e.value.wait == 120 and _pairs(prof) == {L1: (1, 1, 1)}


def test_a_setups_429_is_a_failed_call_for_that_league(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    _sync(prof)
    lg.save(L1)
    lg.answers[SETUP1] = _slow()
    done = _sync(prof, set())
    assert done.failed == [L1] and _pairs(prof) == {L1: (1, 1, 1)}


def test_copies_not_known_current_for_30_days_age_out(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.add(L2)
    t0 = time.time()
    _sync(prof, now=lambda: t0)
    later = t0 + cloud_leagues.AGE_DAYS * 86400 + 60
    assert _pairs(prof, now=later) == {}   # (a reader never takes an aged pair)
    assert set(_pairs(prof, now=later - 120)) == {L1, L2}
    lg.answers["/api/sync"] = httpx.Response(503, json={"detail": "down"})
    with pytest.raises(cloud.CloudError):   # (offline that long: dropped even though the call fails)
        _sync(prof, now=lambda: later)
    assert not any(_folder(prof).glob("*.pack.json"))
    assert json.loads((_folder(prof) / "setups.json").read_text())["leagues"] == {}
    # (a sync that confirms a league current keeps it from ageing: the generation unchanged counts)
    _sync(prof, now=lambda: later)
    _sync(prof, set(lg.leagues), now=lambda: later + 20 * 86400)
    assert set(_pairs(prof, now=later + 40 * 86400)) == {L1, L2}


def test_another_pairings_kept_leagues_are_never_read_and_are_replaced(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    _sync(prof)
    other = list(prof.bound)
    other[1] = "another-tenant"
    assert cloud_leagues.kept(prof.logs, other) == {}
    path = _folder(prof) / "setups.json"
    doc = json.loads(path.read_text())
    path.write_text(json.dumps(doc | {"bound": other}))
    assert _pairs(prof) == {}
    lg.fetched()
    _sync(prof)
    assert lg.fetched()[0] == (SETUP1, None) and set(_pairs(prof)) == {L1}


# ---- the files -------------------------------------------------------------------------------------

def test_files_are_written_whole_or_not_at_all(paired_up, monkeypatch):
    prof, lg, _ = paired_up
    lg.add(L1)
    _sync(prof)
    path = _folder(prof) / f"{L1}.pack.json"
    before = path.read_bytes()

    def torn(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(cloud_leagues.os, "replace", torn)
    lg.leagues[L1]["gen"] += 1
    with pytest.raises(OSError):
        cloud_leagues._write(path, lg.pack(L1))
    assert path.read_bytes() == before and sorted(p.name for p in _folder(prof).iterdir()) == [
        f"{L1}.pack.json", "setups.json"]
    with pytest.raises(OSError):   # (the pack's write fails within a sync: the old pair is read)
        _sync(prof, set())
    monkeypatch.undo()
    assert _pairs(prof) == {L1: (1, 1, 1)}


def test_a_reader_finds_the_pair_by_the_packs_revision_between_the_two_writes(paired_up, monkeypatch):
    """A crash after the new pack is on the disk and before the setups that pair it: the pack's
    revision is the setup kept as `next`, so a reader takes that pair."""
    prof, lg, _ = paired_up
    lg.add(L1)
    asked = set()
    _sync(prof, asked)
    lg.save(L1, rebuild=False)
    _sync(prof, asked)
    lg.leagues[L1]["gen"], lg.leagues[L1]["pack_rev"] = 2, 2
    real = cloud_leagues._save
    calls = []

    def crash(folder, bound, leagues, *hows):
        calls.append(1)
        raise OSError("power cut")
    monkeypatch.setattr(cloud_leagues, "_save", crash)
    with pytest.raises(OSError):
        _sync(prof, asked)
    monkeypatch.setattr(cloud_leagues, "_save", real)
    assert _pairs(prof) == {L1: (2, 2, 2)}


def test_one_sync_at_a_time_across_processes(paired_up, monkeypatch):
    from commentator.locks import file_lock

    prof, lg, _ = paired_up
    lg.add(L1)
    monkeypatch.setattr(cloud_leagues, "LOCK_S", 0.1)
    with file_lock(cloud_leagues.lock_path(_folder(prof)), 1):
        with pytest.raises(TimeoutError):
            _sync(prof)
    assert lg.calls == []


# ---- unpair ----------------------------------------------------------------------------------------

def test_unpair_deletes_the_kept_leagues(api, monkeypatch, capsys):
    prof = _pair_cli(api, monkeypatch)
    lg = Leagues(api)
    lg.add(L1)
    cloud.main(["sync"])
    assert "1 setup(s) and 1 pack(s) fetched, 0 forgotten; 1 ready" in capsys.readouterr().out
    assert (_folder(prof) / "setups.json").is_file()
    cloud.main(["unpair"])
    assert cloud.locate() is None and prof.home.is_dir()
    assert not _folder(prof).exists()   # (the lock beside it stays: another process may wait on it)


def test_a_forced_unpair_of_a_refused_pairing_deletes_them_too(api, monkeypatch, capsys):
    prof = _pair_cli(api, monkeypatch)
    lg = Leagues(api)
    lg.add(L1)
    cloud.main(["sync"])
    api.revoked = True
    cloud.main(["unpair", "--force"])
    assert cloud.locate() is None and not _folder(prof).exists()


# ---- the booth's syncs -----------------------------------------------------------------------------

async def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end
        await asyncio.sleep(0.01)


def _syncs(prof, monkeypatch, **consts):
    for k, v in {"GAP_S": 0.0, "DEBOUNCE_S": 0.05, "AFTER_UPLOAD_S": 0.1, **consts}.items():
        monkeypatch.setattr(cloud_leagues, k, v)
    return cloud_leagues.Syncs(prof.logs, lambda: _cl(prof))


async def test_the_booth_syncs_at_start_and_after_an_upload_and_again_once_the_worker_has_run(paired_up, monkeypatch):
    prof, lg, cfg = paired_up
    lg.add(L1)
    monkeypatch.setattr(cloud, "startup", prof)
    # (long enough that the second bump below lands before the follow-up sync, even on a slow runner)
    for k, v in {"GAP_S": 0.0, "AFTER_UPLOAD_S": 1.0}.items():
        monkeypatch.setattr(cloud_leagues, k, v)
    syncs = cloud_leagues.start(cfg)
    await _until(lambda: _pairs(prof) == {L1: (1, 1, 1)})
    await _until(lambda: syncs.task.done())   # (a want while a sync is under way stands down)
    lg.fetched()
    lg.leagues[L1]["gen"] += 1   # (the worker's run, after the upload)
    syncs.uploaded()
    await _until(lambda: _pairs(prof) == {L1: (1, 1, 2)})
    lg.leagues[L1]["gen"] += 1
    await _until(lambda: _pairs(prof) == {L1: (1, 1, 3)})   # (AFTER_UPLOAD_S later)
    assert [p for p, _ in lg.fetched()] == [PACK1, PACK1]


async def test_the_booth_syncs_at_most_once_a_minute_and_a_want_sooner_waits_for_it(paired_up, monkeypatch):
    prof, lg, _ = paired_up
    lg.add(L1)
    syncs = _syncs(prof, monkeypatch, GAP_S=0.4)
    syncs.want("start")
    await _until(lambda: len(lg.calls) >= 1)
    await _until(lambda: syncs.task.done())
    t = syncs.last   # (the gap runs from the first sync's start; it can take a while on a slow runner)
    for _ in range(5):
        syncs.want("course list")
    await _until(lambda: len([c for c in lg.calls if c[0] == "/api/sync"]) == 2)
    assert time.monotonic() - t >= 0.35   # (GAP_S, less Windows' coarse clock)
    await asyncio.sleep(0.5)
    assert len([c for c in lg.calls if c[0] == "/api/sync"]) == 2   # (never on a timer)


def _syncs_made(lg):
    return len([c for c in lg.calls if c[0] == "/api/sync"])


async def test_the_setup_screens_sync_waits_for_the_names_to_stand(paired_up, monkeypatch):
    prof, lg, _ = paired_up
    lg.add(L1)
    syncs = _syncs(prof, monkeypatch, DEBOUNCE_S=0.2)
    for names in (("Ann",), ("Ann", "Bo"), ("Ann", "Bob"), ("Ann", "Bob", "Cy")):   # (other names: the wait starts again)
        syncs.want("setup screen", 0.2, names)
        await asyncio.sleep(0.05)
    assert lg.calls == []
    await _until(lambda: syncs.task.done())
    assert _syncs_made(lg) == 1
    await syncs.ready()   # (none under way: at once)


async def test_the_same_names_read_every_poll_sync_once(paired_up, monkeypatch):
    """The setup watch reads the PLAYERS tab every 0.3 s, quicker than the debounce: the same names
    again don't start its wait again (else it would never end), nor ask again after it."""
    prof, lg, _ = paired_up
    lg.add(L1)
    syncs = _syncs(prof, monkeypatch, DEBOUNCE_S=0.5)
    end = time.monotonic() + 1.5
    while time.monotonic() < end:
        syncs.want("setup screen", 0.5, ("Ann", "Bo"))
        await asyncio.sleep(0.15)
    assert _syncs_made(lg) == 1   # (while the names were still being read)
    await asyncio.sleep(0.7)
    assert _syncs_made(lg) == 1


async def test_an_upload_during_the_setup_screens_wait_syncs_at_once(paired_up, monkeypatch):
    prof, lg, _ = paired_up
    lg.add(L1)
    syncs = _syncs(prof, monkeypatch, DEBOUNCE_S=5.0)
    syncs.want("setup screen", 5.0, ("Ann",))
    await asyncio.sleep(0.05)
    syncs.uploaded()   # (a plain want takes the waiting debounced one's place)
    await _until(lambda: _syncs_made(lg) == 1, timeout=2.0)
    syncs.want("course list")
    await _until(lambda: syncs.task.done())   # (and the course list's, likewise)


async def test_a_429_holds_the_booths_syncs_and_offline_is_said_once(paired_up, monkeypatch, caplog):
    prof, lg, _ = paired_up
    lg.add(L1)
    syncs = _syncs(prof, monkeypatch)
    lg.answers[PACK1] = _slow("600")
    with caplog.at_level(logging.WARNING, logger="commentator.cloud_leagues"):
        syncs.want("start")
        await _until(lambda: syncs.task.done())
        assert syncs.holds[L1] > time.monotonic() + 500 and syncs.hold == 0.0   # (that league's pack only)
        lg.answers["/api/sync"] = _slow("600")
        syncs.want("course list")
        await _until(lambda: syncs.task.done())
        assert syncs.hold > time.monotonic() + 500   # (the sync's own: every sync waits)
        syncs.hold = 0.0

        def offline(req):
            raise httpx.ConnectError("offline")
        lg.api.hook = offline
        for _ in range(3):
            syncs.want("course list")
            await _until(lambda: syncs.task.done())
    said = [r.getMessage() for r in caplog.records]
    assert len([m for m in said if "pack allowance" in m]) == 1 and len([m for m in said if "league allowance" in m]) == 1
    assert len([m for m in said if "not brought up to date" in m and "offline" in m]) == 1


async def test_a_changed_pairing_stops_the_booths_syncs(paired_up, monkeypatch):
    prof, lg, _ = paired_up
    lg.add(L1)
    syncs = _syncs(prof, monkeypatch)

    def changed():
        raise cloud.PairingChanged("another pairing")
    syncs.cloud = changed
    syncs.want("start")
    await _until(lambda: syncs.task.done())
    assert syncs.stopped
    syncs.want("course list")
    assert syncs.task.done() and lg.calls == []


async def test_the_engines_hooks_reach_the_syncs(tmp_path, paired_up, monkeypatch):
    from tests.test_round import _engine

    prof, lg, cfg = paired_up
    lg.add(L1)
    e = _engine(tmp_path / "e")
    e._league_syncs = _syncs(prof, monkeypatch)
    e._sync_leagues("setup screen", ["Ann"])
    assert e._league_syncs.task is not None and e._league_syncs.task.debounced and e._league_syncs.key == ("Ann",)
    await _until(lambda: _pairs(prof) == {L1: (1, 1, 1)})
    await _until(lambda: e._league_syncs.task.done())   # (a want while a sync is under way stands down)
    lg.leagues[L1]["gen"] += 1
    e._leagues_after_upload()
    await _until(lambda: _pairs(prof) == {L1: (1, 1, 2)})


# ---- self-hosted, replaying, refused: nothing ------------------------------------------------------

def test_self_hosted_or_replaying_nothing_runs_no_file_is_made_and_the_module_isnt_imported(tmp_path, api, monkeypatch):
    import builtins
    from tests.test_round import _engine

    # Watched at the import statement, from this thread only: a sync another test left running may
    # import the module meanwhile.
    me, imported, real = threading.get_ident(), [], builtins.__import__

    def watch(name, globals=None, locals=None, fromlist=(), level=0):
        if threading.get_ident() == me and (name.endswith("cloud_leagues") or "cloud_leagues" in (fromlist or ())):
            imported.append(name)
        return real(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", watch)
    e = _engine(tmp_path / "self")   # (cloud.startup None: self-hosted)
    e._start_cloud_leagues()
    e._sync_leagues("course list")
    e._sync_leagues("setup screen", ["Ann"])
    e._leagues_after_upload()
    assert e._league_syncs is None and imported == []
    assert not any(p.name == cloud_leagues.FOLDER for p in (tmp_path / "self").rglob("*"))

    cfg = paired_cfg(tmp_path / "paired", api)
    prof = cloud.locate()
    monkeypatch.setattr(cloud, "startup", prof)
    e = _engine(tmp_path / "replay")
    e.cfg.source.type = "replay"
    e._start_cloud_leagues()
    assert e._league_syncs is None and imported == []
    cfg.source.type = "replay"
    assert cloud_leagues.start(cfg) is None
    assert not _folder(prof).exists() and all(c[2] != "/api/sync" for c in api.calls)


def test_a_pairing_the_api_no_longer_accepts_syncs_nothing(tmp_path, api, monkeypatch):
    from commentator.config import load_config

    paired_cfg(tmp_path, api)
    store = cloud.store()
    store.write(store.read() | {"refused": 1.0})
    prof = cloud.locate()
    monkeypatch.setattr(cloud, "startup", prof)
    assert cloud_leagues.start(cloud.booth_config(load_config(prof.config), prof)) is None
    assert not _folder(prof).exists()


def test_an_unpaired_booths_upload_loop_has_no_league_hook(tmp_path):
    from commentator import cloud_booth

    assert cloud_booth.start(base_cfg(tmp_path), on_sent=lambda: pytest.fail("called")) is None


def test_the_upload_loop_calls_its_hook_after_a_try_that_sent_rounds(tmp_path, api, monkeypatch):
    from commentator import cloud_booth, cloud_rounds
    from commentator.store import Store
    from tests.test_cloud_booth import _round

    monkeypatch.setattr(cloud_booth, "DRAIN_S", 0.01)
    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    u = _round(s, 1)
    hooked = []

    async def go():
        task = cloud_booth.start(cfg, cloud.locate(), on_sent=lambda: hooked.append(set(api.rounds)))
        await _until(lambda: hooked)
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert hooked == [{u}]   # (once: the tries after sent nothing)


def test_kept_files_on_disk_are_only_the_profiles(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    _sync(prof)
    assert _folder(prof) == prof.home / "logs" / "leagues"
    assert {p.name for p in _folder(prof).iterdir()} == {"setups.json", f"{L1}.pack.json"}
    assert not any(p.suffix == ".tmp" for p in _folder(prof).iterdir())
    assert os.path.isfile(cloud_leagues.lock_path(_folder(prof)))


# ---- from review --------------------------------------------------------------------------------------

def test_a_pair_written_before_a_crash_survives_the_next_setup_move(paired_up, monkeypatch):
    """Killed after the new pack is on the disk and before the setups that pair it; then the setup
    moves again: the pair on the disk (`next` and the pack) is put right first, never lost."""
    prof, lg, _ = paired_up
    lg.add(L1)
    asked = set()
    _sync(prof, asked)
    lg.save(L1, rebuild=False)
    _sync(prof, asked)
    lg.leagues[L1]["gen"], lg.leagues[L1]["pack_rev"] = 2, 2

    def crash(folder, bound, leagues, *hows):
        raise OSError("power cut")
    real = cloud_leagues._save
    monkeypatch.setattr(cloud_leagues, "_save", crash)
    with pytest.raises(OSError):
        _sync(prof, asked)
    monkeypatch.setattr(cloud_leagues, "_save", real)
    lg.save(L1, rebuild=False)   # (revision 3, its pack not built yet)
    _sync(prof, asked)
    assert _pairs(prof) == {L1: (2, 2, 2)}
    entry = json.loads((_folder(prof) / "setups.json").read_text())["leagues"][L1]
    assert (entry["revision"], entry["next"]["revision"], entry["generation"]) == (2, 3, 2)
    lg.leagues[L1]["gen"], lg.leagues[L1]["pack_rev"] = 3, 3
    _sync(prof, asked)
    assert _pairs(prof) == {L1: (3, 3, 3)}


def test_a_setups_file_that_cant_be_read_stops_the_sync_and_keeps_every_pack(paired_up, monkeypatch):
    prof, lg, _ = paired_up
    lg.add(L1)
    lg.add(L2)
    _sync(prof)
    before = {p.name: p.read_bytes() for p in _folder(prof).iterdir()}
    real = cloud_leagues.Path.read_text

    def held(self, *a, **kw):
        if self.name == cloud_leagues.SETUPS:
            raise PermissionError("held open by another program")
        return real(self, *a, **kw)
    monkeypatch.setattr(cloud_leagues.Path, "read_text", held)
    lg.calls.clear()
    with pytest.raises(OSError):
        _sync(prof, set())
    monkeypatch.undo()
    # (only the sync itself was asked, for the booth settings: cloud_settings)
    assert {p.name: p.read_bytes() for p in _folder(prof).iterdir()} == before
    assert [c[0] for c in lg.calls] == ["/api/sync"]
    assert set(_pairs(prof)) == {L1, L2}


def test_a_new_leagues_failed_first_setup_keeps_nothing_and_isnt_forgotten_each_run(paired_up):
    prof, lg, _ = paired_up
    lg.add(L1)
    _sync(prof)
    lg.add(L2)
    for _ in range(2):
        lg.answers[f"/api/setup/{L2}"] = httpx.Response(500, json={"detail": "boom"})
        done = _sync(prof, set())
        assert done.failed == [L2] and done.dropped == []
        assert set(json.loads((_folder(prof) / "setups.json").read_text())["leagues"]) == {L1}
    _sync(prof)
    assert set(_pairs(prof)) == {L1, L2}


def test_unpair_says_so_when_the_kept_leagues_cant_all_be_deleted(api, monkeypatch, capsys):
    prof = _pair_cli(api, monkeypatch)
    Leagues(api).add(L1)
    cloud.main(["sync"])
    monkeypatch.setattr(cloud_leagues.shutil, "rmtree", lambda *a, **kw: None)
    with pytest.raises(OSError, match="still there"):
        cloud_leagues.forget(prof.logs)
    cloud.main(["unpair"])
    out = capsys.readouterr().out
    assert "couldn't be deleted" in out and "delete that folder by hand" in out and cloud.locate() is None


def test_cloud_sync_says_when_the_kept_leagues_cant_be_written(api, monkeypatch):
    _pair_cli(api, monkeypatch)
    Leagues(api).add(L1)

    def full(path, doc):
        raise OSError("disk full")
    monkeypatch.setattr(cloud_leagues, "_write", full)
    with pytest.raises(SystemExit, match="couldn't be read or written: disk full"):
        cloud.main(["sync"])
