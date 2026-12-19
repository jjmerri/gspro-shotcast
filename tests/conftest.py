import sys
import types
import webbrowser

import pytest


@pytest.fixture(autouse=True)
def _no_browser(monkeypatch):
    """No test opens a browser tab on the machine running them."""
    monkeypatch.setattr(webbrowser, "open", lambda *a, **kw: True)


@pytest.fixture(autouse=True)
def _no_registry_moves(monkeypatch):
    """The rename's registry moves (tray.migrate) only ever touch a test's fake winreg: never the
    settings or Start with Windows value of an installed app on a Windows PC running the tests."""
    from commentator import tray

    for name in ("migrate_settings", "migrate_run_value"):
        def guarded(*a, _real=getattr(tray, name), **kw):
            if sys.modules.get("winreg") is None or isinstance(sys.modules["winreg"], types.ModuleType):
                return False   # (the real registry)
            return _real(*a, **kw)
        monkeypatch.setattr(tray, name, guarded)


@pytest.fixture(autouse=True)
def _no_desktop_windows(monkeypatch):
    """Screen grabs in tests are fakes: the desktop's real windows (on a Windows runner, with no GSPro
    up) mustn't black them out. A test of the masking sets its own."""
    from commentator import winshot

    monkeypatch.setattr(winshot, "coverage", lambda _title: None)
