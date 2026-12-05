import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, UnidentifiedImageError
import pytest

from commentator import cloud
from commentator.config import ScreenConfig
from commentator.screen import Screen, booth_screen
from tools import fake_gspro_round as fake


def test_unset_frame_uses_normal_screen(monkeypatch):
    monkeypatch.delenv("SHOTCAST_FIXTURE_FRAME", raising=False)
    assert type(booth_screen(ScreenConfig())) is Screen


def test_published_pixels_replace_desktop_even_when_broken(tmp_path, monkeypatch):
    path = tmp_path / "frame.png"
    monkeypatch.setenv("SHOTCAST_FIXTURE_FRAME", str(path))
    screen = booth_screen(ScreenConfig(capture="window"))
    monkeypatch.setattr(Screen, "_window_frame", lambda self: pytest.fail("captured a real window"))
    monkeypatch.setattr(Screen, "_sct_grab", lambda *a: pytest.fail("captured the desktop"))
    region = screen.region("club")
    fake.show(path, Image.new("RGB", (640, 360), "red"))
    assert screen.view_size() == (640, 360)
    assert screen.grab_regions(["club"])["club"].getpixel((0, 0)) == (255, 0, 0)
    fake.show(path, Image.new("RGB", (640, 360), "blue"))
    assert screen.grab_boxes(["club"])["club"].getpixel((0, 0)) == (0, 0, 255)
    for error in (FileNotFoundError, UnidentifiedImageError):
        if error is FileNotFoundError:
            path.unlink()
        else:
            path.write_bytes(b"partial frame")
        for read in (screen.setup_frame, lambda: screen.grab(region), lambda: screen.grab_boxes(["club"]),
                     lambda: screen.grab_regions(["club"]), lambda: screen.burst(region, 2, 0)):
            with pytest.raises(error):
                read()


def test_staging_is_fail_closed_before_inputs(tmp_path):
    # No active profile lookup or preview switch in this test.
    origin = "https://staging.invalid"
    prof = cloud.Profile(tmp_path, {"bay_id": "test"}, (origin, "tenant", "device"))
    policy = {"origin": origin, "tenant": "tenant", "bay": "id:test"}
    cfg = fake.local_config(tmp_path / "fake-gspro-input", 1234, "test")
    prof.config.write_text(json.dumps(cfg))
    for changed in ({"origin": "https://other.invalid"}, {"tenant": "other"}, {"bay": "id:live"}):
        with pytest.raises(ValueError, match="allowlisted"):
            fake.check_target(prof, policy | changed, 1, 1)
    for budget in [(None, None), (2, 1), (1, 2)]:
        with pytest.raises(ValueError, match="budgets"):
            fake.check_target(prof, policy, *budget)
    fake.check_target(prof, policy, 1, 1)
    prof.logs.mkdir()
    db = sqlite3.connect(prof.db)
    try:
        db.executescript("CREATE TABLE round_records (uuid, kind, state); CREATE TABLE cloud_uploads (uuid, revision);")
        assert fake.staging_inputs(prof) == tmp_path / "fake-gspro-input"
        db.execute("INSERT INTO round_records VALUES ('another', 'round', 'finished')")
        db.commit()
        with pytest.raises(ValueError, match="pending upload"):
            fake.staging_inputs(prof)
    finally:
        db.close()
    cfg["source"]["gspro_log"] = str(tmp_path / "real-simulator/Player.log")
    prof.config.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="dedicated"):
        fake.staging_inputs(prof)
    assert not (tmp_path / "fake-gspro-input").exists()


@pytest.mark.slow
def test_solo_drive_through_real_booth(tmp_path):
    pytest.importorskip("rapidocr", reason="real booth pixels need the capture extra")
    pytest.importorskip("onnxruntime")
    text = "Alex finds the rough off the tee."

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/api/chat":
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request["model"] == "fixture"
            answer = json.dumps({"lines": [{"speaker": "pbp", "text": text}]})
            body = json.dumps({"message": {"content": answer}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    work = tmp_path / "booth"
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        thread = threading.Thread(target=model.serve_forever)
        thread.start()
        try:
            rid = fake.main(["--work-dir", str(work), "--model", "fixture", "--ollama-port", str(model.server_port)])
        finally:
            model.shutdown()
            thread.join()
    assert fake.rows(work / "logs/season.db", "SELECT text FROM lines WHERE record_uuid=? "
                     "AND kind='shot' AND aired_at IS NOT NULL", (rid,)) == [(text,)]
