import shutil
import sqlite3
import time

import httpx
import pytest

from commentator import cloud, cloud_rounds
from commentator.store import Store
from tests.test_cloud import API, FakeAPI, mock_http, paired_cfg
from tests.test_round_record import _hit, _said



@pytest.fixture
def api(monkeypatch):
    fake = FakeAPI()
    mock_http(monkeypatch, fake)
    return fake


def _booth(tmp_path, api):
    """A paired booth's config, its season file (in the pairing's folder) and its Cloud."""
    cfg = paired_cfg(tmp_path, api)
    cl = cloud.Cloud(cloud.store(), clock=lambda: api.now, sleep=lambda s: None)
    return cfg, Store(cfg.db_path), cl


def _round(s, start, players=("Ann",)):
    u = s.begin_round(f"r{start}", course="Pebble", players={p: None for p in players})
    for i, p in enumerate(players):
        _hit(s, p, start + i)
    s.end_round(u, complete=True)
    return u


def _drain(cl, cfg, **kw):
    """One look by a run that waits for nothing (no ceiling): every finished round goes."""
    return cloud_rounds.drain(cl, cfg.db_path, **({"settle": 0} | kw))


def _upload(cfg, u):
    db = cloud_rounds.connect(cfg.db_path)
    try:
        return dict(db.execute("SELECT * FROM cloud_uploads WHERE uuid = ?", (u,)).fetchone())
    finally:
        db.close()


def _run(monkeypatch, at=1000.0):
    """One run of the uploader, and its clock (elapsed seconds), moved by hand."""
    clock = [at]
    monkeypatch.setattr(cloud_rounds, "_monotonic", lambda: clock[0])
    return cloud_rounds.Pace(), clock


def _counts(cfg, **kw):
    """status(): the kinds that aren't 0."""
    return {k: n for k, n in cloud_rounds.status(cfg.db_path, **kw).items() if n}


def _change(s, u):
    """An edit to a record after it went up (its change counter moves on)."""
    s.db.execute("UPDATE round_records SET ended_at = ended_at + 1, gen = gen + 1 WHERE uuid = ?", (u,))
    s.db.commit()


def test_a_settled_round_goes_up_with_no_league_and_stays_on_disk(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1, ("Ann", "Bo"))
    _said(s, None, "and that's the round")
    open_ = s.begin_round("r2", course="Pebble", players={"Ann": None})   # still being played
    assert cloud_rounds.drain(cl, cfg.db_path).sent == []                # not settled yet
    out = _drain(cl, cfg)
    assert out.sent == [u] and [p[:2] for p in api.puts] == [(u, 1)]
    b = api.puts[0][2]
    assert b["round"]["id"] == u and b["round"]["state"] == "finished"
    assert b["round"]["league_id"] is None and b["round"]["league"] is None   # the cloud decides
    assert {sl["name"] for sl in b["slots"]} == {"Ann", "Bo"} and len(b["shots"]) == 2
    assert s.db.execute("SELECT COUNT(*) FROM shots WHERE record_uuid = ?", (u,)).fetchone()[0] == 2
    assert open_ not in api.rounds and _drain(cl, cfg).sent == []        # sent once
    assert _counts(cfg) == {"sent": 1, "in_progress": 1}


def test_a_round_is_sent_once_and_never_again_whatever_changes_here_afterwards(tmp_path, api):
    """Once the cloud has a round it's the cloud's: a repair at startup, late data, a round GSPro takes
    up again, nothing that changes on this PC afterwards is sent, and it isn't counted as waiting."""
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    assert _drain(cl, cfg).sent == [u]
    _change(s, u)
    _hit(s, "Ann", 500)   # (another shot lands in it)
    s.db.execute("UPDATE round_records SET state = 'in_progress', ended_at = NULL WHERE uuid = ?", (u,))
    s.db.commit()
    out = _drain(cl, cfg)
    assert out.sent == [] and out.waiting == 0 and len(api.puts) == 1
    assert _counts(cfg) == {"sent": 1} and cloud_rounds.behind(cfg.db_path) == 0
    assert cloud_rounds.outstanding(cfg.db_path) == []


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text="<html>ok</html>", headers={"content-type": "text/html"}),   # a proxy's page
    httpx.Response(200, json=["stored"]),
    httpx.Response(200, json={"status": "stored"}),                                         # stored is a 201
    httpx.Response(201, json={"status": "duplicate"}),                                      # duplicate is a 200
    httpx.Response(200, json={"status": "fine"}),
    httpx.Response(201, json={}),
    httpx.Response(502, text="bad gateway"),
])
def test_only_the_clouds_own_word_that_it_has_the_round_counts_as_sent(tmp_path, api, answer):
    cfg, s, cl = _booth(tmp_path, api)
    u, after = _round(s, 1), _round(s, 100)
    api.answers = [answer]
    out = _drain(cl, cfg)
    # Not an answer the API wrote: nothing more is tried this time (the next round would get the same).
    assert out.sent == [] and out.waiting == 1 and len(api.puts) == 1 and _counts(cfg) == {"never": 2}
    assert _upload(cfg, u)["tries"] == 1 and _upload(cfg, u)["error"]
    assert _drain(cl, cfg).sent == [u, after]


def test_after_a_crash_before_the_answer_was_noted_the_round_is_sent_again_and_the_cloud_says_it_has_it(tmp_path, api):
    """The cloud stored it and this PC never heard. Sent again as it is, it's a `duplicate`; changed
    here meanwhile, it's `round_final` (the cloud keeps what it first got): done either way."""
    cfg, s, cl = _booth(tmp_path, api)
    same, changed = _round(s, 1), _round(s, 100)
    api.answers = [httpx.Response(502)]
    _drain(cl, cfg)
    api.answers = [httpx.Response(200, json={"status": "duplicate"}),
                   httpx.Response(409, json={"error": "round_final", "action": "fix", "sha256": "0" * 64})]
    assert _drain(cl, cfg).sent == [same, changed]
    assert _upload(cfg, same)["revision"] == _upload(cfg, changed)["revision"] == 1
    assert _drain(cl, cfg).sent == [] and len(api.puts) == 3 and cloud_rounds.behind(cfg.db_path) == 0


def test_a_round_the_cloud_already_has_otherwise_is_done_here_not_a_problem(tmp_path, api):
    """`round_final`: the cloud has the round from an earlier build of its body (a queue lost and built
    again, say). A round is sent once, so there's nothing more to send: not waiting, not red."""
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    api.rounds[u] = b'{"an": "earlier build"}'
    out = _drain(cl, cfg)
    assert out.sent == [u] and out.waiting == 0
    assert _counts(cfg) == {"sent": 1} and cloud_rounds.behind(cfg.db_path) == 0
    assert _drain(cl, cfg).sent == [] and len(api.puts) == 1


def test_nothing_goes_up_from_a_season_file_outside_the_pairings_profile(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    (tmp_path / "logs").mkdir()
    path = str(tmp_path / "logs" / "season.db")   # the self-hosted booth's, say
    other = Store(path)
    _round(other, 1)
    other.db.close()
    cloud_rounds.bind(path, (API, "t1", "d1"))    # (even bound to this pairing)
    with pytest.raises(cloud_rounds.NotThisPairing):
        cloud_rounds.drain(cl, path, settle=0)
    assert api.puts == []


def test_nothing_goes_up_from_a_season_file_put_in_the_folder_that_isnt_bound_to_the_pairing(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    s.db.close()
    other = Store(str(tmp_path / "self-hosted.db"))
    _round(other, 1)
    other.db.close()
    shutil.copy(tmp_path / "self-hosted.db", cfg.db_path)   # a restored or copied self-hosted season
    with pytest.raises(cloud_rounds.NotThisPairing, match="isn't bound"):
        _drain(cl, cfg)
    assert api.puts == []


def test_nothing_goes_up_from_a_season_file_bound_to_another_pairing(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    _round(s, 1)
    s.db.execute("UPDATE cloud_pairing SET tenant_id = 't2'")
    s.db.commit()
    with pytest.raises(cloud_rounds.NotThisPairing):
        _drain(cl, cfg)
    with pytest.raises(cloud_rounds.NotThisPairing):
        cloud_rounds.bind(cfg.db_path, (API, "t1", "d1"))   # bound for good
    assert api.puts == []


def test_the_upload_stops_when_the_pairing_changes_meanwhile(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    _round(s, 1)
    store = cloud.store()
    store.write(store.read() | {"sim_name": "Bay 2"})   # (the same profile, but another bay now)
    with pytest.raises(cloud.PairingChanged):
        _drain(cl, cfg)
    assert api.puts == []


def test_a_round_the_cloud_refuses_is_tried_again_later_and_doesnt_hold_up_the_next(tmp_path, api, monkeypatch):
    """The API's own refusal of one round (another bay's, too big, not a body it reads, a code this
    app doesn't know): its error is kept and shown, it waits a day for each next try (every try is
    charged to this PC's daily allowance), and the rounds after it go meanwhile."""
    cfg, s, cl = _booth(tmp_path, api)
    refused, good = _round(s, 1), _round(s, 100)
    pace, clock = _run(monkeypatch)

    def look():
        return cloud_rounds.drain(cl, cfg.db_path, pace, settle=0)
    api.answers = [httpx.Response(409, json={"error": "round_owned_elsewhere", "message": "another bay's"})]
    out = look()
    assert out.sent == [good] and out.waiting == 1 and _counts(cfg) == {"sent": 1, "never": 1}
    [(uuid, what)] = cloud_rounds.outstanding(cfg.db_path)
    assert uuid == refused and what.startswith("not sent yet (") and "409" in what and "another bay's" in what
    assert cloud_rounds.behind(cfg.db_path) == 1
    assert look().sent == [] and len(api.puts) == 2              # (not before its wait is over)
    clock[0] += cloud_rounds.RETRY_MAX_S
    assert look().sent == [] and len(api.puts) == 2              # (nor after the longest wait of a network failure)
    clock[0] += cloud_rounds.REFUSED_S
    api.answers = [httpx.Response(422, json={"error": "something_new", "message": "no"})]
    assert look().waiting == 1 and _upload(cfg, refused)["tries"] == 2
    clock[0] += cloud_rounds.REFUSED_S                           # (put right on RoundLocker Cloud meanwhile)
    assert look().sent == [refused] and cloud_rounds.outstanding(cfg.db_path) == []


def test_a_round_refused_max_refusals_times_isnt_tried_again(tmp_path, api, monkeypatch):
    """Each try is charged to this PC's allowance: a round the API keeps refusing stops being sent,
    by a later run too, and stays behind with an error that says so, till the app updates or the
    operator asks (`cloud upload --retry-refused`)."""
    cfg, s, cl = _booth(tmp_path, api)
    refused = _round(s, 1)
    pace, clock = _run(monkeypatch)
    version = ["1.0"]
    monkeypatch.setattr(cloud_rounds, "_version", lambda: version[0])
    no = httpx.Response(409, json={"error": "round_owned_elsewhere", "message": "another bay's"})

    def refuse(times):
        for _ in range(times):
            api.answers = [no]
            out = cloud_rounds.drain(cl, cfg.db_path, cloud_rounds.Pace(), settle=0)
        return out
    outs = [refuse(1) for _ in range(cloud_rounds.MAX_REFUSALS)]   # (a new run each time: no wait)
    assert [o.waiting for o in outs] == [1] * (cloud_rounds.MAX_REFUSALS - 1) + [0]
    assert len(api.puts) == cloud_rounds.MAX_REFUSALS
    for again in (pace, cloud_rounds.Pace()):
        assert cloud_rounds.drain(cl, cfg.db_path, again, settle=0).sent == []
    assert len(api.puts) == cloud_rounds.MAX_REFUSALS
    [(uuid, what)] = cloud_rounds.outstanding(cfg.db_path)
    assert uuid == refused and "not tried again" in what and cloud_rounds.behind(cfg.db_path) == 1
    version[0] = "1.1"                                    # (an update: tried afresh)
    refuse(1)
    assert len(api.puts) == cloud_rounds.MAX_REFUSALS + 1 and _upload(cfg, refused)["refusals"] == 1
    refuse(cloud_rounds.MAX_REFUSALS - 1)
    assert len(api.puts) == 2 * cloud_rounds.MAX_REFUSALS and api.answers == []
    assert cloud_rounds.drain(cl, cfg.db_path, cloud_rounds.Pace(), settle=0).sent == []   # (capped again)
    assert cloud_rounds.retry_refused(cfg.db_path) == 1   # (the operator: tried again)
    assert cloud_rounds.drain(cl, cfg.db_path, cloud_rounds.Pace(), settle=0).sent == [refused]


def test_a_season_file_from_before_refusals_were_counted_gets_the_columns(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    db = sqlite3.connect(cfg.db_path)
    db.execute("DROP TABLE IF EXISTS cloud_uploads")
    db.execute("CREATE TABLE cloud_uploads (uuid TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0,"
               " error TEXT, tries INTEGER NOT NULL DEFAULT 0)")
    db.commit()
    db.close()
    db = cloud_rounds.connect(cfg.db_path)
    try:
        assert {"sent_rows", "refusals", "refused_by"} <= {r[1] for r in db.execute("PRAGMA table_info(cloud_uploads)")}
    finally:
        db.close()


@pytest.mark.parametrize("answer", [
    httpx.Response(422, json={"error": "unsupported_format", "action": "retry", "message": "not yet"}),
    httpx.Response(503, json={"error": "busy"}),
    httpx.Response(401, json={"error": "access_token_invalid"}),
    httpx.Response(404, json={"error": "not_found"}),
    httpx.Response(422, json={"message": "no code"}),
])
def test_an_answer_that_isnt_a_no_to_this_one_round_stops_the_drain_before_the_next(tmp_path, api, answer):
    """The API behind this app, busy, or answering something that isn't about the round: the next
    round would get the same, so it isn't sent (each try is charged)."""
    cfg, s, cl = _booth(tmp_path, api)
    first, _ = _round(s, 1), _round(s, 100)
    api.answers = [answer] * 3   # (a 401 is tried once more with a fresh token)
    out = _drain(cl, cfg)
    assert out.sent == [] and out.waiting == 1 and {p[0] for p in api.puts} == {first}


def test_another_writer_for_the_bay_blocks_every_upload(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    _round(s, 1)
    api.answers = [httpx.Response(409, json={"error": "not_bay_writer"})]
    with pytest.raises(cloud_rounds.Blocked):
        _drain(cl, cfg)
    assert _drain(cl, cfg).sent   # (sent once allowed)


def test_the_status_counts_every_round_record_not_only_the_queue(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    sent = _round(s, 1)
    _drain(cl, cfg)
    changed = _round(s, 10)
    _drain(cl, cfg)
    _change(s, changed)                                        # acknowledged, then changed here: still sent
    never = _round(s, 20)                                      # never tried
    s.db.commit()
    assert _counts(cfg) == {"sent": 2, "never": 1}
    assert dict(cloud_rounds.outstanding(cfg.db_path)) == {never: "not sent yet"}
    assert sent not in dict(cloud_rounds.outstanding(cfg.db_path))


def test_a_profile_season_file_whose_profile_names_another_pairing_sends_nothing(tmp_path, api):
    import json

    cfg, s, cl = _booth(tmp_path, api)
    _round(s, 1)
    s.db.commit()
    home = cloud.home_for(cloud.folder_key(cloud.pairing()))
    (home / cloud.FOLDER_FILE).write_text(json.dumps({"key": [API, "t1", "d9"]}))
    with pytest.raises(cloud_rounds.NotThisPairing):
        _drain(cl, cfg)
    assert api.puts == []


def test_no_answer_from_the_network_keeps_the_round_queued_to_retry(tmp_path, api, monkeypatch):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    real = api.__call__

    def down(req):
        if req.method == "PUT":
            raise httpx.ConnectError("no route to host", request=req)
        return real(req)
    mock_http(monkeypatch, type("Down", (), {"host": api.host, "__call__": staticmethod(down)})())
    _drain(cloud.Cloud(cloud.store(), clock=lambda: api.now, sleep=lambda s: None), cfg)
    row = _upload(cfg, u)
    assert row["revision"] == 0 and row["tries"] == 1 and "couldn't reach" in row["error"]
    assert cloud_rounds.behind(cfg.db_path) == 1   # (what upload health goes by)
    mock_http(monkeypatch, api)
    _drain(cl, cfg)
    assert u in api.rounds and cloud_rounds.behind(cfg.db_path) == 0


def test_practice_stretches_are_never_sent_or_counted_and_dont_hold_up_an_unpair(tmp_path, api, capsys):
    cfg, s, cl = _booth(tmp_path, api)
    _hit(s, "Ann", 1)                       # shots with no round on: a practice stretch
    _said(s)
    s.db.commit()
    done = Store(cfg.db_path)               # (the booth restarted: the stretch is over, as a round is)
    done.db.close()
    kinds = [tuple(r) for r in s.db.execute("SELECT kind, state FROM round_records")]
    assert kinds and set(kinds) == {("practice", "finished")}
    u = _round(s, 10)
    s.db.execute("UPDATE round_records SET ended_at = ended_at - 1000 WHERE uuid = ?", (u,))   # (long over)
    s.db.commit()
    assert _drain(cl, cfg).sent == [u] and [rid for rid, _, _ in api.puts] == [u]
    assert _counts(cfg) == {"sent": 1} and cloud_rounds.behind(cfg.db_path) == 0
    assert cloud_rounds.outstanding(cfg.db_path) == []
    s.db.close()
    cloud.main(["unpair"])                  # nothing of the round's is left, so it isn't refused
    assert not cloud.marker().exists()


def test_a_round_taken_up_again_while_others_were_being_sent_isnt_sent_in_progress(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    first, second = _round(s, 1), _round(s, 100)
    real = cl.request

    def request(method, path, *a, **kw):    # (as the first goes up, the booth takes the second up again)
        if first in path:
            s.db.execute("UPDATE round_records SET state = 'in_progress', ended_at = NULL WHERE uuid = ?", (second,))
            s.db.commit()
        return real(method, path, *a, **kw)
    cl.request = request
    out = _drain(cl, cfg)
    assert out.sent == [first] and [rid for rid, _, _ in api.puts] == [first]
    assert _counts(cfg) == {"sent": 1, "in_progress": 1}
    s.end_round(second, complete=True)
    assert _drain(cl, cfg).sent == [second] and api.puts[-1][2]["round"]["state"] == "finished"


# ---- review round 6 ---------------------------------------------------------------------------

def test_a_413_lambda_wrote_itself_is_the_rounds_alone_and_doesnt_hold_up_the_next(tmp_path, api):
    """Past Lambda's 6 MB request limit the answer is Lambda's, not the API's (no error code): still
    this round's refusal, so the rounds after it go."""
    cfg, s, cl = _booth(tmp_path, api)
    big, good = _round(s, 1), _round(s, 100)
    api.answers = [httpx.Response(413, json={"Message": "8392551 byte payload is too large for the Invoke API"})]
    out = _drain(cl, cfg)
    assert out.sent == [good] and out.waiting == 1 and _upload(cfg, big)["tries"] == 1
    assert _upload(cfg, big)["error"] == "RoundLocker Cloud: HTTP 413: the round is too big to send"


@pytest.mark.parametrize("answer", [httpx.Response(404, json={"detail": "Not Found"}),
                                    httpx.Response(422, json={"error": 7}),                    # (no code: not the API's own)
                                    httpx.Response(422, json={"detail": "not a round"}),
                                    httpx.Response(400, json={"detail": "bad request"}),
                                    httpx.Response(503, json={"error": "busy"})])
def test_an_answer_that_isnt_the_apis_own_refusal_of_the_round_is_tried_again(tmp_path, api, answer):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    api.answers = [answer]
    out = _drain(cl, cfg)
    assert out.sent == [] and out.waiting == 1 and _upload(cfg, u)["tries"] == 1
    assert _drain(cl, cfg).sent == [u] and _counts(cfg) == {"sent": 1}


def test_the_upload_command_fails_while_a_round_is_refused_and_says_why(tmp_path, api, monkeypatch, capsys):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)   # (no waiting out the quiet here)
    s.db.close()
    api.answers = [httpx.Response(422, json={"error": "invalid_body", "message": "not a round"})]
    with pytest.raises(SystemExit, match="1 round.*still aren't on RoundLocker Cloud") as e:
        cloud.main(["upload"])
    assert "Sent 0 round(s); 1 to retry" in capsys.readouterr().out and u in str(e.value) and "not a round" in str(e.value)
    cloud.main(["upload"])                                # (put right on RoundLocker Cloud: another run sends it)
    assert "Sent 1" in capsys.readouterr().out and u in api.rounds


# ---- review round 8 ---------------------------------------------------------------------------

def test_a_429_holds_the_whole_queue_for_as_long_as_the_api_said(tmp_path, api, monkeypatch):
    cfg, s, cl = _booth(tmp_path, api)
    a, b = _round(s, 1), _round(s, 100)
    pace, clock = _run(monkeypatch)

    def look():
        return cloud_rounds.drain(cl, cfg.db_path, pace, settle=0)
    api.answers = [httpx.Response(429, headers={"Retry-After": "600"}, json={"error": "rate_limited", "message": "too many requests"})]
    out = look()
    assert out.sent == [] and out.waiting == 1 and len(api.puts) == 1
    clock[0] += 599
    out = look()                                                 # the other round waits too: the limit is the PC's
    assert out.sent == [] and out.waiting == 2 and len(api.puts) == 1
    clock[0] += 2
    out = look()
    assert out.sent == [a, b] and len(api.puts) == 3


@pytest.mark.parametrize("header, wait", [({}, cloud_rounds.THROTTLE_DEFAULT_S),
                                          ({"Retry-After": "soon"}, cloud_rounds.THROTTLE_DEFAULT_S),
                                          ({"Retry-After": "nan"}, cloud_rounds.THROTTLE_DEFAULT_S),
                                          ({"Retry-After": "1e12"}, cloud_rounds.THROTTLE_MAX_S),
                                          ({"Retry-After": "-5"}, 1.0)])
def test_a_429_with_no_time_given_waits_a_while_and_never_longer_than_a_day(tmp_path, api, monkeypatch, header, wait):
    cfg, s, cl = _booth(tmp_path, api)
    _round(s, 1)
    pace, clock = _run(monkeypatch)
    api.answers = [httpx.Response(429, headers=header, json={"error": "rate_limited", "message": "too many requests"})]
    cloud_rounds.drain(cl, cfg.db_path, pace, settle=0)
    assert pace.held() == wait
    clock[0] += wait
    assert pace.held() == 0


def test_a_wait_the_api_gives_late_in_a_long_batch_counts_from_when_it_came(tmp_path, api, monkeypatch):
    cfg, s, cl = _booth(tmp_path, api)
    a, b = _round(s, 1), _round(s, 100)
    pace, clock = _run(monkeypatch)
    real = cl.request

    def slow(method, path, *args, **kw):   # (each upload takes ten minutes)
        clock[0] += 600
        return real(method, path, *args, **kw)
    cl.request = slow
    api.answers = [httpx.Response(201, json={"status": "stored", "revision": 1, "current_revision": 1}),
                   httpx.Response(429, headers={"Retry-After": "3600"}, json={"error": "rate_limited", "message": "too many requests"})]
    out = cloud_rounds.drain(cl, cfg.db_path, pace, settle=0)
    assert out.sent == [a] and out.waiting == 1
    assert pace.held() == 3600   # (an hour from the answer, twenty minutes into the batch)
    del b


def test_the_time_of_day_has_no_part_in_when_a_round_goes(tmp_path, api, monkeypatch):
    """The PC's clock put right, or set wrong, by years either way: a round's quiet, a retry and a
    wait the API gave are all counted in elapsed seconds, so none of them moves."""
    import types

    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    pace, clock = _run(monkeypatch)
    day = [time.time()]
    monkeypatch.setattr(cloud_rounds, "time", types.SimpleNamespace(time=lambda: day[0]))

    def look():
        return cloud_rounds.drain(cl, cfg.db_path, pace)
    assert look().settling == 1
    day[0] += 10 ** 9                                   # years ahead: not done any sooner
    clock[0] += cloud_rounds.QUIET_S - 1
    assert look().settling == 1
    day[0] -= 2 * 10 ** 9                               # and years back: not held any longer
    clock[0] += 1
    api.answers = [httpx.Response(502)]
    assert look().waiting == 1 and len(api.puts) == 1
    day[0] += 10 ** 9
    clock[0] += cloud_rounds.RETRY_BASE_S - 1
    assert look().sent == [] and len(api.puts) == 1     # (its retry isn't due yet)
    day[0] -= 10 ** 9
    clock[0] += 1
    assert look().sent == [u]


def test_another_run_counts_afresh(tmp_path, api, monkeypatch):
    """Nothing about the waits is kept on disk: a booth that restarts watches a finished round for
    its quiet again, and holds no retry over."""
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    pace, clock = _run(monkeypatch)
    assert cloud_rounds.drain(cl, cfg.db_path, pace).settling == 1
    clock[0] += cloud_rounds.QUIET_S - 1
    again = cloud_rounds.Pace()                         # (the booth restarted)
    clock[0] += 1
    assert cloud_rounds.drain(cl, cfg.db_path, again).settling == 1
    clock[0] += cloud_rounds.QUIET_S
    api.answers = [httpx.Response(502)]
    assert cloud_rounds.drain(cl, cfg.db_path, again).waiting == 1
    assert cloud_rounds.drain(cl, cfg.db_path, again).sent == []          # (waiting for its retry)
    restarted = cloud_rounds.Pace()                     # (restarted again: no retry held over, its quiet anew)
    assert cloud_rounds.drain(cl, cfg.db_path, restarted).settling == 1
    clock[0] += cloud_rounds.QUIET_S
    assert cloud_rounds.drain(cl, cfg.db_path, restarted).sent == [u]


def test_a_round_that_has_waited_for_weeks_still_gets_its_next_try(tmp_path, api, monkeypatch):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    pace, clock = _run(monkeypatch)
    api.answers = [httpx.Response(502)]
    cloud_rounds.drain(cl, cfg.db_path, pace, settle=0)
    db = cloud_rounds.connect(cfg.db_path)
    db.execute("UPDATE cloud_uploads SET tries = 5000")
    db.close()
    clock[0] += cloud_rounds.RETRY_BASE_S
    api.answers = [httpx.Response(502)]
    assert cloud_rounds.drain(cl, cfg.db_path, pace, settle=0).waiting == 1   # (no overflow working out the wait)
    assert pace.retry[u] - clock[0] == cloud_rounds.RETRY_MAX_S


def test_every_player_is_on_a_side_and_a_card_nobody_is_on_isnt_sent(tmp_path, api):
    """A single player is a side of one; players under one label share a side; a scorecard whose side
    none of the round's players is on is nobody's (the cloud would have no one to tie it to)."""
    cfg, s, cl = _booth(tmp_path, api)
    u = s.begin_round("r1", course="Pebble", players={"Ann": None, "Bo": None, "Cy": None})
    for i, name in enumerate(("Ann", "Bo", "Cy")):
        _hit(s, name, i + 1)
    s.end_round(u, complete=True)
    s.db.execute("UPDATE round_slots SET side = 'Ann & Bo' WHERE round_uuid = ? AND name IN ('Ann', 'Bo')", (u,))
    for side in ("Ann & Bo", "Somebody else"):
        s.db.execute("INSERT INTO rounds (session_id, ended_at, date, side, holes, round_uuid)"
                     " VALUES (?, 9, '2026-01-01', ?, 9, ?)", (s.session_id, side, u))
    s.db.commit()
    assert _drain(cl, cfg).sent == [u]
    b = api.puts[0][2]
    side = {sl["name"]: sl["side_id"] for sl in b["slots"]}
    assert side["Ann"] == side["Bo"] != side["Cy"] and all(len(k) == 16 for k in side.values())
    assert [(c["side"], c["side_id"]) for c in b["scorecards"]] == [("Ann & Bo", side["Ann"])]


def test_an_old_one_ball_teams_players_go_on_its_cards_side(tmp_path, api):
    """Before the booth recorded a side's players, a scramble team's card was filed under the team's
    name and the migration left its players with no side: the card then went nowhere. One such card in
    the round takes the round's unsided legacy players; a player with their own card keeps theirs."""
    cfg, s, cl = _booth(tmp_path, api)

    def old_round(n, teams):
        u = s.begin_round(f"r{n}", course="Pebble", players={"Josh": None, "Dylan": None, "Kathy": None})
        for i, name in enumerate(("Josh", "Dylan", "Kathy")):
            _hit(s, name, n * 10 + i)
        s.end_round(u, complete=True)
        s.db.execute("UPDATE round_slots SET matched_by = 'legacy', side = NULL WHERE round_uuid = ?", (u,))
        s.db.execute("UPDATE round_slots SET side = 'Josh' WHERE round_uuid = ? AND name = 'Josh'", (u,))
        for side, fmt in [("Josh", None), *((t, "scramble") for t in teams)]:
            s.db.execute("INSERT INTO rounds (session_id, ended_at, date, side, format, holes, round_uuid)"
                         " VALUES (?, 9, '2026-10-17', ?, ?, 9, ?)", (s.session_id, side, fmt, u))
        s.db.commit()
        return u
    one = old_round(1, ["Dylan & Mom"])
    two = old_round(2, ["Dylan & Mom", "Mom & Dylan"])   # (two such cards: whose is whose isn't known)
    assert _drain(cl, cfg).sent == [one, two]
    b = api.puts[0][2]
    side = {sl["name"]: sl["side_id"] for sl in b["slots"]}
    # Dylan is named by the label, so is on its side; Kathy isn't named, so stays a side of one (she
    # may not have been on the team); Josh keeps his own card's side
    assert len({side["Dylan"], side["Kathy"], side["Josh"]}) == 3
    assert sorted((c["side"], c["side_id"]) for c in b["scorecards"]) == sorted(
        [("Josh", side["Josh"]), ("Dylan & Mom", side["Dylan"])])
    b2 = api.puts[1][2]
    assert [c["side"] for c in b2["scorecards"]] == ["Josh"]
    assert len({sl["side_id"] for sl in b2["slots"]}) == 3


def test_a_round_goes_once_what_it_would_send_has_stood_still_or_at_the_ceiling(tmp_path, api, monkeypatch):
    """Done means the booth has stopped adding to it: no shot or line added and no shot's data changed
    for QUIET_S, or CEILING_S have passed since the uploader first saw it over. A line being spoken
    (its air time filled in) isn't a change: the round goes once it's known what was said."""
    cfg, s, cl = _booth(tmp_path, api)
    pace, clock = _run(monkeypatch)
    u = _round(s, 1)
    ended = s.db.execute("SELECT ended_at FROM round_records WHERE uuid = ?", (u,)).fetchone()[0]
    seen = clock[0]

    def at(seconds):
        clock[0] = seen + seconds
        return cloud_rounds.drain(cl, cfg.db_path, pace)
    out = at(0)
    assert out.sent == [] and out.settling == 1             # watched from now
    s.db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text, record_uuid) VALUES (?, ?, 'segment', 'A', ?, ?)",
                 (s.session_id, ended + 7, "and that's the round", u))   # the closer is written, not yet spoken
    s.db.commit()
    assert at(8).sent == []                                 # (changed since it was first looked at: quiet from here)
    assert at(8 + cloud_rounds.QUIET_S - 1).sent == []
    s.db.execute("UPDATE lines SET aired_at = ?, aired_seconds = 6.0 WHERE record_uuid = ? AND text LIKE 'and that%'",
                 (ended + 20, u))                           # ... and spoken: its air time is filled in
    s.db.commit()
    assert at(8 + cloud_rounds.QUIET_S).sent == [u]         # which didn't start the quiet again
    assert api.puts[0][2]["lines"][-1]["text"] == "and that's the round"
    # A shot's data changing does start it again.
    w = _round(s, 300)
    seen = clock[0]
    assert at(1).sent == []
    s.db.execute("UPDATE shots SET total_yards = 251.5 WHERE record_uuid = ?", (w,))   # (GSPro's round file, late)
    s.db.commit()
    assert at(1 + cloud_rounds.QUIET_S).sent == []
    assert at(1 + 2 * cloud_rounds.QUIET_S).sent == [w] and api.puts[-1][2]["shots"][0]["total_yards"] == 251.5
    # One that never stops changing still goes at the ceiling.
    v = _round(s, 600)
    seen = clock[0]

    def more(n):   # (the booth still adding to it)
        s.db.execute("UPDATE shots SET offline_yards = ? WHERE record_uuid = ?", (float(n), v))
        s.db.commit()
    for t in range(0, int(cloud_rounds.CEILING_S), 20):
        more(t)
        assert at(t).sent == []
    more(999)
    assert at(cloud_rounds.CEILING_S).sent == [v]
    # A round taken up again and finished again is watched anew.
    x = _round(s, 900)
    seen = clock[0]
    assert at(0).settling == 1
    s.db.execute("UPDATE round_records SET state = 'in_progress' WHERE uuid = ?", (x,))
    s.db.commit()
    assert at(cloud_rounds.CEILING_S).sent == [] and x not in pace.seen
    s.db.execute("UPDATE round_records SET state = 'complete' WHERE uuid = ?", (x,))
    s.db.commit()
    assert at(cloud_rounds.CEILING_S + 1).settling == 1
    assert at(cloud_rounds.CEILING_S + 1 + cloud_rounds.QUIET_S).sent == [x]


def test_a_side_whose_card_was_written_twice_sends_its_last(tmp_path, api):
    """A booth that stopped between writing a round's cards and marking it over writes them again when
    the round is finished: the cloud takes one card for a side, so the last is the one sent."""
    cfg, s, cl = _booth(tmp_path, api)
    u = s.begin_round("r1", course="Pebble", players={"Ann": None})
    _hit(s, "Ann", 1)
    s.end_round(u, complete=True)
    s.db.execute("UPDATE round_slots SET side = 'Ann' WHERE round_uuid = ?", (u,))
    for gross in (40, 41):
        s.db.execute("INSERT INTO rounds (session_id, ended_at, date, side, holes, gross, round_uuid)"
                     " VALUES (?, 9, '2026-01-01', 'Ann', 9, ?, ?)", (s.session_id, gross, u))
    s.db.commit()
    assert _drain(cl, cfg).sent == [u]
    assert [c["gross"] for c in api.puts[0][2]["scorecards"]] == [41]


def test_a_change_seen_late_in_a_long_batch_starts_its_quiet_then(tmp_path, api, monkeypatch):
    cfg, s, cl = _booth(tmp_path, api)
    a, b = _round(s, 1), _round(s, 100)
    pace, clock = _run(monkeypatch)
    assert cloud_rounds.drain(cl, cfg.db_path, pace).settling == 2                 # both seen; quiet from here
    real = cl.request

    def slow(method, path, *args, **kw):   # (the first upload takes forty seconds, and the second round changes in them)
        clock[0] += 40
        s.db.execute("UPDATE shots SET total_yards = 199.0 WHERE record_uuid = ?", (b,))
        s.db.commit()
        return real(method, path, *args, **kw)
    cl.request = slow
    clock[0] += cloud_rounds.QUIET_S
    start = clock[0]
    assert cloud_rounds.drain(cl, cfg.db_path, pace).sent == [a]
    cl.request = real
    assert pace.stood[b][1] == start + 40                                           # when it was seen, not the batch's start
    clock[0] = start + 40 + cloud_rounds.QUIET_S - 1
    assert cloud_rounds.drain(cl, cfg.db_path, pace).sent == []
    clock[0] += 1
    assert cloud_rounds.drain(cl, cfg.db_path, pace).sent == [b]


# ---- review round 11 (three reviewers) -----------------------------------------------------------

def test_a_round_taken_up_again_before_the_cloud_had_it_goes_as_it_finally_ended(tmp_path, api):
    """Nothing is kept of a try that failed: played on and over again, the round is built as it is."""
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    api.answers = [httpx.Response(502)]
    assert _drain(cl, cfg).waiting == 1
    s.db.execute("UPDATE round_records SET state = 'in_progress', ended_at = NULL WHERE uuid = ?", (u,))
    s.db.commit()
    assert _drain(cl, cfg).sent == [] and len(api.puts) == 1
    s.db.execute("UPDATE shots SET total_yards = 300.0 WHERE record_uuid = ?", (u,))   # (played on)
    s.end_round(u, complete=True)
    assert _drain(cl, cfg).sent == [u] and api.puts[-1][2]["shots"][0]["total_yards"] == 300.0


def test_a_round_that_changes_while_it_waits_starts_its_quiet_again(tmp_path, api, monkeypatch):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    pace, clock = _run(monkeypatch)
    assert cloud_rounds.drain(cl, cfg.db_path, pace).settling == 1
    clock[0] += cloud_rounds.QUIET_S - 1
    s.db.execute("UPDATE shots SET total_yards = 123.0 WHERE record_uuid = ?", (u,))
    s.db.commit()
    assert cloud_rounds.drain(cl, cfg.db_path, pace).settling == 1
    clock[0] += cloud_rounds.QUIET_S - 1
    assert cloud_rounds.drain(cl, cfg.db_path, pace).settling == 1
    clock[0] += 1
    assert cloud_rounds.drain(cl, cfg.db_path, pace).sent == [u] and api.puts[-1][2]["shots"][0]["total_yards"] == 123.0


def test_one_round_that_cant_be_read_doesnt_hold_up_the_others(tmp_path, api, monkeypatch):
    cfg, s, cl = _booth(tmp_path, api)
    bad, good = _round(s, 1), _round(s, 100)
    real = cloud_rounds.body

    def body(db, uuid, *a):
        if uuid == bad:
            raise ValueError("a row that can't be read")
        return real(db, uuid, *a)
    monkeypatch.setattr(cloud_rounds, "body", body)
    out = _drain(cl, cfg)
    assert out.sent == [good] and out.settling == 0 and out.waiting == 0   # (so `cloud upload` doesn't wait for it)
    assert cloud_rounds.behind(cfg.db_path) == 1
    monkeypatch.setattr(cloud_rounds, "_signature", lambda b: (_ for _ in ()).throw(TypeError("a value that can't be sent")))
    late = _round(s, 200)
    out = _drain(cl, cfg)                                   # (failing at any step of the build: the same)
    assert out.sent == [] and out.settling == 0 and late not in api.rounds and cloud_rounds.behind(cfg.db_path) == 2
    assert cloud_rounds._holes('{"\u00b2": 4, "7": 3, "07": 5}') == {"7": 3}   # (a digit that isn't a number: dropped)


def test_a_line_longer_than_the_cloud_takes_is_cut_so_the_round_still_goes(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    s.db.execute("INSERT INTO lines (session_id, ts, kind, speaker, text, record_uuid) VALUES (?, 5, 'segment', 'A', ?, ?)",
                 (s.session_id, "x" * (cloud_rounds.MAX_TEXT + 500), u))
    s.db.commit()
    assert _drain(cl, cfg).sent == [u]
    assert len(api.puts[0][2]["lines"][-1]["text"]) == cloud_rounds.MAX_TEXT


def test_the_upload_command_keeps_waiting_for_a_round_that_changed_as_it_was_built(tmp_path, api, monkeypatch):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    pace, clock = _run(monkeypatch)
    assert cloud_rounds.drain(cl, cfg.db_path, pace).settling == 1
    clock[0] += cloud_rounds.QUIET_S
    real = cloud_rounds._watch

    def watch(db, pace, rows):   # (the round changes between the look and its bytes being built)
        bad = real(db, pace, rows)
        s.db.execute("UPDATE shots SET total_yards = 77.0 WHERE record_uuid = ?", (u,))
        s.db.commit()
        return bad
    monkeypatch.setattr(cloud_rounds, "_watch", watch)
    out = cloud_rounds.drain(cl, cfg.db_path, pace)
    assert out.sent == [] and out.settling == 1


def test_the_upload_command_doesnt_wait_for_a_round_that_cant_be_read(api, monkeypatch, capsys):
    from commentator import cloud_rounds
    from tests.test_cloud import _pair_cli, _unsent_round

    prof = _pair_cli(api, monkeypatch)
    u = _unsent_round(prof)

    def body(db, uuid):
        raise ValueError("a row that can't be read")
    monkeypatch.setattr(cloud_rounds, "body", body)
    monkeypatch.setattr(cloud.time, "sleep", lambda s: pytest.fail("it waited"))
    with pytest.raises(SystemExit, match="1 round.*still aren't on RoundLocker Cloud") as e:
        cloud.main(["upload"])
    assert u in str(e.value)


def test_a_player_who_joined_between_the_look_and_the_build_still_goes_with_a_hash(tmp_path, api, monkeypatch):
    """Codes are made as a finished round is first looked at; a slot that appears after that and
    before its bytes are built gets its code at the build, so no slot is sent without its hash."""
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    u = _round(s, 1)
    watch = cloud_rounds._watch

    def late(db, pace, rows):
        bad = watch(db, pace, rows)
        s.db.execute("INSERT INTO round_slots (slot_id, round_uuid, name, matched_by) VALUES ('late-slot', ?, 'Zed', 'legacy')", (u,))
        s.db.commit()
        return bad

    monkeypatch.setattr(cloud_rounds, "_watch", late)
    cloud_rounds.drain(cloud.Cloud(cloud.store()), cfg.db_path, settle=0)
    [(_, _, sent)] = api.puts
    assert len(sent["slots"]) == 2 and all(len(sl["claim_hash"]) == 64 for sl in sent["slots"])


def test_a_slot_with_no_code_yet_isnt_built_into_the_rounds_bytes(tmp_path, api, monkeypatch):
    """A player who joins in the instant between the codes being made and the body being read: the
    round isn't built without their hash; the next look makes it and the round goes whole."""
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    u = _round(s, 1)
    made, calls = cloud_rounds.claim_codes, []

    def then_a_slot(db, uuid):
        out = made(db, uuid)
        calls.append(uuid)
        if len(calls) == 2:   # (the one in the build, after the look's)
            s.db.execute("INSERT INTO round_slots (slot_id, round_uuid, name, matched_by) "
                         "VALUES ('late-slot', ?, 'Zed', 'legacy')", (u,))
            s.db.commit()
        return out

    monkeypatch.setattr(cloud_rounds, "claim_codes", then_a_slot)
    cl = cloud.Cloud(cloud.store())
    cloud_rounds.drain(cl, cfg.db_path, settle=0)
    assert api.puts == []
    cloud_rounds.drain(cl, cfg.db_path, settle=0)
    [(_, _, sent)] = api.puts
    assert len(sent["slots"]) == 2 and all(len(sl["claim_hash"]) == 64 for sl in sent["slots"])


def test_a_round_goes_with_its_courses_card_as_gspros_files_have_it(tmp_path, api):
    """Par and stroke index by hole and each tee's rating: what a league's results in the cloud put
    a player's strokes on the holes by. The folder only when GSPro's round file named it."""
    from commentator.course_card import CourseCard

    cfg, s, cl = _booth(tmp_path, api)
    s.record_course_tees("Pebble", CourseCard(
        name="Pebble Beach", par={1: 4, 2: 5}, index={1: 7, 2: 1},
        yards={"Blue": {1: 380, 2: 510}, "Red": {1: 300, 2: 4200}}, ratings={"Blue": (72.1, 131.0)}))
    known, plain, other = _round(s, 1), _round(s, 100), s.begin_round("r3", course="Elsewhere", players={"Ann": None})
    _hit(s, "Ann", 200)
    s.end_round(other, complete=True)
    s.db.execute("INSERT INTO round_folders VALUES (?, 'pebble_gsp')", (known,))
    s.db.commit()
    assert sorted(_drain(cl, cfg).sent) == sorted([known, plain, other])
    card = {p[0]: p[2]["course_card"] for p in api.puts}
    assert card[known] == {
        "folder": "pebble_gsp", "par": {"1": 4, "2": 5}, "index": {"1": 7, "2": 1}, "lengths": [],
        "tees": [{"name": "Blue", "rating": 72.1, "slope": 131.0, "yards": {"1": 380, "2": 510}},
                 # (a yardage the cloud's format can't hold is left out, not the round)
                 {"name": "Red", "rating": None, "slope": None, "yards": {"1": 300}}]}
    assert card[plain] == card[known] | {"folder": None}
    assert card[other] is None   # (a course whose files gave no card)
    # A course file's odd tees don't cost the round its upload: no more, and no longer, than the cloud takes.
    s.record_course_tees("Elsewhere", CourseCard(
        name="Elsewhere", par={1: 4}, index={1: 1}, ratings={f"{i:02d} " + "x" * 60: (70.0, 120.0) for i in range(40)}))
    long = _round(s, 300)
    s.db.execute("UPDATE round_records SET course = 'Elsewhere' WHERE uuid = ?", (long,))
    s.db.commit()
    assert _drain(cl, cfg).sent == [long]
    tees = api.puts[-1][2]["course_card"]["tees"]
    assert len(tees) == 32 and all(len(t["name"]) == 50 for t in tees)


def test_a_round_goes_with_each_tee_boxs_course_length_from_gspros_course_file(tmp_path, api):
    """Each tee box's whole-course length and its holes, as the course file (GKD) gives them
    (tee_lengths): what the cloud's round page shows beside the tee played, as this PC's stats page
    does. Only what the cloud's format holds goes: not the row saying a file had none, nor a length
    or hole count out of its bounds; and a course with lengths but no rated tee still has a card."""
    from commentator.course_card import CourseCard

    cfg, s, cl = _booth(tmp_path, api)
    s.record_course_tees("Pebble", CourseCard(
        name="Pebble Beach", par={1: 4, 2: 5}, index={1: 7, 2: 1}, ratings={"Blue": (72.1, 131.0)},
        lengths={"Blue": (6115, 18), "Par3": (1210, 9), "x" * 60: (6000, 18), "Huge": (200_000, 18), "None": (0, 18)}))
    known = _round(s, 1)
    assert _drain(cl, cfg).sent == [known]
    card = api.puts[-1][2]["course_card"]
    assert card["lengths"] == [{"tee": "Blue", "yards": 6115, "holes": 18}, {"tee": "Par3", "yards": 1210, "holes": 9},
                               {"tee": "x" * 50, "yards": 6000, "holes": 18}]
    assert card["tees"] == [{"name": "Blue", "rating": 72.1, "slope": 131.0, "yards": {}}]
    # Lengths alone: a card of them, with no par, index or tees.
    s.record_course_tees("Spyglass", CourseCard(name="Spyglass", par={}, index={}, lengths={"Red": (5200, 18)}))
    other = s.begin_round("r9", course="Spyglass", players={"Ann": None})
    _hit(s, "Ann", 500)
    s.end_round(other, complete=True)
    assert _drain(cl, cfg).sent == [other]
    assert api.puts[-1][2]["course_card"] == {"folder": None, "par": None, "index": None, "tees": [],
                                              "lengths": [{"tee": "Red", "yards": 5200, "holes": 18}]}


def test_a_round_goes_with_each_holes_layout_as_its_replay_is_drawn(tmp_path, api):
    """The tee, this round's pin, the designer's aim point and par of each hole played: what the cloud
    draws the hole's replay on (roundlocker_scoring.replay). A round quit before GSPro logged the layout
    still has the course's tee from an earlier round, and no pin (the cloud estimates it)."""
    cfg, s, cl = _booth(tmp_path, api)
    first = _round(s, 1)
    hole = {"played": True, "par": 4, "tee": [0.0, 1.0, 0.0], "pin": [3.0, 2.0, 380.0], "waypoint": [1.0, 1.0, 250.0]}
    s.record_hole_layout("Pebble", [hole], ts=60.0)
    quit_early = _round(s, 100_000)   # (far beyond the first round's layout: no pin of its own)
    elsewhere = s.begin_round("r9", course="Nowhere", players={"Ann": None})
    _hit(s, "Ann", 200_000, course="Nowhere")
    s.end_round(elsewhere, complete=True)
    _drain(cl, cfg)
    sent = {p[0]: p[2]["hole_layouts"] for p in api.puts}
    assert sent[first] == [{"hole": 1, "par": 4, "tee_box": None, "tee": [0.0, 0.0], "pin": [3.0, 380.0], "waypoint": [1.0, 250.0]}]
    assert sent[quit_early] == [{"hole": 1, "par": 4, "tee_box": None, "tee": [0.0, 0.0], "pin": None, "waypoint": [1.0, 250.0]}]
    assert sent[elsewhere] == []


def _jpeg(w, h, green=110):
    import io

    from PIL import Image

    b = io.BytesIO()
    Image.new("RGB", (w, h), (50, green, 60)).save(b, "JPEG")
    return b.getvalue()


def test_after_a_round_goes_each_holes_minimap_goes_if_the_cloud_wants_it(tmp_path, api):
    """The picture the cloud draws a hole's replay over: GSPro's minimap from the tee, with the ball
    and pin on it. The cloud says which it wants: none of the hole yet, or a larger one."""
    cfg, s, cl = _booth(tmp_path, api)
    s.record_hole_image("Pebble", 1, _jpeg(36, 72), (0.5, 0.9), (0.5, 0.1))
    s.record_hole_image("Pebble", 2, _jpeg(36, 72), (0.5, 0.9), (0.5, 0.1))   # (a hole the round didn't play: not sent)
    first = _round(s, 1)
    _drain(cl, cfg)
    [pic] = api.pictures
    # (grabbed before this round's session began? here the same session: this round's)
    assert (pic["course"], pic["hole"], pic["ball"], pic["pin"], pic["round_id"]) == ("Pebble", 1, [0.5, 0.9], [0.5, 0.1], first)
    _round(s, 500)
    _drain(cl, cfg)
    assert len(api.pictures) == 1   # (the cloud has it: not again)
    s.record_hole_image("Pebble", 1, _jpeg(36, 72, green=140), (0.5, 0.9), (0.5, 0.1), replace=True)
    _round(s, 700)
    _drain(cl, cfg)
    assert len(api.pictures) == 1   # (a new grab no sharper: the cloud keeps its own)
    s.record_hole_image("Pebble", 1, _jpeg(72, 144), (0.5, 0.9), (0.5, 0.1), replace=True)
    _round(s, 900)
    _drain(cl, cfg)
    assert len(api.pictures) == 2   # (a sharper one goes)
    assert not any(t == "cloud_hole_pictures" for (t,) in s.db.execute("SELECT name FROM sqlite_master"))


def test_a_picture_an_admin_removed_is_dropped_here_and_the_hole_grabbed_afresh(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    s.record_hole_image("Pebble", 1, _jpeg(36, 72), (0.5, 0.9), (0.5, 0.1))
    _round(s, 1)
    _drain(cl, cfg)
    assert len(api.pictures) == 1
    api.remove_picture("Pebble", 1)            # (wrong: an admin's ✕ on the site)
    _round(s, 500)
    _drain(cl, cfg)
    assert len(api.pictures) == 1              # (not sent back)
    assert not s.has_hole_image("Pebble", 1)   # (so the booth grabs it at the next tee there)
    s.record_hole_image("Pebble", 1, _jpeg(36, 72, green=140), (0.5, 0.9), (0.5, 0.1))
    _round(s, 900)
    _drain(cl, cfg)
    assert len(api.pictures) == 2 and api.kept[("pebble", 1)][1] == 36 * 72   # (the fresh grab, whatever its size)


def test_a_removed_picture_sent_anyway_is_dropped_too(tmp_path, api):
    """A cloud that removed it between the check and the send says so in its answer."""
    cfg, s, cl = _booth(tmp_path, api)
    s.record_hole_image("Pebble", 1, _jpeg(36, 72), (0.5, 0.9), (0.5, 0.1))
    _round(s, 1)
    _drain(cl, cfg)
    api.remove_picture("Pebble", 1)
    # (the check answers as if nothing were removed yet)
    api.hook = lambda req: httpx.Response(200, json={"send": [1], "drop": []}) if req.url.path.endswith("/check") else None
    _round(s, 500)
    _drain(cl, cfg)
    assert len(api.pictures) == 2 and not s.has_hole_image("Pebble", 1)


def test_a_cloud_that_doesnt_answer_the_check_holds_up_nothing(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    s.record_hole_image("Pebble", 1, _jpeg(36, 72), (0.5, 0.9), (0.5, 0.1))
    api.hook = lambda req: httpx.Response(502, text="<html>") if req.url.path.endswith("/check") else None
    first = _round(s, 1)
    _drain(cl, cfg)
    assert first in {p[0] for p in api.puts} and api.pictures == [] and s.has_hole_image("Pebble", 1)


def test_a_quit_round_doesnt_take_the_next_rounds_pin(tmp_path, api):
    """As the booth's own replay picks a layout: from any of the round's sessions, and none logged
    after the next round on the course began."""
    cfg, s, cl = _booth(tmp_path, api)
    quit_early = _round(s, 1)
    _round(s, 50)                                   # (played again: its layout is logged at its end)
    s.record_hole_layout("Pebble", [{"played": True, "par": 4, "pin": [9.0, 0.0, 390.0], "tee": [0.0, 0.0, 0.0]}], ts=60.0)
    _drain(cl, cfg)
    sent = {p[0]: p[2]["hole_layouts"] for p in api.puts}
    assert sent[quit_early][0]["pin"] is None       # (the later round's pin isn't this one's)


def test_a_round_too_big_goes_without_its_heaviest_optional_parts_the_tees_yards_last(monkeypatch):
    import gzip
    import json

    from commentator import cloud_rounds

    yards = {str(h): 300 + h for h in range(1, 19)}
    b = {"round": {"id": "r1"}, "shot_tracks": [], "lines": [],
         "course_card": {"par": {"1": 4}, "tees": [{"name": f"T{i}", "rating": 70.0, "slope": 120.0, "yards": yards}
                                                   for i in range(30)]}}
    whole = len(cloud_rounds._json(b))
    without = len(cloud_rounds._json(b | {"course_card": {**b["course_card"], "tees": [
        {k: v for k, v in t.items() if k != "yards"} for t in b["course_card"]["tees"]]}}))
    monkeypatch.setattr(cloud_rounds, "MAX_INFLATED", (whole + without) // 2)
    sent = json.loads(gzip.decompress(cloud_rounds.encode(b)))
    assert sent["course_card"]["tees"][0] == {"name": "T0", "rating": 70.0, "slope": 120.0}
    monkeypatch.setattr(cloud_rounds, "MAX_INFLATED", whole)
    assert json.loads(gzip.decompress(cloud_rounds.encode(b)))["course_card"]["tees"][0]["yards"] == yards


# ---- the `unanswered` league hint --------------------------------------------------------------------

L1, L2 = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"


def _hows(cfg, cl, hows):
    """What the server's last sync said of the hint's `how`s (cloud_leagues keeps it in setups.json)."""
    from pathlib import Path

    from commentator import cloud_leagues

    cloud_leagues._save(cloud_leagues.folder_for(Path(cfg.db_path).parent), cl.bound, {}, hows)


def _asked(s, u, outcome="undecided", **kw):
    from commentator import cloud_league

    cloud_league.keep(s.db, u, outcome, asked=[L2, L1], **kw)


def test_an_asked_unanswered_round_goes_up_with_the_hint_only_to_a_server_that_takes_it(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    old = _round(s, 1)
    _asked(s, old)
    _hows(cfg, cl, ["auto", "asked"])                         # (an older server)
    assert _drain(cl, cfg).sent == [old] and api.puts[0][2]["round"]["league"] is None
    new, decided = _round(s, 100), _round(s, 200)
    _asked(s, new)
    _asked(s, decided, "not_league", how="asked")
    _hows(cfg, cl, ["auto", "asked", "unanswered"])
    out = _drain(cl, cfg)
    assert out.sent == [new, decided]
    assert api.puts[1][2]["round"]["league"] == {"how": "unanswered", "asked": [L1, L2]}
    assert api.puts[2][2]["round"]["league"] == {"how": "asked", "league_id": None, "asked": [L1, L2]}   # (as ever)


def test_no_word_from_the_server_kept_sends_no_unanswered_hint(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    u = _round(s, 1)
    _asked(s, u)
    assert _drain(cl, cfg).sent == [u] and api.puts[0][2]["round"]["league"] is None


def test_a_rolled_back_server_refusing_the_hint_gets_the_round_once_more_without_it_and_no_more_this_run(
        tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    a, b = _round(s, 1), _round(s, 100)
    for u in (a, b):
        _asked(s, u)
    _hows(cfg, cl, ["auto", "asked", "unanswered"])
    pace = cloud_rounds.Pace()
    api.answers = [_refusal(HOW)]   # (pydantic's loc for a `how` it doesn't know)
    out = _drain(cl, cfg, pace=pace)
    assert out.sent == [a, b] and out.waiting == 0
    assert [p[0] for p in api.puts] == [a, a, b]
    assert api.puts[0][2]["round"]["league"]["how"] == "unanswered"
    assert api.puts[1][2]["round"]["league"] is None and api.puts[2][2]["round"]["league"] is None
    assert {k: v for k, v in api.puts[0][2].items() if k != "round"} == \
        {k: v for k, v in api.puts[1][2].items() if k != "round"}   # (the same round, but for the hint)
    assert _upload(cfg, a)["error"] is None and pace.unanswered_refused


def _refusal(*locs, error="invalid_body"):
    """The API's 422 for a round body, naming the parts it refused (`fields`)."""
    return httpx.Response(422, json={"error": error, "action": "fix", "message": "not a round",
                                     "fields": [{"loc": list(loc), "msg": "no"} for loc in locs]})


HOW = ("round", "league", "how")


def test_the_resend_without_the_hint_is_once_and_a_refusal_of_it_is_the_rounds(tmp_path, api):
    cfg, s, cl = _booth(tmp_path, api)
    u, plain = _round(s, 1), _round(s, 100)
    _asked(s, u)
    _hows(cfg, cl, ["auto", "asked", "unanswered"])
    api.answers = [_refusal(HOW), _refusal(("shots", 0, "carry"))]
    pace = cloud_rounds.Pace()
    out = _drain(cl, cfg, pace=pace)
    assert out.sent == [plain] and out.waiting == 1 and len(api.puts) == 3   # (u twice, then the next)
    assert api.puts[1][2]["round"]["league"] is None and pace.unanswered_refused
    assert "not a round" in _upload(cfg, u)["error"] and _upload(cfg, u)["tries"] == 1
    # (a round with no unanswered hint refused: refused as ever, never sent again here)
    v = _round(s, 300)
    api.answers = [_refusal(HOW)]
    out = _drain(cl, cfg, pace=pace)
    assert out.sent == [] and [p[0] for p in api.puts[3:]] == [v] and "not a round" in _upload(cfg, v)["error"]


@pytest.mark.parametrize("answer", [
    _refusal(("shots", 0, "carry")),                          # (another part of the round: its own refusal)
    _refusal(("round", "leagues")),                           # (not the hint, whatever it starts with)
    httpx.Response(422, json={"error": "invalid_body", "action": "fix", "message": "not a round"}),   # (no fields)
    _refusal(HOW, error="unsupported_format"),                # (another code)
    _refusal(HOW, error="body_too_large"),
])
def test_a_refusal_that_isnt_of_the_hint_is_the_rounds_own_and_the_hint_goes_on(tmp_path, api, answer):
    cfg, s, cl = _booth(tmp_path, api)
    u, later = _round(s, 1), _round(s, 100)
    for r in (u, later):
        _asked(s, r)
    _hows(cfg, cl, ["auto", "asked", "unanswered"])
    api.answers = [answer]
    pace = cloud_rounds.Pace()
    _drain(cl, cfg, pace=pace)
    assert [p[0] for p in api.puts].count(u) == 1 and not pace.unanswered_refused   # (one PUT: no resend)
    assert all(p[2]["round"]["league"] == {"how": "unanswered", "asked": [L1, L2]} for p in api.puts)
    assert [p[0] for p in api.puts] == [u, later] and _upload(cfg, u)["error"]   # (the next goes on, hint and all)
    third = _round(s, 200)
    _asked(s, third)
    assert _drain(cl, cfg, pace=pace).sent == [third]
    assert api.puts[-1][2]["round"]["league"] == {"how": "unanswered", "asked": [L1, L2]}


def test_a_setups_file_that_cant_be_read_just_now_leaves_the_last_word_this_run_had(tmp_path, api, monkeypatch):
    from commentator import cloud_leagues

    cfg, s, cl = _booth(tmp_path, api)
    _hows(cfg, cl, ["auto", "asked", "unanswered"])
    pace = cloud_rounds.Pace()
    _drain(cl, cfg, pace=pace)
    assert pace.hint_unanswered
    real = cloud_leagues.hint_hows
    monkeypatch.setattr(cloud_leagues, "hint_hows", lambda logs, bound: None)   # (held open as it's replaced)
    u = _round(s, 1)
    _asked(s, u)
    assert _drain(cl, cfg, pace=pace).sent == [u] and pace.hint_unanswered
    assert api.puts[-1][2]["round"]["league"]["how"] == "unanswered"
    monkeypatch.setattr(cloud_leagues, "hint_hows", real)
    _hows(cfg, cl, ["auto", "asked"])
    _drain(cl, cfg, pace=pace)
    assert not pace.hint_unanswered


def test_hint_hows_tells_a_file_it_cant_read_from_none(tmp_path, api, monkeypatch):
    from pathlib import Path

    from commentator import cloud_leagues

    cfg, s, cl = _booth(tmp_path, api)
    logs = Path(cfg.db_path).parent
    assert cloud_leagues.hint_hows(logs, cl.bound) == {"auto", "asked"}   # (none kept)
    _hows(cfg, cl, ["auto", "asked", "unanswered"])
    assert cloud_leagues.hint_hows(logs, cl.bound) == {"auto", "asked", "unanswered"}
    real = Path.read_text

    def held(self, *a, **kw):
        if self.name == cloud_leagues.SETUPS:
            raise PermissionError("held open")
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "read_text", held)
    assert cloud_leagues.hint_hows(logs, cl.bound) is None


def test_a_source_checkout_s_version_has_its_commit(monkeypatch, tmp_path):
    # (its package version stays put across `git pull`: an update there resets refusals too)
    import subprocess

    from commentator import updater

    monkeypatch.setattr(updater, "current_version", lambda: "0.1.0")
    monkeypatch.setattr(cloud_rounds, "__file__", str(tmp_path / "commentator" / "cloud_rounds.py"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "abc123\n", ""))
    assert cloud_rounds._version.__wrapped__() == "0.1.0"   # (an installed copy: no checkout)
    (tmp_path / ".git").mkdir()
    assert cloud_rounds._version.__wrapped__() == "0.1.0+abc123"

    def no_git(*a, **k):
        raise FileNotFoundError("git")
    monkeypatch.setattr(subprocess, "run", no_git)
    assert cloud_rounds._version.__wrapped__() == "0.1.0"


def test_each_players_card_carries_their_own_penalty_strokes(tmp_path, api):
    """The store keeps no player's own penalty count, so the body works it out as the booth counts a
    side's: a gap in a ball's stroke numbers on a scored hole (an OB re-tee, a drop from water, a putt
    from the fringe into it), but not a gap next to the green (a stroke the record lacks), a mulligan's,
    one on a hole left unfinished or one whose strokes weren't all read. A team ball's card has none."""
    cfg, s, cl = _booth(tmp_path, api)
    u = s.begin_round("r1", course="Pebble", players={"Ann": None, "Bo": None, "Cy": None})
    strokes = [("Ann", "Hole 1", 1, "tee", "fairway", 0, 0), ("Ann", "Hole 1", 3, "tee", "fairway", 0, 0),  # OB
               ("Ann", "Hole 2", 1, "tee", "rough", 0, 0), ("Ann", "Hole 2", 2, "rough", "rough", 1, 0),  # mulligan
               ("Ann", "Hole 2", 2, "rough", "green", 0, 0), ("Ann", "Hole 2", 4, "green", None, 0, 1),   # lacks one
               ("Ann", "Hole 3", 1, "tee", "fringe", 0, 0), ("Ann", "Hole 3", 2, "fringe", "water", 0, 1),
               ("Ann", "Hole 3", 4, "rough", "green", 0, 0),                                       # putt into water
               ("Ann", "Hole 4", 1, "tee", "rough", 0, 0), ("Ann", "Hole 4", None, "rough", "rough", 0, 0),
               ("Ann", "Hole 4", 3, "rough", "green", 0, 0),                                         # unread
               ("Ann", "Hole 5", 1, "tee", "rough", 0, 0), ("Ann", "Hole 5", 3, "tee", "rough", 0, 0),  # unfinished
               ("Bo", "Hole 1", 1, "tee", "fairway", 0, 0), ("Bo", "Hole 1", 2, "fairway", "fairway", 0, 0),
               ("Bo", "Hole 1", 4, "fairway", "green", 0, 0),                                       # water
               ("Cy", "Hole 1", 1, "tee", "fairway", 0, 0), ("Cy", "Hole 1", 3, "fairway", "green", 0, 0)]
    for at, (who, hole, n, before, after, mull, putt) in enumerate(strokes, 1):
        sid = _hit(s, who, at)
        s.db.execute("UPDATE shots SET hole = ?, shot_number = ?, lie_before = ?, lie_after = ?, mulligan = ?,"
                     " is_putt = ?, shared_ball = ? WHERE id = ?",
                     (hole, n, before, after, mull, putt, int(who == "Cy"), sid))
    s.end_round(u, complete=False)
    cards = {"Ann": '{"1": 4, "2": 4, "3": 5, "4": 4}', "Bo": '{"1": 4}', "Cy": '{"1": 3}'}
    for name, scores in cards.items():
        s.db.execute("INSERT INTO player_rounds (session_id, ended_at, round_uuid, player, slot_id, fmt, scores)"
                     " VALUES (?, 9, ?, ?, (SELECT slot_id FROM round_slots WHERE round_uuid = ? AND name = ?), ?, ?)",
                     (s.session_id, u, name, u, name, "scramble" if name == "Bo" else None, scores))
    s.db.commit()
    slot = {r[0]: r[1] for r in s.db.execute("SELECT name, slot_id FROM round_slots WHERE round_uuid = ?", (u,))}

    def penalties():
        return {n: c["penalties"] for n in slot for c in cloud_rounds.body(s.db, u)[0]["player_rounds"]
                if c["slot_id"] == slot[n]}
    assert penalties() == {"Ann": 2, "Bo": None, "Cy": None}
    s.db.execute("UPDATE player_rounds SET fmt = NULL WHERE player = 'Bo'")
    s.db.commit()
    assert penalties()["Bo"] == 1
    # a stroke read past the hole's score (misread, from another hole), or a card with no hole scored
    s.db.execute("UPDATE player_rounds SET scores = '{\"1\": 3}' WHERE player = 'Bo'")
    s.db.execute("UPDATE player_rounds SET scores = '{}' WHERE player = 'Ann'")
    s.db.commit()
    assert penalties() == {"Ann": None, "Bo": 0, "Cy": None}
