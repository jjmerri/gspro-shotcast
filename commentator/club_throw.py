"""GSPro's club throw (Shift+C): the golfer on screen hurls the club. GSPro writes nothing about it to
its log, its round file or its database (checked on 4.2.1), so the booth watches the keys instead:
Shift+C pressed while GSPro's own window has the keyboard.

A capital C typed into a name field is Shift+C too, so a press only counts once nothing else was
typed around it (ThrowFilter). Windows only: GetAsyncKeyState, polled from a thread, needs no hook
and no message loop, and reads the keys whichever window has them."""
import ctypes
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterable

log = logging.getLogger(__name__)

VK_SHIFT = 0x10
VK_C = 0x43
# Keys that mean someone's typing: letters, digits and the space bar.
TYPING_KEYS = (0x20, *range(0x30, 0x3A), *range(0x41, 0x5B))
POLL_SECONDS = 0.025
UNITY_CLASS = "UnityWndClass"


class ThrowFilter:
    """Tells a club throw from typing. Fed the keys held down at each poll (`feed`), it reports each
    Shift+C pressed with GSPro in front once TYPING_GAP has passed with no other key typed either
    side of it."""

    TYPING_GAP = 1.0   # seconds clear of any other typed key, before and after the press

    def __init__(self) -> None:
        self._held: frozenset[int] = frozenset()
        self._pending: list[float] = []
        self._typed: list[float] = []   # when another typing key went down, recent ones only

    def feed(self, now: float, held: Iterable[int], gspro_in_front: Callable[[], bool],
             on_down: Callable[[float], None] | None = None) -> list[float]:
        """`held`: the keys down now. `gspro_in_front` is asked only when C goes down with Shift held;
        `on_down(now)` is told of each such press straight away, before it's confirmed. Returns the
        presses confirmed as throws by now (their times)."""
        held = frozenset(held)
        for key in held - self._held:
            if key == VK_C and VK_SHIFT in held and gspro_in_front():
                self._pending.append(now)
                if on_down is not None:
                    on_down(now)
            elif key in TYPING_KEYS:
                self._typed.append(now)
        self._held = held
        self._typed = [t for t in self._typed if now - t <= 3 * self.TYPING_GAP]
        due = [t for t in self._pending if now - t >= self.TYPING_GAP]
        self._pending = [t for t in self._pending if now - t < self.TYPING_GAP]
        return [t for t in due if not any(abs(t - typed) <= self.TYPING_GAP for typed in self._typed)]


def _gspro_in_front(title: str) -> bool:
    """GSPro's own (Unity) window has the keyboard: not a browser tab or folder with GSPro in its name."""
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    cls = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(hwnd, cls, 64)
    if cls.value != UNITY_CLASS:
        return False
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return title.lower() in buf.value.lower()


class ThrowWatcher:
    """Polls the keyboard on a daemon thread and calls `on_throw(at)` (from that thread) for each club
    throw, `at` being when Shift+C went down (time.monotonic); `on_down(at)` as it goes down, before
    it's confirmed. Does nothing off Windows."""

    def __init__(self, window_title: str, on_throw: Callable[[float], None],
                 on_down: Callable[[float], None] | None = None) -> None:
        self.window_title = window_title
        self.on_throw = on_throw
        self.on_down = on_down
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def available() -> bool:
        return sys.platform == "win32"

    def start(self) -> bool:
        if not self.available() or self._thread is not None:
            return False
        self._thread = threading.Thread(target=self._run, name="club-throw-keys", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        state = ctypes.windll.user32.GetAsyncKeyState
        keys = (VK_SHIFT, VK_C, *TYPING_KEYS)
        filt = ThrowFilter()
        in_front = lambda: _gspro_in_front(self.window_title)   # noqa: E731
        failing = False
        while not self._stop.wait(POLL_SECONDS):
            try:
                held = [k for k in keys if state(k) & 0x8000]
                for at in filt.feed(time.monotonic(), held, in_front, self.on_down):
                    self.on_throw(at)
                failing = False
            except Exception:
                if not failing:   # once per run of failures, not 40 times a second
                    log.exception("Club throw: couldn't read the keyboard")
                failing = True
