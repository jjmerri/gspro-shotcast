"""A pytest plugin (pyproject's addopts: -p tests.cloud_isolation): every test sees its own empty
RoundLocker Cloud folder, so a paired development machine's pairing never turns a test into a paired
run (commentator.cloud.root), starts unpaired (commentator.cloud.startup), and never reads the keys
in this checkout's own .env (commentator.dotenv.CODE_ENV), paired or not."""
import pytest


@pytest.fixture(autouse=True)
def _own_cloud_root(tmp_path_factory, monkeypatch):
    monkeypatch.setattr("commentator.cloud.TEST_ROOT", tmp_path_factory.mktemp("roundlocker-cloud"))
    monkeypatch.setattr("commentator.cloud.startup", None)
    # (nor does a test load, report or seed a profile from the keys in this checkout's own .env)
    monkeypatch.setattr("commentator.dotenv.CODE_ENV", tmp_path_factory.mktemp("shotcast-code") / ".env")
    monkeypatch.setattr("commentator.cloud.ENABLED", True)   # (off in the app for now: the tests are of it on)
    monkeypatch.delenv("SHOTCAST_CLOUD_PREVIEW", raising=False)
    monkeypatch.delenv("ROUNDLOCKER_CLOUD_PREVIEW", raising=False)
    # (nor does a tray started in a test use, or move, this machine's own app folders: tray.migrate)
    base = tmp_path_factory.mktemp("app-base")
    monkeypatch.setattr("commentator.cloud.root_base", lambda: base)
    monkeypatch.setenv("LOCALAPPDATA", str(base))
