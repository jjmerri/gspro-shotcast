"""The tray's Test the booth window and its Set up the AI booth wizard (booth_check, booth_presets).

Both are Tk windows on the Ui's thread; the slow work (the test's calls, a key's check) runs on a
thread of its own and hands its results back with Ui.call.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import booth_check, booth_presets
from .config import azure_region_name
from .settings_files import env_value, set_env

log = logging.getLogger(__name__)

MARKS = {True: ("\u2714", "#1e7e34"), False: ("\u2716", "#b02a37"), None: ("\u2022", "#555")}
LINK = "#0a58ca"


def _center(ui, w) -> None:
    w.update_idletasks()
    w.geometry(f"+{max(0, (w.winfo_screenwidth() - w.winfo_reqwidth()) // 2)}"
               f"+{max(0, (w.winfo_screenheight() - w.winfo_reqheight()) // 4)}")
    w.attributes("-topmost", True)
    w.focus_force()
    w.after(1500, lambda: w.winfo_exists() and w.attributes("-topmost", False))


def _link(parent, text: str, url: str):
    from tkinter import ttk

    lbl = ttk.Label(parent, text=text, foreground=LINK, cursor="hand2")
    lbl.bind("<Button-1>", lambda _: webbrowser.open(url))
    return lbl


def _alive(w) -> bool:
    try:
        return w is not None and bool(w.win.winfo_exists())
    except Exception:
        return False


def open_test(ui, tray, fresh: bool = False) -> None:
    """Test the booth (on any thread). `fresh`: a new test even with one open (after a new setup)."""
    def go():
        current = getattr(ui, "booth_test", None)
        if fresh and _alive(current):
            current.close()   # (its test, if still running, stops before its next sound)
        elif _alive(current):
            current.win.lift()
            current.win.focus_force()
            return
        ui.booth_test = TestWindow(ui, tray)
    ui.call(go)


BOOTH_WORD_S = 45   # (how long the test waits for a starting booth to say whether a round is on)


def open_setup(ui, tray) -> None:
    """Set up the AI booth (on any thread)."""
    if hasattr(tray, "reread_files") and (why := tray.reread_files()):   # (what it shows: the files' now)
        tray.info(f"Set up the AI booth can't open: {why}")
        return

    def go():
        current = getattr(ui, "booth_setup", None)
        if _alive(current):
            current.win.lift()
            current.win.focus_force()
            return
        ui.booth_setup = SetupWizard(ui, tray)
    ui.call(go)


def _scrolling(ui, parent, width: int, height: int, pady=0, padding=0):
    """A frame in `parent`, in an area that scrolls once its contents outgrow it."""
    import tkinter as tk
    from tkinter import ttk

    outer = ttk.Frame(parent)
    outer.pack(fill="both", expand=True, pady=pady)
    canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0, width=ui.px(width), height=ui.px(height))
    try:
        canvas.configure(background=ttk.Style().lookup("TFrame", "background") or canvas.cget("background"))
    except tk.TclError:
        pass
    bar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
    rows = ttk.Frame(canvas, padding=padding)
    item = canvas.create_window((0, 0), window=rows, anchor="nw")
    canvas.configure(yscrollcommand=bar.set)
    rows.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(item, width=e.width))

    def wheel(e):
        if canvas.yview() != (0.0, 1.0):
            canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")
    outer.bind("<Enter>", lambda _: canvas.bind_all("<MouseWheel>", wheel))
    outer.bind("<Leave>", lambda _: canvas.unbind_all("<MouseWheel>"))
    canvas.pack(side="left", fill="both", expand=True)
    bar.pack(side="right", fill="y")
    return rows


class TestWindow:
    """Each model tried once and each voice heard, a line per check with what to do about a failure."""

    def __init__(self, ui, tray) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.ui, self.tray = ui, tray
        self.paired = getattr(tray, "cloud", None) is not None
        self.win = w = tk.Toplevel(ui.root)
        w.title("Test the booth")
        w.minsize(ui.px(560), ui.px(300))
        f = ttk.Frame(w, padding=ui.px(14))
        f.pack(fill="both", expand=True)
        intro = ("Plays a test tone through this PC's speakers. The booth's models and voices are "
                 "RoundLocker Cloud's while this PC is paired." if self.paired else
                 "Tries each model the booth uses once, then has both commentators say a line through "
                 "this PC's speakers (turn them up). It costs a fraction of a cent.")
        ttk.Label(f, text=intro, wraplength=ui.px(540), justify="left").pack(anchor="w")
        # The footer first, so it keeps its place at the bottom however many results come in above it.
        bar = ttk.Frame(f)
        bar.pack(side="bottom", fill="x", pady=(ui.px(12), 0))
        ttk.Button(bar, text="Close", command=self.close).pack(side="right")
        w.protocol("WM_DELETE_WINDOW", self.close)
        self.again = ttk.Button(bar, text="Test again", command=self.start)
        self.again.pack(side="right", padx=ui.px(6))
        if not self.paired:
            ttk.Button(bar, text="Set up the AI booth...", command=lambda: open_setup(ui, tray)).pack(side="left")
        self.heard = ttk.Frame(f)
        self.heard.pack(side="bottom", fill="x")
        self.status = ttk.Label(f, text="", wraplength=ui.px(540), justify="left")
        self.status.pack(side="bottom", anchor="w", pady=(ui.px(10), 0))
        self.rows = self._scrolling(f)
        self.rows.columnconfigure(1, weight=1)
        self.n = 0
        self.run = 0          # the test under way; one from an earlier run (or a closed window) is dropped
        self.closed = False
        _center(ui, w)
        self.start()

    def _scrolling(self, parent):
        """The results' frame, in an area that scrolls once they outgrow it."""
        return _scrolling(self.ui, parent, 540, 300, pady=(self.ui.px(10), 0))

    def close(self) -> None:
        self.closed = True
        self.win.destroy()

    def _clear(self) -> None:
        for frame in (self.rows, self.heard):
            for child in frame.winfo_children():
                child.destroy()
        self.n = 0

    def round_status(self) -> tuple[bool | None, bool]:
        """Whether the booth is in a round (None: not known), and whether this tray's own booth is up,
        whose word (since it started: not an earlier booth's) is then needed."""
        booth = getattr(self.tray, "booth", None)
        up = getattr(booth, "state", None) in ("starting", "running")
        return self.tray.round_in_progress(since=getattr(booth, "launched", None) if up else None), up

    def in_round(self) -> bool | None:
        """Whether the booth is in a round; with its own booth up, not knowing counts as yes (it says every
        few seconds, so it's starting, or can't write it)."""
        now, up = self.round_status()
        return True if now is None and up else now

    def start(self) -> None:
        if self.round_status()[0]:
            self._clear()
            self.status.configure(text="A round is in progress: test the booth between rounds, so the "
                                       "test lines don't talk over it.")
            return
        self._clear()
        self.run += 1
        token = self.run
        self.gaps = []
        if not self.paired and (why := self.tray.reread_files()):   # (as a booth starting now would)
            name = why.split(" ", 1)[0]   # (.env or config.yaml)
            self.add(booth_check.Result(name, False, why))
            self.status.configure(text=f"Fix {name} (or Set up the AI booth again), then Test again.",
                                  foreground=MARKS[False][1])
            return
        self.again.configure(state="disabled")
        cfg = self.tray.cfg
        if not self.paired:
            gaps = booth_check.missing(cfg)
            self.gaps = [n for n in gaps if n.required]
            for need in gaps:
                self.add(booth_check.Result(
                    f"{need.name} key", False if need.required else None,
                    f"{need.key} isn't set: the booth uses it for {', '.join(need.uses)}"
                    + ("." if need.required else " (optional)."),
                    key=need.key, url=booth_check.KEY_URLS.get(need.key)))
        self.status.configure(text="Testing\u2026", foreground="")

        def stale() -> bool:
            return self.closed or self.run != token

        def report(r):
            self.ui.call(lambda: None if stale() else self.add(r))

        def work():
            outside = getattr(self.tray, "outside_booth", lambda: False)()   # (asked now: one may start or stop)
            if outside is not False:
                r = booth_check.Result(
                    "Another booth is running" if outside else "Couldn't check for another booth",
                    False, ("RoundLocker is also running outside this tray, and the test can't tell if that booth "
                            "is mid-round. Stop it (or test from where it runs: roundlocker test-booth), then Test "
                            "again.") if outside else ("Windows didn't say whether RoundLocker is also running "
                            "outside this tray (whose rounds the test can't see): Test again in a moment."))
                report(r)
                self.ui.call(lambda: None if stale() else self.done([r]))
                return
            # A booth just (re)started says whether a round is on within seconds of starting: wait for it.
            until = time.monotonic() + BOOTH_WORD_S
            while (said := self.round_status()) == (None, True) and time.monotonic() < until and not stale():
                self.ui.call(lambda: None if stale() else self.status.configure(
                    text="Waiting for the booth to start…"))
                time.sleep(1)
            if stale():
                return
            if said[0] is not False and said[1]:
                r = booth_check.Result("The booth", None, booth_check.ROUND_STARTED if said[0] else
                                       "It hasn't said whether a round is on (still starting, or it can't "
                                       "write to its log folder): Test again in a moment.",
                                       extra={"interrupted": True})
                report(r)
                self.ui.call(lambda: None if stale() else self.done([r]))
                return
            self.ui.call(lambda: None if stale() else self.status.configure(text="Testing\u2026"))
            try:
                results = asyncio.run(booth_check.test(cfg, report, paired=self.paired, cancelled=stale,
                                                       in_round=self.in_round))
            except Exception as e:
                log.exception("Test the booth failed")
                results = [booth_check.Result("The test", False, f"It stopped: {e}")]
                report(results[0])
            log.info("Test the booth: %s", "; ".join(f"{r.title}: {r.ok}" for r in results))
            self.ui.call(lambda: None if stale() else self.done(results))
        threading.Thread(target=work, name="test-booth", daemon=True).start()

    def add(self, r) -> None:
        from tkinter import ttk

        mark, colour = MARKS[r.ok]
        row = self.n
        self.n += 2
        ttk.Label(self.rows, text=mark, foreground=colour, font=("Segoe UI", 11, "bold")).grid(
            row=row, column=0, sticky="nw", padx=(0, self.ui.px(8)), pady=(self.ui.px(4), 0))
        ttk.Label(self.rows, text=r.title, font=("Segoe UI", 10, "bold"), wraplength=self.ui.px(500),
                  justify="left").grid(row=row, column=1, sticky="w", pady=(self.ui.px(4), 0))
        below = ttk.Frame(self.rows)
        below.grid(row=row + 1, column=1, sticky="w")
        ttk.Label(below, text=r.detail, wraplength=self.ui.px(500), justify="left",
                  foreground="#333" if r.ok is not False else colour).pack(anchor="w")
        links = ttk.Frame(below)
        links.pack(anchor="w")
        if r.key and not self.paired:
            ttk.Button(links, text="Add or fix the key...", command=lambda: self.tray.settings("API keys")).pack(
                side="left", pady=(self.ui.px(2), 0))
        if r.url:
            _link(links, "Open the page to fix it" if r.ok is False else "Get one", r.url).pack(
                side="left", padx=(self.ui.px(8), 0))

    def done(self, results) -> None:
        from tkinter import ttk

        self.again.configure(state="normal")
        failed = [r for r in results if r.ok is False] or self.gaps
        sounded = any(r.extra.get("spoke") or r.extra.get("chime") for r in results)
        if any(r.extra.get("interrupted") for r in results):
            self.status.configure(
                text=("Fix the \u2716 lines above (each says how); the" if failed else "The")
                + " test stopped for a round: Test again between rounds.",
                foreground=MARKS[False if failed else None][1])
            return
        if failed:
            self.status.configure(text="The booth isn't ready: fix the \u2716 lines above (each says how), then "
                                       "Test again.", foreground=MARKS[False][1])
        else:
            self.status.configure(text="Everything answered.", foreground=MARKS[True][1])
        if not sounded:
            return
        spoke = any(r.extra.get("spoke") for r in results)
        ttk.Label(self.heard, text="Did you hear both commentators?" if spoke else "Did you hear the chime?").pack(
            side="left", pady=(self.ui.px(8), 0))
        def answer(yes: bool) -> None:
            for child in self.heard.winfo_children():
                child.destroy()
            if yes:
                ttk.Label(self.heard, text="Great: the booth's sound is set." if not failed else
                          "Good: the sound works. Fix the rest above and test again.").pack(anchor="w")
            else:
                ttk.Label(self.heard, text=booth_check.NOT_HEARD, wraplength=self.ui.px(540),
                          justify="left").pack(anchor="w")
        ttk.Button(self.heard, text="No", command=lambda: answer(False)).pack(side="right", pady=(self.ui.px(8), 0))
        ttk.Button(self.heard, text="Yes", command=lambda: answer(True)).pack(
            side="right", padx=self.ui.px(6), pady=(self.ui.px(8), 0))


class SetupWizard:
    """Choose which models write the lines and whose voices say them, add those keys (each with a
    Check and where to get it), save, then test."""

    def __init__(self, ui, tray) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.ui, self.tray, self.home = ui, tray, tray.home
        from . import dotenv

        env_path = dotenv.beside_config(self.home / "config.yaml")
        self.env_text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        self.drafts: dict[str, str] = {}
        self.checking: dict[str, object] = {}
        self.results: dict[str, Any] = {}   # (each key's Check verdict, cleared when what it checked changes)
        cfg = tray.cfg
        self.text = tk.StringVar(value=current_text(cfg))
        self.voice = tk.StringVar(value=cfg.tts.provider if cfg.tts.provider in {v.id for v in self.voices()}
                                  else "openai")
        self.region = tk.StringVar(value=cfg.tts.azure_region or "")
        self.region.trace_add("write", lambda *_: self._clear("AZURE_SPEECH_KEY"))
        self.keys: dict[str, Any] = {}
        self.win = w = tk.Toplevel(ui.root)
        w.title("Set up the AI booth")
        w.minsize(ui.px(600), ui.px(420))
        # (the bar first, so it keeps its place when the page is taller than the window)
        self.bar = ttk.Frame(w, padding=(ui.px(14), 0, ui.px(14), ui.px(14)))
        self.bar.pack(side="bottom", fill="x")
        self.body = _scrolling(ui, w, 600, 460, padding=ui.px(14))
        self.choose()
        _center(ui, w)

    @staticmethod
    def voices():
        return [v for v in booth_presets.VOICES if v.id != "kokoro" or booth_presets.kokoro_ready()]

    def _reset(self) -> None:
        # (keys typed so far are kept, by name, for when the page comes round again: Back, then Next)
        self.drafts.update({k: v.get() for k, v in getattr(self, "keys", {}).items()})
        self.body.master.yview_moveto(0)   # (the scrolling area: each page from its top)
        for frame in (self.body, self.bar):
            for child in frame.winfo_children():
                child.destroy()

    def choose(self) -> None:
        from tkinter import ttk

        self._reset()
        px = self.ui.px
        b = self.body
        ttk.Label(b, text="The booth needs two things: models that write the lines, and voices that say "
                          "them. Each comes from a service with its own API key (paid by use: a round costs "
                          "cents), or runs on this PC for free.", wraplength=px(580), justify="left").pack(anchor="w")
        _link(b, "Compare the setups (costs, quality, speed)", booth_presets.SETUPS_DOC).pack(anchor="w", pady=(px(4), 0))
        for title, presets, var in (("Who writes the lines", booth_presets.TEXT, self.text),
                                    ("Whose voices say them", self.voices(), self.voice)):
            ttk.Label(b, text=title, font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(px(12), px(2)))
            for p in presets:
                ttk.Radiobutton(b, text=p.title, value=p.id, variable=var, command=self._needs).pack(anchor="w")
                ttk.Label(b, text=p.blurb, wraplength=px(550), foreground="#555", justify="left").pack(
                    anchor="w", padx=(px(22), 0))
        self.need_label = ttk.Label(b, text="", wraplength=px(580), justify="left", font=("Segoe UI", 10, "bold"))
        self.need_label.pack(anchor="w", pady=(px(12), 0))
        self._needs()
        ttk.Button(self.bar, text="Cancel", command=self.win.destroy).pack(side="right")
        ttk.Button(self.bar, text="Next", command=self.enter_keys).pack(side="right", padx=px(6))

    def _needs(self) -> None:
        keys = booth_presets.keys(self.text.get(), self.voice.get())
        names = [booth_check.KEY_NAMES[k] for k in keys]
        self.need_label.configure(text="No API keys needed." if not keys else
                                  f"You'll need {'a key' if len(keys) == 1 else f'{len(keys)} keys'}: "
                                  + " and ".join(names) + ".")

    def enter_keys(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        self._reset()
        px = self.ui.px
        b = self.body
        text, voice = booth_presets.text(self.text.get()), booth_presets.voice(self.voice.get())
        keys = booth_presets.keys(text.id, voice.id)
        ttk.Label(b, text=f"{text.title}, with {voice.title.split(' (')[0]}.", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        if keys:
            ttk.Label(b, text="Paste each key (they stay on this PC, in .env). Check tries the key itself; the "
                              "test after saving also finds an account with no credit, which brand new API "
                              "accounts need added before any key works.", wraplength=px(580),
                      justify="left").pack(anchor="w", pady=(px(4), px(8)))
        grid = ttk.Frame(b)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        self.keys, self.shown = {}, {}
        row = 0
        for key in keys:
            ttk.Label(grid, text=booth_check.KEY_NAMES[key]).grid(row=row, column=0, sticky="w", padx=(0, px(8)), pady=px(4))
            self.shown[key] = env_value(self.env_text, key) or os.environ.get(key, "")
            var = tk.StringVar(value=self.drafts.get(key, self.shown[key]))
            entry = ttk.Entry(grid, textvariable=var, show="\u2022")
            entry.grid(row=row, column=1, sticky="ew")
            shown = tk.BooleanVar(value=False)
            ttk.Checkbutton(grid, text="Show", variable=shown,
                            command=lambda e=entry, s=shown: e.configure(show="" if s.get() else "\u2022")).grid(
                row=row, column=2, padx=(px(6), 0))
            result = ttk.Label(grid, text="", wraplength=px(560), justify="left")
            self.results[key] = result
            var.trace_add("write", lambda *_, k=key: self._clear(k))
            ttk.Button(grid, text="Check", command=lambda k=key, r=result: self._check(k, r)).grid(
                row=row, column=3, padx=(px(6), 0))
            links = ttk.Frame(grid)
            links.grid(row=row + 1, column=1, columnspan=3, sticky="w")
            _link(links, "Get a key", booth_check.KEY_URLS[key]).pack(side="left")
            provider = {"OPENAI_API_KEY": "openai", "ANTHROPIC_API_KEY": "anthropic",
                        "OPENROUTER_API_KEY": "openrouter"}.get(key)
            if provider:
                _link(links, "Add credit", booth_check.BILLING_URLS[provider]).pack(side="left", padx=(px(12), 0))
            result.grid(row=row + 2, column=0, columnspan=4, sticky="w")
            self.keys[key] = var
            row += 3
        if voice.id == "azure":
            ttk.Label(grid, text="Azure region").grid(row=row, column=0, sticky="w", padx=(0, px(8)), pady=px(4))
            ttk.Entry(grid, textvariable=self.region, width=16).grid(row=row, column=1, sticky="w")
            ttk.Label(grid, text="The Speech resource's region, like eastus (on its Keys and Endpoint page).",
                      foreground="#555", wraplength=px(560)).grid(row=row + 1, column=0, columnspan=4, sticky="w")
            row += 2
        for p in (text, voice):
            if p.note:
                ttk.Label(b, text=p.note, wraplength=px(580), justify="left", foreground="#555").pack(
                    anchor="w", pady=(px(8), 0))
        if text.id == "ollama":
            status = ttk.Label(b, text="", wraplength=px(580), justify="left")
            ttk.Button(b, text="Check Ollama", command=lambda: self._check_ollama(status)).pack(anchor="w", pady=(px(6), 0))
            status.pack(anchor="w")
            _link(b, "Get Ollama", "https://ollama.com/download").pack(anchor="w", pady=(px(4), 0))
        ttk.Label(b, text="Saving writes these models and voices into config.yaml (the old one is kept as "
                          "config.before-setup.yaml.bak), turns the AI booth on, and tests it.",
                  wraplength=px(580), justify="left", foreground="#555").pack(anchor="w", pady=(px(14), 0))
        ttk.Button(self.bar, text="Cancel", command=self.win.destroy).pack(side="right")
        ttk.Button(self.bar, text="Save and test", command=self.save).pack(side="right", padx=px(6))
        ttk.Button(self.bar, text="Back", command=self.choose).pack(side="left")

    def _clear(self, key: str) -> None:
        label = self.results.get(key)
        if label is not None and label.winfo_exists():
            label.configure(text="")

    def _check(self, key: str, label) -> None:
        from .tray_ui import check_key

        values = {k: v.get() for k, v in self.keys.items()}
        azure = key == "AZURE_SPEECH_KEY"   # (the only check the region is part of)
        region_text = self.region.get() if azure else ""
        try:
            region = azure_region_name(region_text) if azure else ""
        except ValueError as e:
            label.configure(text=f"\u2716 {e}", foreground=MARKS[False][1])
            return
        if bad := pasted_wrong(values.get(key, "")):
            label.configure(text=f"\u2716 {bad}", foreground=MARKS[False][1])
            return
        cfg = SimpleNamespace(tts=SimpleNamespace(azure_region=region))
        label.configure(text="Checking\u2026", foreground="#555")
        token = self.checking[key] = object()   # (only the latest check of this key says how it went)
        secret = values.get(key, "").strip()

        def work():
            try:
                problem = check_key(key, values, cfg)
            except Exception as e:   # (whatever it is, the row mustn't stay on Checking...)
                log.warning("Checking %s failed: %s", key, type(e).__name__)
                problem = f"Couldn't check it ({type(e).__name__}): check it was pasted whole, then try again."
            if problem and secret:   # (an error can quote the request: never the key itself)
                problem = problem.replace(secret, "\u2022\u2022\u2022")
            text, colour = (f"\u2716 {problem}", MARKS[False][1]) if problem else ("\u2714 The key works.", MARKS[True][1])

            def show():
                var = self.keys.get(key)
                if (self.checking.get(key) is token and label.winfo_exists() and var is not None
                        and var.get() == values[key] and (not azure or self.region.get() == region_text)):
                    label.configure(text=text, foreground=colour)
            self.ui.call(show)
        threading.Thread(target=work, daemon=True).start()

    def _check_ollama(self, label) -> None:
        label.configure(text="Checking\u2026", foreground="#555")

        def work():
            text, ok = check_ollama("qwen3:8b")
            self.ui.call(lambda: label.winfo_exists() and label.configure(
                text=("\u2714 " if ok else "\u2716 ") + text, foreground=MARKS[ok][1]))
        threading.Thread(target=work, daemon=True).start()

    def save(self) -> None:
        from tkinter import messagebox

        values = {k: v.get().strip() for k, v in self.keys.items()}
        for k, v in values.items():
            if bad := pasted_wrong(v):
                messagebox.showerror("Set up the AI booth", f"{booth_check.KEY_NAMES[k]}: {bad}", parent=self.win)
                return
        # A cleared key another source also sets stays in use (this .env only overrides it).
        kept = {k: where for k, v in values.items() if not v and (where := kept_by(k, self.home))}
        if kept and not messagebox.askyesno(
                "Set up the AI booth", "With the box left empty, the booth keeps using "
                + " and ".join(f"{k} from {where}" for k, where in kept.items())
                + ". To stop, remove it there, then restart RoundLocker.\n\nSave anyway?", parent=self.win):
            return
        # (a blank Anthropic key is fine when the SDK signs in another way: a token, a login)
        empty = [booth_check.KEY_NAMES[k] for k, v in values.items() if not v and k not in kept
                 and not (k == "ANTHROPIC_API_KEY" and booth_check._anthropic_login())]
        if empty and not messagebox.askyesno(
                "Set up the AI booth", f"No key yet for {' and '.join(empty)}: the booth can't talk without "
                "it.\n\nSave anyway (and add it later in Settings, API keys)?", parent=self.win):
            return
        region = ""
        if self.voice.get() == "azure":
            try:
                region = azure_region_name(self.region.get())
            except ValueError:
                messagebox.showerror("Set up the AI booth", "Fill in the Azure region (like eastus).", parent=self.win)
                return
        try:
            # (only what was typed: a key from the system's environment stays there, not copied to .env)
            changed = {k: v for k, v in values.items() if v != self.shown[k]}
            save_setup(self.home, self.text.get(), self.voice.get(), changed, region)
        except Exception as e:
            log.exception("Saving the booth setup failed")
            messagebox.showerror("Set up the AI booth", f"Couldn't save it: {e}", parent=self.win)
            return
        log.info("Booth set up: %s text, %s voices", self.text.get(), self.voice.get())
        self.tray.settings_saved()
        self.win.destroy()
        threading.Thread(target=self._restart_then_test, daemon=True).start()

    def _restart_then_test(self) -> None:
        booth = getattr(self.tray, "booth", None)
        state = getattr(booth, "state", None)
        proc = getattr(booth, "proc", None)   # (the booth checked below: only it is restarted)
        if state in ("stopped", "crashed"):   # (nothing running to interrupt or restart: the test runs here)
            open_test(self.ui, self.tray, fresh=True)
        elif state == "other":   # (a booth this tray didn't start: not one for it to stop unasked)
            self.tray.info("Saved. RoundLocker is also running outside this tray, so that booth takes the new "
                           "setup when it next restarts: choose Restart the booth between rounds, then Test the booth.")
        elif (outside := self.tray.outside_booth()) is not False:
            # (another booth's status could be the one saying "between rounds": this one's isn't known)
            self.tray.info("Saved. " + ("RoundLocker is also running outside this tray" if outside else
                                        "Couldn't check for another booth running")
                           + ", so the booth takes the new setup when it next restarts: choose Restart the "
                             "booth, then Test the booth, between rounds.")
        # (known, from the booth running now, to be between rounds: nothing to interrupt)
        elif self.tray.round_in_progress(since=getattr(booth, "launched", None)) is False:
            if self.tray.restart_unchanged(proc):   # (not once Quit has begun, nor a booth since changed)
                open_test(self.ui, self.tray, fresh=True)
        else:
            self.tray.info("Saved. A round may be in progress, so the booth takes the new setup when it next "
                           "restarts: choose Restart the booth, then Test the booth, between rounds.")


def kept_by(name: str, home: Path) -> str | None:
    """Where a booth finds this key with it taken out of home's .env, if anywhere: the .env beside the
    code (when that's another file), else the system's environment."""
    from . import dotenv

    try:
        # (save_setup writes a symlinked .env where it points: the same file if they resolve alike)
        if dotenv.CODE_ENV.resolve() != dotenv.beside_config(home / "config.yaml").resolve() \
                and (dict(dotenv.read_env(dotenv.CODE_ENV)).get(name) or "").strip():
            return f"the .env beside RoundLocker's code ({dotenv.CODE_ENV})"
    except Exception:
        log.debug("Reading %s failed", dotenv.CODE_ENV, exc_info=True)
    if (dotenv._SYSTEM.get(name) or "").strip():
        return "this PC's environment variables (Windows: Edit environment variables for your account)"
    return None


def pasted_wrong(key: str) -> str | None:
    """What's wrong with a pasted key, if it can't be one: keys are plain letters, digits and symbols, and
    a copy can bring a hidden character (a zero-width space, a curly quote) with it."""
    key = key.strip()
    if key.isascii() and key.isprintable() and not any(c.isspace() for c in key):
        return None
    return "it has a character no key has (a space, a line break, or a hidden one copied with it): copy it " \
           "again and paste it here."


def current_text(cfg) -> str:
    """The text setup the config is closest to, to start the wizard on."""
    providers = {llm.provider for llm, _ in booth_check.model_groups(cfg)}
    if providers == {"openai"}:
        return "openai"
    if providers <= {"anthropic"} and providers:
        return "anthropic"
    if "openrouter" in providers and providers <= {"openrouter", "openai"}:   # (Luna kept on OpenAI, or not)
        return "openrouter"
    if providers == {"ollama"}:
        return "ollama"
    return "mix"


def check_ollama(model: str, base_url: str = "http://localhost:11434") -> tuple[str, bool]:
    import httpx

    try:
        r = httpx.get(f"{base_url}/api/tags", timeout=5)
        r.raise_for_status()
        names = {m.get("name") for m in r.json().get("models", [])}
    except Exception:
        return f"Ollama isn't running at {base_url}: install it from ollama.com and start it.", False
    if model in names or f"{model}:latest" in names:
        return f"Ollama is running and has {model}.", True
    return f"Ollama is running but doesn't have {model} yet: run  ollama pull {model}", False


def _stage(path: Path, text: str) -> Path:
    """`text` in a new file of its own beside `path` (private from the start: it may hold keys)."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".saving")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def _replace_both(config_path: Path, config_text: str, env_path: Path, env_text: str, env_changed: bool) -> None:
    """Both staged before either is replaced; if config.yaml then can't be, .env goes back to how it was."""
    old_env = env_path.read_bytes() if env_path.exists() else None
    staged = [_stage(config_path, config_text)]
    try:
        if env_changed:
            staged.append(_stage(env_path, env_text))
            if old_env is not None:
                shutil.copymode(env_path, staged[1])
            os.replace(staged[1], env_path)
        try:
            os.replace(staged[0], config_path)
        except OSError:
            if env_changed:
                if old_env is None:
                    env_path.unlink(missing_ok=True)
                else:
                    env_path.write_bytes(old_env)
            raise
    finally:
        for path in staged:
            path.unlink(missing_ok=True)


def save_setup(home: Path, text_id: str, voice_id: str, keys: dict[str, str], region: str = "") -> None:
    """Write the setup into config.yaml (kept first as config.before-setup.yaml.bak) and its keys into .env,
    and set them for this process (the booth it starts, the test)."""
    from .config import Config
    from .tray_ui import SETTINGS_LOCK

    import yaml

    from . import dotenv

    # (as the booth finds them: a linked config.yaml and .env are written where they point, links kept)
    config_path = (home / "config.yaml").resolve()
    env_path = dotenv.beside_config(config_path).resolve()
    with SETTINGS_LOCK:
        config_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
        new_config = booth_presets.apply(config_text, text_id, voice_id, region or None)
        Config.model_validate(yaml.safe_load(new_config) or {})
        env_text = old_text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        for key, value in keys.items():
            if value or env_value(env_text, key):   # (a key cleared here is cleared in .env too)
                env_text = set_env(env_text, key, value)
        if config_path.exists():   # (kept no more readable than the config: it can name a URL's password)
            backup = _stage(home / "config.before-setup.yaml.bak", config_text)
            try:
                shutil.copymode(config_path, backup)
                os.replace(backup, home / "config.before-setup.yaml.bak")
            finally:
                backup.unlink(missing_ok=True)
        _replace_both(config_path, new_config, env_path, env_text, env_text != old_text)
    dotenv.reload_env((dotenv.CODE_ENV, env_path), also=keys)
