"""tkinter front end: the main window, its worker threads and the history UI."""

# `python gui.py` starts through the launcher, which upgrades yt-dlp and its
# dependencies before anything imports them. Keep this above the imports
# below: once yt-dlp is loaded its files cannot be safely replaced (and on
# Windows its native extensions cannot be replaced at all).
if __name__ == "__main__":
    import launcher

    raise SystemExit(launcher.main())

import contextlib
import csv
import datetime
import io
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from tkinter import filedialog, messagebox, ttk
from typing import Any
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from config import DATA_DIR, DEFAULT_FOLDER, atomic_write_json, load_config, save_config
from download import (
    FORMAT_LABELS,
    HOW_TO_SIGN_IN,
    SIGN_IN_OPTION,
    _make_stdout_lenient,
    classify_stream_type,
    describe_ejs_status,
    get_ydl_version,
    has_ffmpeg,
    is_channel_url,
    is_playlist_url,
    is_valid_url,
    missing_tools,
    read_sign_in,
    resolve_folder,
)
from engine import (
    DownloadOptions,
    ItemStatus,
    UrlReport,
    download_url,
    friendly_error,
    strip_ansi,
    summarise,
)
from theme import (
    ACCENT,
    ACCENT_BUTTON,
    ACCENT_DARK,
    BG,
    BG_CARD,
    BG_INPUT,
    BORDER,
    BORDER_FIELD,
    FONT_BTN,
    FONT_HEADING,
    FONT_HIST,
    FONT_INPUT,
    FONT_LABEL,
    FONT_LINK,
    FONT_SMALL,
    FONT_SUB,
    FONT_TITLE,
    TXT_ERROR,
    TXT_LINK,
    TXT_MUTED,
    TXT_PRIMARY,
    TXT_SUCCESS,
    TXT_WARN,
    apply_icon,
    scaler,
)
from updater import UpdateResult, newer_app_release
from version import __version__

_has_pil: bool | None = None  # None = not yet checked
_Image: Any = None
_ImageTk: Any = None

_SPEED_UNIT_MULTIPLIERS: dict[str, float] = {
    "B/s": 1.0,
    "KB/s": 1_000.0,
    "MB/s": 1_000_000.0,
    "GB/s": 1_000_000_000.0,
    "KiB/s": 1024.0,
    "MiB/s": 1024.0**2,
    "GiB/s": 1024.0**3,
}


def _ensure_pil() -> bool:
    """Lazy-load PIL on first use. Return True if available."""
    global _has_pil, _Image, _ImageTk
    if _has_pil is not None:
        return _has_pil
    try:
        from PIL import Image, ImageTk

        _Image = Image
        _ImageTk = ImageTk
        _has_pil = True
    except ImportError:
        _has_pil = False
    return _has_pil


_SPEED_RE = re.compile(r"^(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[KMG]i?B/s|B/s)$")


def _format_speed_label(raw_speed: str) -> str:
    """Show yt-dlp's byte/sec text alongside the equivalent megabits/sec."""
    speed = raw_speed.strip()
    match = _SPEED_RE.match(speed)
    if not match:
        return speed
    value = float(match.group("value"))
    unit = match.group("unit")
    bytes_per_second = value * _SPEED_UNIT_MULTIPLIERS[unit]
    megabits_per_second = bytes_per_second * 8 / 1_000_000
    return f"{speed} ({megabits_per_second:.1f} Mb/s)"


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
HISTORY_FILE = os.path.join(DATA_DIR, ".yt_history.json")

# Migrate from legacy location (next to source) if different
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_LEGACY_HISTORY = os.path.join(_SCRIPT_DIR, ".yt_history.json")
if _SCRIPT_DIR != DATA_DIR and os.path.exists(_LEGACY_HISTORY) and not os.path.exists(HISTORY_FILE):
    with contextlib.suppress(OSError):
        shutil.copy2(_LEGACY_HISTORY, HISTORY_FILE)

# Labels live in download.py beside FORMAT_PRESETS so the preset keys have one
# source of truth; this is just the reverse lookup the widgets need.
_KEY_BY_LABEL: dict[str, str] = {label: key for key, label in FORMAT_LABELS.items()}

_MAX_THUMB_BYTES = 5 * 1024 * 1024  # 5 MB safety limit for thumbnail downloads
_THUMB_TIMEOUT = 5  # seconds; short so Cancel is not blocked for long
# What YouTube sends. Pillow can read some forty more kinds of file, and each of
# them is code for the sender of a "thumbnail" to try.
_THUMB_FORMATS = ("JPEG", "PNG", "WEBP")

_UNSAFE_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})  # noqa: S104 — blocklist, not a binding


def _is_safe_url(url: str) -> bool:
    """Return True if *url* uses http(s) and does not target localhost/private."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = parsed.hostname or ""
        if hostname in _UNSAFE_HOSTS:
            return False
        # Check for private/reserved IP ranges (SSRF protection)
        try:
            addr = ipaddress.ip_address(hostname)
            if addr.is_private or addr.is_loopback or addr.is_reserved or addr.is_link_local:
                return False
        except ValueError:
            pass  # Not an IP literal — hostname is fine
        return True
    except Exception:
        return False


class _SafeRedirects(HTTPRedirectHandler):
    """Holds the address a server sends us on to against the same rule."""

    def redirect_request(
        self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> Request | None:
        if not _is_safe_url(newurl):
            return None  # which ends in an HTTPError
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_thumbnail(url: str) -> bytes | None:
    """The picture at *url*; None if it must not or cannot be fetched.

    Guarded by _is_safe_url() so a hostile thumbnail URL cannot be used to
    reach localhost or private ranges, and capped at _MAX_THUMB_BYTES.
    """
    if not _is_safe_url(url):
        return None
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})  # noqa: S310
        with build_opener(_SafeRedirects).open(request, timeout=_THUMB_TIMEOUT) as response:
            data: bytes = response.read(_MAX_THUMB_BYTES)
        return data
    except Exception:  # thumbnails are decorative: fail soft
        return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
_HISTORY_KEYS = {"time", "title", "path", "status"}
# "url" was added later: the entries of older versions lack it.
_ALL_HISTORY_KEYS = {*_HISTORY_KEYS, "url"}


def load_history() -> list[dict[str, str]]:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, encoding="utf-8") as f:
                data: Any = json.load(f)
            if isinstance(data, list):
                result: list[dict[str, str]] = []
                for entry in data:  # pyright: ignore[reportUnknownVariableType]
                    if (
                        isinstance(entry, dict)  # pyright: ignore[reportUnnecessaryIsInstance]
                        and _HISTORY_KEYS <= entry.keys()  # pyright: ignore[reportUnknownArgumentType]
                        and all(isinstance(entry.get(k, ""), str) for k in _ALL_HISTORY_KEYS)
                    ):
                        result.append(entry)  # pyright: ignore[reportUnknownArgumentType]
                return result
        except Exception:  # noqa: S110 — fail-soft history load by design
            pass
    return []


def save_history(history: list[dict[str, str]]) -> bool:
    """Save history; return True on success, False on failure."""
    try:
        atomic_write_json(HISTORY_FILE, history[-50:])
        return True
    except Exception:
        return False


_HISTORY_CSV_HEADER = ["time", "title", "path", "status"]


def _csv_cell(text: str) -> str:
    """*text* as text: a spreadsheet runs a cell that begins like a formula, and
    whoever uploads a video chooses its title."""
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def history_csv_rows(history: list[dict[str, str]]) -> list[list[str]]:
    """Return *history* as CSV rows, header first."""
    rows = [list(_HISTORY_CSV_HEADER)]
    for item in history:
        cells = (
            item.get("time", ""),
            item.get("title", ""),
            item.get("path", ""),
            item.get("status", "success"),
        )
        rows.append([_csv_cell(cell) for cell in cells])
    return rows


def write_history_csv(path: str, history: list[dict[str, str]]) -> None:
    # With a byte order mark: without one Excel takes the file for the
    # system's old encoding, and Arabic titles turn into garbage.
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(history_csv_rows(history))


# Failed videos of one playlist that get a line of their own in the history,
# which has room for 50 lines in all.
_MAX_FAILURES_LISTED = 10


def history_lines(report: UrlReport) -> list[tuple[str, str, str]]:
    """What the history says about *report*, oldest first: (title, status, url)."""
    missing = [item for item in report.items if item.reason]
    if len(report.items) == 1:
        item = report.items[0]
        title = f"Failed: {item.reason}" if missing else item.title
        return [(title, "error" if missing else "success", report.url)]
    lines = [
        (f"{item.title}: {item.reason}", "error", item.url)
        for item in missing[:_MAX_FAILURES_LISTED]
    ]
    if report.items:
        failed = any(item.status is ItemStatus.FAILED for item in report.items)
        counts = summarise([report]).splitlines()[0]
        lines.append((f"{report.title}: {counts}", "error" if failed else "success", report.url))
    return lines


# Invisible characters that say which way to write. They come along when a link
# is copied out of Arabic text, and an address never has any.
_DIRECTION_MARKS = "\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff"
# What ends a link: spaces, the Arabic comma and semicolon, and the beginning of
# the next one, as two that were pasted often have nothing in between.
_LINK_END_RE = re.compile(rf"[\s\u060c\u061b{_DIRECTION_MARKS}]+|(?=https?://)")
# And what a sentence puts around one.
_AROUND_LINKS = ".,;!\u061f()[]<>\"'\u00ab\u00bb"
_LINK_RE = re.compile(r"https?://|www\.|[\w-]+(\.[\w-]+)*\.[a-z]{2,}/", re.IGNORECASE)


def split_links(text: str) -> list[str]:
    """The links in *text*, and whatever else is written there, each one once."""
    parts = (part.strip(_AROUND_LINKS) for part in _LINK_END_RE.split(text))
    return list(dict.fromkeys(part for part in parts if part))


def is_link(part: str) -> bool:
    """Whether *part* leads anywhere, as opposed to being a word beside a link."""
    return _LINK_RE.match(part) is not None


def without_links(text: str, done: set[str]) -> str:
    """*text* without the links in *done*, and without the words around them.
    Lines that have none stay as they are."""
    lines = []
    for line in text.splitlines():
        parts = split_links(line)
        if done.isdisjoint(parts):
            lines.append(line)
        elif left := [part for part in parts if is_link(part) and part not in done]:
            lines.append(" ".join(left))
    return "\n".join(lines).strip()


_ONLY_FIREFOX = (
    " Windows keeps the sign-in of Chrome and Edge from other apps."
    if sys.platform == "win32"
    else ""
)


@dataclass(frozen=True)
class _Job:
    """One link to download."""

    url: str
    playlist: bool
    # The link to take out of the URL box once this is done. Empty if that one
    # stands for more than this, and has to stay.
    typed: str


def _left_over(jobs: Sequence[_Job], reports: Sequence[UrlReport]) -> tuple[list[_Job], set[str]]:
    """What to run on "Retry failed", and which links may leave the URL box.

    There is a report for every job, unless Cancel ended the run early.
    """
    retry: list[_Job] = []
    keep: set[str] = {""}
    for i, job in enumerate(jobs):
        report = reports[i] if i < len(reports) else None
        if report is None or report.cancelled:
            keep.add(job.typed)
            if job.url != job.typed:
                retry.append(job)  # a video of a playlist: Download cannot start it alone
        for item in report.items if report else ():
            if item.status is not ItemStatus.FAILED:
                continue
            keep.add(job.typed)
            again = replace(job, typed="") if report and report.cancelled else job
            if job.playlist and item.url != job.url:
                # Still as a playlist: youtu.be/<video>?list=... fails under the
                # address it leads to. To a single video it makes no difference.
                again = replace(again, url=item.url)
            retry.append(again)
    return retry, {job.typed for job in jobs} - keep


def startup_status(
    update_result: UpdateResult | None, ejs_status: str, missing: Sequence[str] = ()
) -> tuple[str, str]:
    """The (message, state) the status line opens with.

    Shows the startup dependency update's outcome, when one ran, beside the
    EJS solver readiness, so users see at a glance whether YouTube downloads
    are likely to work. If tools are *missing* it says that instead: "Ready"
    has to be true. Overwritten on the first action.
    """
    if missing:
        if update_result is None or update_result.severity in ("idle", "success"):
            return "\n".join(missing), "warn"
        return "\n".join([update_result.message, *missing]), update_result.severity
    if update_result is None:
        return f"Ready \u2014 {ejs_status}", "idle"
    # Two lines: at the window's wrap width one line breaks mid-phrase.
    return f"{update_result.message}\n{ejs_status}", update_result.severity


def _terminate(proc: Any) -> None:
    with contextlib.suppress(OSError):
        proc.terminate()


@contextlib.contextmanager
def _track_child_processes(
    sink: set[Any],
    lock: AbstractContextManager[Any] | None = None,
    stop: threading.Event | None = None,
) -> Iterator[None]:
    """Register every ``Popen`` created inside the block into *sink*.

    yt-dlp spawns ffmpeg via :class:`subprocess.Popen`; tracking those handles
    lets the app terminate them on Cancel, and on window close instead of
    orphaning them. A process that starts once *stop* is set is ended at once:
    whoever set it has already been through *sink*.

    Binding and restoring the patch inside a single context manager keeps the
    two structurally inseparable — an earlier version bound the original inside
    a ``try`` whose ``finally`` restored it, so any exception raised before the
    binding turned into an ``UnboundLocalError`` that killed the worker thread
    and left the UI permanently disabled.
    """
    original = subprocess.Popen.__init__

    def tracking(popen_self: Any, *args: Any, **kwargs: Any) -> None:
        original(popen_self, *args, **kwargs)
        if lock is not None:
            with lock:
                sink.add(popen_self)
        else:
            sink.add(popen_self)
        if stop is not None and stop.is_set():
            _terminate(popen_self)

    subprocess.Popen.__init__ = tracking  # type: ignore[assignment]
    try:
        yield
    finally:
        subprocess.Popen.__init__ = original  # type: ignore[method-assign]


# What the letters do together with Ctrl, by the number that Windows has for the
# key: it is the same one whatever the keyboard writes with it.
_EDIT_KEYS = {
    ord("A"): "<<SelectAll>>",
    ord("C"): "<<Copy>>",
    ord("V"): "<<Paste>>",
    ord("X"): "<<Cut>>",
    ord("Y"): "<<Redo>>",
    ord("Z"): "<<Undo>>",
}
_SHIFT, _ALT = 0x1, 0x20000  # in the state of a key event, on Windows


def edit_by_key_number(event: Any) -> None:
    """Ctrl+V and its like for keyboards that write no Latin letters.

    Tk 8.6 (Python up to 3.13) looks for the letter V, and with the Arabic layout
    that key writes another: neither copying nor pasting worked. This is bound to
    <Control-Key>, which Tk only runs when it has found nothing for the letter
    itself, so that nothing can happen twice. AltGr is Ctrl and Alt to Windows.
    """
    action = _EDIT_KEYS.get(event.keycode)
    if action and not event.state & (_SHIFT | _ALT):
        event.widget.event_generate(action)


class _WindowEvents:
    """Passes on what a download reports to the window (engine.Events).

    Runs on the worker thread, or on one of yt-dlp's own, and so must not
    touch a widget.
    """

    def __init__(self, app: "App", position: int) -> None:
        self._app = app
        self._position = position  # of the URL, in the queue
        self._last_update = 0.0

    def video(self, title: str, thumbnail: str) -> None:
        self._app._maybe_show_thumbnail(thumbnail, title)

    def progress(self, data: dict[str, Any]) -> None:
        # Throttle UI updates to ~5/sec; always forward "finished" status
        now = time.monotonic()
        if data.get("status") != "finished" and (now - self._last_update) < 0.2:
            return
        self._last_update = now
        # Extract only needed fields — avoids holding a ref to the
        # large, mutable info_dict that yt-dlp may recycle.
        info: dict[str, Any] = data.get("info_dict") or {}
        snap: dict[str, Any] = {
            "status": data.get("status"),
            "total_bytes": data.get("total_bytes"),
            "total_bytes_estimate": data.get("total_bytes_estimate"),
            "downloaded_bytes": data.get("downloaded_bytes", 0),
            # Tkinter cannot render colour codes: they show as squares.
            "_speed_str": strip_ansi(str(data.get("_speed_str", ""))),
            "_eta_str": strip_ansi(str(data.get("_eta_str", ""))),
            "_percent_str": strip_ansi(str(data.get("_percent_str", ""))),
            "_queue_index": self._position,
            # So the UI can distinguish the separate video / audio downloads
            # of a DASH format pair.
            "_stream_type": classify_stream_type(info),
            "info_dict": {
                "playlist_index": info.get("playlist_index"),
                "playlist_autonumber": info.get("playlist_autonumber"),
                "n_entries": info.get("n_entries"),
                "playlist_count": info.get("playlist_count"),
            },
        }
        self._app._safe_after(0, self._app._update_progress, snap)

    def recording(self, going_on: bool) -> None:
        if going_on:
            text = "Recording a live stream \u2014 Cancel stops it and keeps what was recorded"
            self._app._safe_after(0, self._app._set_status, text, "loading")
        elif not self._app._closing:
            self._app._end_new.clear()

    def postprocessing(self, name: str) -> None:
        self._app._safe_after(0, self._app._set_status, f"Post-processing: {name}\u2026", "loading")


# ---------------------------------------------------------------------------
# Main App
# ---------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self, update_result: UpdateResult | None = None) -> None:
        super().__init__()
        self.withdraw()  # until it has its size and its place
        self.title("YouTube Downloader")
        apply_icon(self)
        self.configure(bg=BG)
        self._px = scaler(self)
        self._download_active = False
        self._cancel_event = threading.Event()
        # Ends every process the download starts from now on. A cancel sets it, and
        # the end of a recording clears it, which then becomes an MP3.
        self._end_new = threading.Event()
        self._history: list[dict[str, str]] = load_history()
        self._last_title: str = ""
        self._saved_in: str = ""  # the folder of the last run
        self._thumb_photo: Any = None  # prevent GC of PhotoImage

        self._queue_total: int = 0
        self._retry: list[_Job] = []  # what "Retry failed" would run
        self._links_seen: set[str] = set()  # not to be pasted again by themselves
        self._close_question_open = False
        self._closing = False
        self._progress_determinate: bool = False
        self._close_retries: int = 0
        self._child_procs: set[subprocess.Popen[bytes]] = set()
        # Guards _child_procs: yt-dlp's ffmpeg thread adds while the main
        # thread drains it on close.
        self._procs_lock = threading.Lock()
        self._destroyed = False

        self._cfg = load_config()
        self._apply_styles()
        self._build_ui()
        self._populate_from_config()
        self._fit_window()
        self._set_status(*startup_status(update_result, describe_ejs_status(), missing_tools()))
        self._bind_keys()
        self.deiconify()
        self.url_text.focus_set()
        self.protocol("WM_DELETE_WINDOW", self._on_closing)
        if update_result is not None:  # None: the user has switched updates off
            looking = threading.Thread(target=self._look_for_new_version, daemon=True)
            self.after(0, looking.start)  # it needs the main loop to show what it finds

    def _bind_keys(self) -> None:
        """Everything can be done without a mouse, and Enter does what the thing
        that has the focus is for."""
        for enter in ("Return", "KP_Enter"):
            self.url_text.bind(f"<{enter}>", self._on_enter)
            # More specific than the one above, so this keeps its usual meaning.
            self.url_text.bind(f"<Shift-{enter}>", lambda _event: None)
            self.hist_list.bind(f"<{enter}>", self._open_history_entry)
            self.bind_class("Button", f"<{enter}>", self._press_button)
        # A text field takes Tab for itself, and there was no way out of it.
        self.url_text.bind("<<NextWindow>>", self._focus_next)
        self.url_text.bind("<<PrevWindow>>", self._focus_previous)
        if sys.platform == "win32":
            for fields in ("Text", "Entry", "TEntry", "TCombobox"):
                self.bind_class(fields, "<Control-Key>", edit_by_key_number)
        self.hist_list.bind("<FocusIn>", self._select_history_entry)
        self.hist_list.bind("<Double-1>", self._open_history_entry)

    @staticmethod
    def _press_button(event: Any) -> None:
        event.widget.invoke()

    @staticmethod
    def _focus_next(event: Any) -> str:
        event.widget.tk_focusNext().focus_set()
        return "break"  # or the field would add a tab character

    @staticmethod
    def _focus_previous(event: Any) -> str:
        event.widget.tk_focusPrev().focus_set()
        return "break"

    def _on_enter(self, _event: Any) -> str:
        self._start_download()
        return "break"

    # ------------------------------------------------------------------
    # TTK styles
    # ------------------------------------------------------------------
    def _apply_styles(self) -> None:  # pragma: no cover — ttk theme wiring
        style = ttk.Style(self)
        style.theme_use("default")
        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor=BG_INPUT,
            background=ACCENT,
            bordercolor=BG_INPUT,
            lightcolor=ACCENT,
            darkcolor=ACCENT_DARK,
            thickness=self._px(6),
        )
        style.configure(
            "Dark.TCombobox",
            fieldbackground=BG_INPUT,
            background=BG_INPUT,
            foreground=TXT_PRIMARY,
            arrowcolor=TXT_PRIMARY,
            bordercolor=BORDER_FIELD,
            lightcolor=BORDER_FIELD,
            darkcolor=BORDER_FIELD,
            arrowsize=self._px(12),
            padding=self._px(3),
            selectbackground=BG_INPUT,
            selectforeground=TXT_PRIMARY,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", BG_INPUT)],
            selectbackground=[("readonly", BG_INPUT)],
            selectforeground=[("readonly", TXT_PRIMARY)],
            bordercolor=[("focus", TXT_PRIMARY)],
            lightcolor=[("focus", TXT_PRIMARY)],
            darkcolor=[("focus", TXT_PRIMARY)],
        )

    def _card(self) -> tk.Frame:
        """A bordered box as wide as the window, to put widgets in."""
        outer = tk.Frame(self, bg=BORDER, bd=0)
        outer.pack(fill="x", padx=self._pad, pady=(self._gap, 0))
        inner = tk.Frame(outer, bg=BG_CARD, bd=0)
        inner.pack(padx=1, pady=1, fill="both", expand=True)
        content = tk.Frame(inner, bg=BG_CARD)
        content.pack(fill="both", expand=True, padx=self._px(14), pady=self._gap)
        return content

    def _field_look(self) -> dict[str, Any]:
        """What the text fields share. Their edge has to be seen, and be another
        colour on the one that has the keyboard."""
        return {
            "bg": BG_INPUT,
            "fg": TXT_PRIMARY,
            "insertbackground": TXT_PRIMARY,
            "relief": "flat",
            "font": FONT_INPUT,
            "bd": self._px(4),
            "highlightthickness": 1,
            "highlightbackground": BORDER_FIELD,
            "highlightcolor": TXT_PRIMARY,
        }

    def _button(
        self, parent: tk.Misc, text: str, command: Callable[[], None], **look: Any
    ) -> tk.Button:
        """A flat button. *look* is what is different about this one."""
        return tk.Button(
            parent,
            text=text,
            command=command,
            **{
                "bg": BG_INPUT,
                "fg": TXT_PRIMARY,
                "activebackground": BORDER,
                "activeforeground": TXT_PRIMARY,
                "relief": "flat",
                "font": FONT_SMALL,
                "cursor": "hand2",
                "bd": 0,
                "padx": self._px(12),
                "pady": self._px(5),
                "highlightthickness": 1,
                "highlightbackground": BORDER_FIELD,
                "highlightcolor": TXT_PRIMARY,
                **look,
            },
        )

    def _checkbox(
        self, grid: tk.Frame, text: str, on: bool, command: Callable[[], None] | None = None
    ) -> tk.BooleanVar:
        """Add an option to *grid*, row by row."""
        variable = tk.BooleanVar(value=on)
        row, column = divmod(len(grid.winfo_children()), 3 if self._compact else 2)
        tk.Checkbutton(
            grid,
            text=text,
            variable=variable,
            command=command or (lambda: None),
            bg=BG_CARD,
            fg=TXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TXT_PRIMARY,
            font=FONT_SMALL,
            pady=0,
            highlightthickness=1,
            highlightbackground=BG_CARD,
            highlightcolor=TXT_PRIMARY,
        ).grid(row=row, column=column, sticky="w", padx=(0, self._px(16)))
        return variable

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        """From top to bottom, and the most important first: when the window is
        too small, what is packed last has to do with the room that is left."""
        # A laptop of 1366x768 at 125%, or of 1920x1080 at 175%, has no more than
        # some 530 of the pixels that _px() counts. Wide enough it is.
        self._compact = self.winfo_screenheight() < self._px(700)
        self._pad = self._px(20)
        self._gap = self._px(4 if self._compact else 8)
        self._build_header()
        self._build_links()
        self._build_folder()
        self._build_options()
        self._build_progress()
        self._build_buttons()
        self._build_history()
        self._build_thumbnail()

    def _build_header(self) -> None:
        header = tk.Frame(self, bg=BG)
        header.pack(fill="x", padx=self._pad, pady=(self._px(6 if self._compact else 14), 0))
        tk.Frame(header, bg=ACCENT, width=self._px(4)).pack(
            side="left", fill="y", padx=(0, self._px(10))
        )
        titles = tk.Frame(header, bg=BG)
        titles.pack(side="left")
        font = FONT_HEADING if self._compact else FONT_TITLE
        tk.Label(titles, text="YouTube Downloader", bg=BG, fg=TXT_PRIMARY, font=font).pack(
            anchor="w"
        )
        if not self._compact:
            hint = "Paste a link, then press Enter or click Download"
            tk.Label(titles, text=hint, bg=BG, fg=TXT_MUTED, font=FONT_SUB).pack(anchor="w")

        versions = tk.Frame(header, bg=BG)
        versions.pack(side="right", anchor="n", pady=(self._gap, 0))
        text = f"Version {__version__}  \u2022  yt-dlp {get_ydl_version()}"
        self._pack_version(tk.Label(versions, text=text, bg=BG, fg=TXT_MUTED, font=FONT_SMALL))
        # Shown by _show_new_version().
        self.new_version_btn = self._button(
            versions,
            "",
            lambda: None,
            bg=BG,
            fg=TXT_LINK,
            activebackground=BG,
            font=FONT_LINK,
            padx=0,
            pady=0,
            highlightbackground=BG,
        )

    def _pack_version(self, widget: tk.Widget) -> None:
        """One below the other, or side by side where that would be too high."""
        if self._compact:
            widget.pack(side="right", padx=(self._px(12), 0))
        else:
            widget.pack(anchor="e")

    def _build_links(self) -> None:
        card = self._card()
        tk.Label(
            card,
            text="YouTube links \u2014 Shift+Enter for a new line",
            bg=BG_CARD,
            fg=TXT_MUTED,
            font=FONT_LABEL,
        ).pack(anchor="w", pady=(0, self._px(4)))
        self.url_text = tk.Text(
            card,
            height=2 if self._compact else 3,
            width=40,
            wrap="word",
            undo=True,
            **self._field_look(),
        )
        self.url_text.bind("<FocusIn>", self._auto_paste)
        self._pack_field(self.url_text, self._button(card, "Paste", self._paste_url))

    def _pack_field(self, field: tk.Text | tk.Entry, button: tk.Button) -> None:
        """Put *button* to the right of *field*. It was made after it, as Tab
        goes from one widget to the next in the order they were made, but it is
        packed before it: the field takes all the width there is."""
        button.pack(side="right", anchor="n", padx=(self._px(8), 0))
        field.pack(side="left", fill="x", expand=True)

    def _build_folder(self) -> None:
        card = self._card()
        tk.Label(card, text="Save Folder", bg=BG_CARD, fg=TXT_MUTED, font=FONT_LABEL).pack(
            side="left", padx=(0, self._px(10))
        )
        self.dir_var = tk.StringVar(value=DEFAULT_FOLDER)
        field = tk.Entry(card, textvariable=self.dir_var, **self._field_look())
        self._pack_field(field, self._button(card, "Browse", self._browse_folder))

    def _build_options(self) -> None:
        card = self._card()
        row = tk.Frame(card, bg=BG_CARD)
        row.pack(fill="x", pady=(0, self._px(4)))
        tk.Label(row, text="Format", bg=BG_CARD, fg=TXT_MUTED, font=FONT_LABEL).pack(
            side="left", padx=(0, self._px(10))
        )
        self.format_var = tk.StringVar(value=FORMAT_LABELS["best"])
        self.format_combo = ttk.Combobox(
            row,
            textvariable=self.format_var,
            values=list(FORMAT_LABELS.values()),
            state="readonly",
            width=20,
            font=FONT_SMALL,
            style="Dark.TCombobox",
        )
        self.format_combo.pack(side="left")

        grid = tk.Frame(card, bg=BG_CARD)
        grid.pack(fill="x")
        self.sub_var = self._checkbox(grid, "Download Subtitles (en, ar)", False)
        self.sponsor_var = self._checkbox(grid, "Remove Sponsors (SponsorBlock)", False)
        self.playlist_var = self._checkbox(grid, "Download Playlist", False)
        self.prefer_direct_var = self._checkbox(grid, "Prefer direct HTTP formats", False)
        # These two are saved on toggle, not just on download. The launcher
        # reads the first at the next start, before this window exists, and
        # someone who switches the second off means now.
        save = self._save_current_config
        self.auto_update_var = self._checkbox(
            grid, "Update yt-dlp & dependencies at startup", True, save
        )
        self.cookies_var = self._checkbox(grid, f"{SIGN_IN_OPTION} (cookies)", False, save)

    def _build_progress(self) -> None:
        self.progress = ttk.Progressbar(
            self, style="Accent.Horizontal.TProgressbar", mode="determinate"
        )
        self.progress.pack(fill="x", padx=self._pad, pady=(self._gap * 3 // 2, 0))

        # Only there during a download.
        self.speed_eta_frame = tk.Frame(self, bg=BG)
        self.speed_lbl = tk.Label(self.speed_eta_frame, bg=BG, fg=TXT_MUTED, font=FONT_SMALL)
        self.speed_lbl.pack(side="left")
        self.eta_lbl = tk.Label(self.speed_eta_frame, bg=BG, fg=TXT_MUTED, font=FONT_SMALL)
        self.eta_lbl.pack(side="right")

        self.status_var = tk.StringVar()
        self.status_lbl = tk.Label(
            self,
            textvariable=self.status_var,
            bg=BG,
            fg=TXT_MUTED,
            font=FONT_SMALL,
            anchor="w",
            justify="left",
        )
        self.status_lbl.pack(fill="x", padx=self._pad, pady=(self._px(4), 0))

    def _build_buttons(self) -> None:
        row = tk.Frame(self, bg=BG)
        row.pack(fill="x", padx=self._pad, pady=(self._gap, 0))
        large: dict[str, Any] = {
            "font": FONT_BTN,
            "bg": BG_CARD,
            "padx": self._px(18),
            "pady": self._px(3 if self._compact else 7),
        }
        self.btn = self._button(
            row,
            "Download",
            self._start_download,
            **{
                **large,
                "bg": ACCENT_BUTTON,
                "fg": "white",
                "activebackground": ACCENT_DARK,
                "activeforeground": "white",
                "disabledforeground": TXT_MUTED,
                "highlightbackground": BG,
            },
        )
        self.btn.pack(side="left")
        self.btn.bind("<Enter>", lambda _event: self._colour_download_button(ACCENT_DARK))
        self.btn.bind("<Leave>", lambda _event: self._colour_download_button(ACCENT_BUTTON))
        # These come and go: see _show_buttons().
        self.retry_btn = self._button(
            row, "Retry failed", self._retry_failed, **{**large, "fg": TXT_WARN}
        )
        self.open_btn = self._button(row, "Open Folder", self._open_folder, **large)
        self.copy_title_btn = self._button(row, "Copy Title", self._copy_title, **large)
        self.cancel_btn = self._button(
            row, "Cancel", self._cancel_download, **{**large, "fg": TXT_ERROR}
        )

    def _colour_download_button(self, colour: str) -> None:
        if str(self.btn["state"]) != "disabled":
            self.btn.configure(bg=colour)

    def _show_buttons(self, *buttons: tk.Button) -> None:
        """Have these beside "Download", and no others."""
        for button in (self.retry_btn, self.open_btn, self.copy_title_btn, self.cancel_btn):
            button.pack_forget()
        for button in buttons:
            button.pack(side="left", padx=(self._px(10), 0))

    def _build_history(self) -> None:
        panel = tk.Frame(self, bg=BG)
        # From the bottom, so that the thumbnail gets the room in between, and
        # only what this leaves of it.
        panel.pack(
            side="bottom",
            fill="both",
            expand=True,
            padx=self._pad,
            pady=(self._gap * 3 // 2, self._gap * 3 // 2),
        )
        header = tk.Frame(panel, bg=BG)
        header.pack(fill="x", pady=(0, self._px(4)))
        tk.Label(header, text="Recent Downloads", bg=BG, fg=TXT_MUTED, font=FONT_LABEL).pack(
            side="left"
        )
        plain: dict[str, Any] = {"bg": BG, "highlightbackground": BG, "pady": 0}
        clear = self._button(header, "Clear", self._clear_history, **plain)
        self._button(header, "Export", self._export_history, **plain).pack(side="right")
        clear.pack(side="right")

        box = tk.Frame(panel, bg=BG_CARD)
        box.pack(fill="both", expand=True)
        scrollbar = tk.Scrollbar(box, bg=BG_CARD, troughcolor=BG_INPUT, relief="flat", bd=0)
        self.hist_list = tk.Listbox(
            box,
            bg=BG_CARD,
            fg=TXT_MUTED,
            selectbackground=BG_INPUT,
            selectforeground=TXT_PRIMARY,
            relief="flat",
            bd=self._px(4),
            highlightthickness=1,
            highlightbackground=BORDER_FIELD,
            highlightcolor=TXT_PRIMARY,
            font=FONT_HIST,
            activestyle="none",
            yscrollcommand=scrollbar.set,
            height=3,  # at least; it grows with the window
        )
        scrollbar.config(command=self.hist_list.yview)  # type: ignore[arg-type]
        scrollbar.pack(side="right", fill="y")
        self.hist_list.pack(side="left", fill="both", expand=True)
        self._refresh_history_ui()

    def _build_thumbnail(self) -> None:
        """Shown once a video has one: see _display_thumbnail()."""
        self.thumb_frame = tk.Frame(self, bg=BG)
        self.thumb_label = tk.Label(self.thumb_frame, bg=BG)
        self.thumb_label.pack(side="left", padx=(0, self._px(12)))
        self.thumb_title_lbl = tk.Label(
            self.thumb_frame,
            bg=BG,
            fg=TXT_PRIMARY,
            font=FONT_SMALL,
            anchor="w",
            justify="left",
        )
        self.thumb_title_lbl.pack(side="left", fill="x", expand=True, anchor="w")
        self.thumb_title_lbl.bind(
            "<Configure>", lambda event: self.thumb_title_lbl.configure(wraplength=event.width)
        )

    def _fit_window(self) -> None:
        """Give the window its size and its place, so that no button is out of sight.

        It can be made no smaller than what its widgets ask for, with every row
        there that comes and goes. From then on it keeps the size the user gave
        it: such a row takes its room from the history.
        """
        self._show_buttons(self.retry_btn, self.open_btn, self.copy_title_btn)
        self._show_speed_eta()
        self.status_var.set("\n\n")
        self.update_idletasks()
        room = self.winfo_screenheight() - self._px(84)  # the taskbar and the title bar
        width, height = self.winfo_reqwidth(), min(self.winfo_reqheight(), room)
        self.minsize(width, height)
        self._show_buttons()
        self._hide_speed_eta()
        self.status_var.set("")

        width = max(width, self._px(780))
        height = min(height + self._px(120), room)  # a thumbnail, or more of the history
        x = max(0, (self.winfo_screenwidth() - width) // 2)
        y = max(0, (room - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self._size = (width, height)
        self.bind("<Configure>", self._on_resize)

    def _on_resize(self, _event: Any) -> None:
        # Also called for every widget inside the window.
        size = (self.winfo_width(), self.winfo_height())
        if size != self._size:
            self._size = size
            self._fit_status()

    def _fit_status(self) -> None:
        """Show the message, but not all of it if the buttons below it would leave
        the window. Why something failed is in the history as well."""
        self.status_lbl.configure(wraplength=self.winfo_width() - 2 * self._pad)
        self.status_var.set(self._message)
        text = self._message
        while len(text) > 60 and self.winfo_viewable() and self._too_high():
            text = text[:-30].rstrip()
            self.status_var.set(f"{text}\u2026")

    def _too_high(self) -> bool:
        """Whether less than a line of the history would be left."""
        self.update_idletasks()
        needed = self.winfo_reqheight() - self.hist_list.winfo_reqheight() * 2 // 3
        return needed > self.winfo_height()

    # ------------------------------------------------------------------
    # Config persistence
    # ------------------------------------------------------------------
    def _populate_from_config(self) -> None:
        cfg = self._cfg
        if cfg.get("output_dir"):
            self.dir_var.set(cfg["output_dir"])
        self.format_var.set(FORMAT_LABELS.get(cfg.get("format", "best"), FORMAT_LABELS["best"]))
        self.sub_var.set(bool(cfg.get("subtitles", False)))
        self.sponsor_var.set(bool(cfg.get("sponsorblock", False)))
        self.playlist_var.set(bool(cfg.get("playlist", False)))
        self.prefer_direct_var.set(bool(cfg.get("prefer_direct_formats", False)))
        self.cookies_var.set(bool(cfg.get("use_cookies", False)))
        self.auto_update_var.set(bool(cfg.get("auto_update", True)))

    def _save_current_config(self) -> None:
        ok = save_config(
            {
                "output_dir": self.dir_var.get().strip(),
                "format": _KEY_BY_LABEL.get(self.format_var.get(), "best"),
                "subtitles": self.sub_var.get(),
                "sponsorblock": self.sponsor_var.get(),
                "playlist": self.playlist_var.get(),
                "prefer_direct_formats": self.prefer_direct_var.get(),
                "use_cookies": self.cookies_var.get(),
                "auto_update": self.auto_update_var.get(),
            }
        )
        if not ok:
            self._set_status("Warning: could not save settings", "error")

    # ------------------------------------------------------------------
    # New version of the app
    # ------------------------------------------------------------------
    def _look_for_new_version(self) -> None:
        """On a thread of its own: it can take seconds."""
        release = newer_app_release()
        if release is not None:
            self._safe_after(0, self._show_new_version, *release)

    def _show_new_version(self, version: str, url: str) -> None:
        """A line to click, and nothing to answer: the app works as it is."""
        self.new_version_btn.configure(
            text=f"Version {version} is available", command=lambda: webbrowser.open(url)
        )
        self._pack_version(self.new_version_btn)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _safe_after(self, ms: int, func: Any, *args: Any) -> None:
        """Like self.after() but ignores calls on an already-destroyed widget.

        Only the two exceptions a torn-down interpreter actually raises are
        suppressed — a blanket ``except Exception`` here would silently swallow
        genuine Tcl threading bugs and the UI would just stop updating.
        """
        if self._destroyed:
            return
        with contextlib.suppress(RuntimeError, tk.TclError):
            self.after(ms, func, *args)

    def _on_closing(self) -> None:
        """Handle window close: cancel active download first, then destroy.

        Forces destroy after ~10 seconds (50 retries) to prevent the window
        from staying open indefinitely if the download thread blocks. An ffmpeg
        that records a live stream can need most of them (engine.py).
        """
        if self._download_active:
            if not self._closing and not self._really_close():
                return
            self._closing = True
            self._stop_worker()
            self._close_retries += 1
            if self._close_retries < 50:
                self.after(200, self._on_closing)
                return
        self._destroyed = True
        self.destroy()

    def _really_close(self) -> bool:
        self._close_question_open = True
        try:
            return messagebox.askyesno(
                "Close While Downloading?",
                "A download is still running. Close the app and cancel it?\n\n"
                "Videos that are already saved stay.",
            )
        finally:
            self._close_question_open = False

    def _stop_worker(self) -> None:
        """Make the download end soon, whatever it is doing.

        The event stops it at the next request or block of data. ffmpeg, or the
        Deno that solves YouTube's challenges, would first run to its end. An
        ffmpeg that records a live stream still finishes its file (engine.py).
        """
        self._end_new.set()
        self._cancel_event.set()
        # Drain under the lock: a plain list()+clear() loses any process the
        # worker thread registers between the two statements.
        with self._procs_lock:
            pending = list(self._child_procs)
            self._child_procs.clear()
        for proc in pending:
            _terminate(proc)

    def _set_status(self, msg: str, state: str = "idle") -> None:
        colors = {
            "idle": TXT_MUTED,
            "loading": TXT_WARN,
            "warn": TXT_WARN,
            "success": TXT_SUCCESS,
            "error": TXT_ERROR,
        }
        self.status_lbl.configure(fg=colors.get(state, TXT_MUTED))
        self._message = msg
        self._fit_status()

    def _get_urls(self) -> list[str]:
        return split_links(self.url_text.get("1.0", "end"))

    def _clipboard_text(self) -> str:
        try:
            return self.clipboard_get().strip()
        except tk.TclError:  # empty, or no text
            return ""

    def _paste_url(self) -> None:
        text = self._clipboard_text()
        if not text:
            return
        self._links_seen.update(split_links(text))
        written = self.url_text.get("1.0", "end-1c")
        between = "\n" if written and not written.endswith("\n") else ""
        self.url_text.insert("end", between + text)
        self.url_text.see("end")
        self.url_text.focus_set()

    def _auto_paste(self, _event: Any) -> None:
        """Put the links from the clipboard into an empty box, each only once.

        The clipboard still holds a link after it has been downloaded, or after
        the user has taken it out again.
        """
        if self.url_text.get("1.0", "end").strip():
            return
        links = [
            link
            for link in split_links(self._clipboard_text())
            if is_valid_url(link) and link not in self._links_seen
        ]
        if links:
            self._links_seen.update(links)
            self.url_text.insert("1.0", "\n".join(links))

    def _browse_folder(self) -> None:
        folder = filedialog.askdirectory(initialdir=resolve_folder(self.dir_var.get()))
        if folder:
            self.dir_var.set(folder)

    def _open_folder(self) -> None:
        # Not what the box says now: that may have been changed since.
        self._open_path(self._saved_in)

    def _open_path(self, folder: str) -> None:
        """Open a folder in the system file manager, with error handling."""
        if not folder:
            return
        if not os.path.isdir(folder):
            self._set_status(f"This folder is not there any more: {folder}", "error")
            return
        # The separator at the end: without it, Windows runs "Videos.exe" when
        # there is one beside the folder "Videos".
        folder = os.path.join(folder, "")
        try:
            if sys.platform == "win32":
                os.startfile(folder)  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except FileNotFoundError:
            self._set_status("Could not open folder (file manager not found)", "error")
        except OSError:
            self._set_status("Could not open folder", "error")

    def _copy_title(self) -> None:
        if self._last_title:
            self.clipboard_clear()
            self.clipboard_append(self._last_title)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    def _clear_history(self) -> None:
        if not self._history or not messagebox.askyesno(
            "Clear the History?",
            "Remove every entry from the list?\n\nThe files you downloaded are not touched.",
        ):
            return
        self._history.clear()
        if not save_history(self._history):
            self._set_status("Warning: could not save history", "error")
        self._refresh_history_ui()

    def _refresh_history_ui(self) -> None:
        self.hist_list.delete(0, "end")
        if not self._history:
            self.hist_list.insert("end", "  No downloads yet")
            self.hist_list.itemconfig(0, fg=TXT_MUTED)  # type: ignore[call-arg]
        else:
            for item in reversed(self._history):
                ts = item.get("time", "")
                title = item.get("title", "Unknown")
                status = item.get("status", "success")
                prefix = "\u2713 " if status == "success" else "\u2717 "
                color = TXT_SUCCESS if status == "success" else TXT_ERROR
                idx = self.hist_list.size()
                self.hist_list.insert("end", f"  {prefix}{ts}   {title}")
                self.hist_list.itemconfig(idx, fg=color)  # type: ignore[call-arg]

    def _select_history_entry(self, _event: Any) -> None:
        """Show where the arrow keys start from."""
        if not self.hist_list.curselection():  # type: ignore[no-untyped-call]
            self.hist_list.selection_set("active")

    def _open_history_entry(self, _event: Any) -> None:
        sel: tuple[int, ...] = self.hist_list.curselection()  # type: ignore[assignment]
        if not sel:
            return
        idx: int = int(sel[0])  # type: ignore[arg-type]
        real_idx: int = len(self._history) - 1 - idx
        if 0 <= real_idx < len(self._history):
            folder: str = str(self._history[real_idx].get("path", ""))
            self._open_path(folder)

    def _export_history(self) -> None:
        if not self._history:
            messagebox.showinfo("Export", "No history to export.")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV Files", "*.csv")],
            initialfile="yt_history.csv",
        )
        if not path:
            return
        try:
            write_history_csv(path, self._history)
        except OSError as exc:
            # Without this the traceback escapes the Tk callback and is
            # invisible under pythonw, where there is no stderr at all.
            self._set_status(f"Could not write CSV: {exc}", "error")
            return
        self._set_status(f"History exported to {os.path.basename(path)}", "success")

    # ------------------------------------------------------------------
    # Thumbnail
    # ------------------------------------------------------------------
    def _maybe_show_thumbnail(self, thumb_url: str, title: str) -> None:
        """Fetch and show the video thumbnail; a failure here is never fatal."""
        data = _fetch_thumbnail(thumb_url) if _ensure_pil() else None
        if data:
            self._safe_after(0, self._display_thumbnail, data, title)

    def _display_thumbnail(self, data: bytes, title: str) -> None:
        if not _ensure_pil():
            return
        try:
            img = _Image.open(io.BytesIO(data), formats=_THUMB_FORMATS)
            # A Short is upright, and would push the history out of the window.
            img.thumbnail((self._px(200), self._px(112)), _Image.LANCZOS)
            self._thumb_photo = _ImageTk.PhotoImage(img)
            self.thumb_label.configure(image=self._thumb_photo)
            self.thumb_title_lbl.configure(text=title)
            self.thumb_frame.pack_forget()
            self.update_idletasks()
            # A strip of it would only look like a mistake.
            needed = self.thumb_frame.winfo_reqheight() + self._px(10)
            if self.winfo_height() - self.winfo_reqheight() >= needed:
                self.thumb_frame.pack(fill="x", padx=self._pad, pady=(self._px(10), 0))
        except Exception:  # noqa: S110
            pass

    def _hide_thumbnail(self) -> None:
        self.thumb_frame.pack_forget()
        self._thumb_photo = None

    # ------------------------------------------------------------------
    # Speed / ETA helpers
    # ------------------------------------------------------------------
    def _show_speed_eta(self) -> None:
        self.speed_eta_frame.pack(
            fill="x", padx=self._pad, pady=(self._px(4), 0), after=self.progress
        )

    def _hide_speed_eta(self) -> None:
        self.speed_eta_frame.pack_forget()
        self.speed_lbl.configure(text="")
        self.eta_lbl.configure(text="")

    # ------------------------------------------------------------------
    # Progress update (called on main thread via after())
    # ------------------------------------------------------------------
    def _update_progress(self, d: dict[str, Any]) -> None:
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            downloaded = d.get("downloaded_bytes", 0)
            if total and total > 0:
                if not self._progress_determinate:
                    self.progress.stop()
                    self._progress_determinate = True
                pct = min(downloaded / total * 100, 100)
                self.progress.configure(mode="determinate")
                self.progress["value"] = pct

            speed = str(d.get("_speed_str", "")).strip()
            eta = str(d.get("_eta_str", "")).strip()
            if speed:
                self.speed_lbl.configure(text=_format_speed_label(speed))
            if eta:
                self.eta_lbl.configure(text=f"ETA {eta}")

            info: dict[str, Any] = d.get("info_dict") or {}
            pl_idx: Any = info.get("playlist_index") or info.get("playlist_autonumber")
            n_entries: Any = info.get("n_entries") or info.get("playlist_count")
            pct_str = str(d.get("_percent_str", "")).strip()
            stream_type = d.get("_stream_type", "media")

            parts: list[str] = []
            if self._queue_total > 1:
                parts.append(f"Downloading {d.get('_queue_index', 0)} / {self._queue_total} URLs")
            if pl_idx and n_entries:
                parts.append(f"Video {pl_idx} / {n_entries}")
            if not parts:
                if stream_type == "video":
                    parts.append("Downloading video")
                elif stream_type == "audio":
                    parts.append("Downloading audio")
                else:
                    parts.append("Downloading")
            parts.append(pct_str)
            self._set_status(" \u2014 ".join(parts), "loading")

        elif d["status"] == "finished":
            # Do NOT show "Merging / post-processing" here — this fires once
            # per stream (video then audio).  The real merge is reported by
            # the postprocessor hook (pp_hook).  Showing "Merging" prematurely
            # makes the audio-stream download look like a stuck merge.
            stream_type = d.get("_stream_type", "media")
            if stream_type == "video":
                self._set_status("Video stream complete \u2014 downloading audio\u2026", "loading")
                # Reset progress bar to indeterminate for the audio stream
                self._progress_determinate = False
                self.progress.stop()
                self.progress.configure(mode="indeterminate", value=0)
                self.progress.start(10)
            else:
                self._set_status("Finalizing\u2026", "loading")

    def _reset_progress_for_url(self) -> None:
        self._progress_determinate = False
        self.progress.stop()
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(10)

    # ------------------------------------------------------------------
    # Download lifecycle
    # ------------------------------------------------------------------
    def _start_download(self) -> None:
        if self._download_active:
            return
        parts = self._get_urls()
        if not parts:
            messagebox.showwarning("No URL", "Please paste a YouTube URL first.")
            return
        urls = [part for part in parts if is_valid_url(part)]
        # Words do not matter beside a link. A link that would be left out does.
        invalid = [part for part in parts if part not in urls and (not urls or is_link(part))]
        if invalid:
            messagebox.showwarning(
                "Invalid URL",
                "These don't look like YouTube URLs:\n" + "\n".join(invalid[:5]),
            )
            return

        playlist = self.playlist_var.get()
        # A channel also when the option is on: that may be from last time, and
        # there is no end to what some channels have.
        lists = [u for u in urls if is_channel_url(u) or (is_playlist_url(u) and not playlist)]
        if lists and not self._wants_all_videos(lists):
            urls = [url for url in urls if url not in lists]
            if not urls:
                self._set_status("Nothing was downloaded. The link is still in the box.", "idle")
        self._start([_Job(url, playlist or url in lists, url) for url in urls])

    @staticmethod
    def _wants_all_videos(lists: list[str]) -> bool:
        """Ask: a link to one video and a link to thousands look much the same."""
        shown = "\n".join(lists[:5])
        if len(lists) > 5:
            shown += f"\nand {len(lists) - 5} more"
        return messagebox.askyesno(
            "Download Playlist?",
            f"This leads to a playlist or channel, not to one video:\n\n{shown}\n\n"
            "Download every video in it?",
        )

    def _retry_failed(self) -> None:
        # With the settings as they are now: the folder may have been the reason.
        self._start(self._retry)

    def _start(self, jobs: list[_Job]) -> None:
        if self._download_active or not jobs:
            return
        # ffmpeg is required for video formats (merge video+audio streams)
        # and for audio extraction (FFmpegExtractAudio postprocessor)
        if not has_ffmpeg():
            messagebox.showwarning("ffmpeg Is Missing", missing_tools()[0])
            return

        self._download_active = True
        self._cancel_event.clear()
        self._end_new.clear()

        self._links_seen.update(job.typed for job in jobs)
        self._queue_total = len(jobs)
        self._progress_determinate = False

        self._save_current_config()

        # Read tkinter variables on the main thread (thread-safe)
        self._saved_in = resolve_folder(self.dir_var.get().strip() or DEFAULT_FOLDER)
        options = DownloadOptions(
            self._saved_in,
            format_preset=_KEY_BY_LABEL.get(self.format_var.get(), "best"),
            subtitles=self.sub_var.get(),
            sponsorblock=self.sponsor_var.get(),
            prefer_direct_formats=self.prefer_direct_var.get(),
            use_cookies=self.cookies_var.get(),
        )

        # UI state
        self.btn.configure(state="disabled", bg=BG_INPUT)
        self._show_buttons(self.cancel_btn)
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(10)
        self._show_speed_eta()
        self._set_status("Starting download\u2026", "loading")

        threading.Thread(target=self._download_thread, args=(jobs, options), daemon=True).start()

    def _cancel_download(self) -> None:
        self._set_status("Cancelling\u2026", "idle")
        self._stop_worker()

    def _download_thread(self, jobs: list[_Job], options: DownloadOptions) -> None:
        reports: list[UrlReport] = []
        note = ""
        try:
            with _track_child_processes(self._child_procs, self._procs_lock, self._end_new):
                sign_in = None
                if options.use_cookies:
                    reading = "Reading the sign-in from your browser\u2026"
                    self._safe_after(0, self._set_status, reading, "loading")
                    sign_in = read_sign_in(self._cancel_event)
                    if sign_in.cookies is None and not self._cancel_event.is_set():
                        # Or every batch from now on would search all browsers.
                        self._safe_after(0, self._switch_sign_in_off)
                        note = f'"{SIGN_IN_OPTION}" is off again.'
                for i, job in enumerate(jobs, 1):
                    position = f" \u2014 URL {i} / {len(jobs)}" if len(jobs) > 1 else ""
                    self._safe_after(0, self._reset_progress_for_url)
                    self._safe_after(
                        0, self._set_status, f"Fetching info{position}\u2026", "loading"
                    )
                    report = download_url(
                        job.url,
                        replace(options, playlist=job.playlist),
                        _WindowEvents(self, i),
                        self._cancel_event,
                        sign_in,
                    )
                    reports.append(report)
                    self._safe_after(0, self._add_report, report, options.output_dir)
                    if report.cancelled:
                        break
            self._safe_after(0, self._on_finished, jobs, reports, note)
        except Exception as exc:
            # download_url() never raises, so this is a bug. Show it: under
            # pythonw there is no console to print a traceback to.
            detail = friendly_error(strip_ansi(str(exc)))[:300] or type(exc).__name__
            self._safe_after(0, self._on_error, detail)
        finally:
            # Re-enable the UI FIRST. Anything that runs before this is one
            # more way to leave the app permanently disabled, which is the bug
            # this whole structure exists to prevent.
            self._safe_after(0, self._reset_ui)
            # Discard finished process refs. Mutate in place rather than
            # rebinding: _track_child_processes' closure still holds a
            # reference to this exact set, and a Popen registered as the block
            # unwinds would otherwise land in an orphaned set and never be
            # terminated on close.
            with self._procs_lock:
                self._child_procs.difference_update(
                    {p for p in self._child_procs if p.poll() is not None}
                )
        # Last, because a yes starts the next run, for which this one has to be over.
        self._safe_after(0, self._offer_sign_in, options, reports)

    # ------------------------------------------------------------------
    # Result handlers
    # ------------------------------------------------------------------
    def _add_report(self, report: UrlReport, path: str) -> None:
        """Put what came of one URL into the history."""
        for title, status, url in history_lines(report):
            self._add_history(title, path, status, url)

    def _add_history(self, title: str, path: str, status: str, url: str) -> None:
        self._history.append(
            {
                "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                "title": title,
                "path": path,
                "status": status,
                "url": url,
            }
        )
        if len(self._history) > 50:
            self._history = self._history[-50:]
        if not save_history(self._history):
            self._set_status("Warning: could not save history", "error")
        self._refresh_history_ui()

    def _reset_ui(self) -> None:
        self._download_active = False
        self._close_retries = 0
        self.progress.stop()
        self.btn.configure(state="normal", bg=ACCENT_BUTTON)
        self.cancel_btn.pack_forget()
        self._hide_speed_eta()

    def _focus_is_free(self) -> bool:
        """Whether the focus is on nothing, or on the button that was pressed."""
        try:
            return isinstance(self.focus_lastfor(), (tk.Button, type(None)))
        except KeyError:  # the open list of the formats, which tkinter does not know
            return False

    def _switch_sign_in_off(self) -> None:
        self.cookies_var.set(False)
        self._save_current_config()

    def _on_finished(self, jobs: list[_Job], reports: list[UrlReport], note: str = "") -> None:
        """Say how the run went: every URL is done, or Cancel ended it. *note* is
        what else there is to say about it."""
        items = [item for report in reports for item in report.items]
        on_disk = [i for i in items if i.status in (ItemStatus.SAVED, ItemStatus.PRESENT)]
        cancelled = any(report.cancelled for report in reports)
        clean = not cancelled and all(item.status is not ItemStatus.FAILED for item in items)

        self._hide_thumbnail()
        self._hide_speed_eta()
        self._retry, done = _left_over(jobs, reports)
        self._take_out_urls(done)
        shown = [self.retry_btn] if self._retry else []
        if on_disk:
            self._last_title = on_disk[-1].title
            shown += [self.open_btn, self.copy_title_btn]
        self._show_buttons(*shown)
        value = 0 if not on_disk else 100 if clean else 50
        self.progress.configure(mode="determinate", value=value)

        message = f"{summarise(reports)}\n{note}".strip()
        if cancelled:
            self._set_status(message, "idle")
        elif on_disk and clean:
            self._set_status(message, "success")
            # Ready for the next link, unless the user is busy somewhere else.
            if self._focus_is_free():
                self.url_text.focus_set()
        else:
            self._set_status(message if on_disk else f"\u274c  {message}", "error")

    def _offer_sign_in(self, options: DownloadOptions, reports: list[UrlReport]) -> None:
        """Ask whether to use the browser's sign-in, if YouTube wanted one.

        Here and not at the first video that needs it: a whole queue then gets
        one question, and nothing waits for the answer.
        """
        asked_for = sum(item.wants_sign_in for report in reports for item in report.items)
        if options.use_cookies or not asked_for or self._closing:
            return
        if any(report.cancelled for report in reports):
            return
        if self._close_question_open:  # the download ended under it: one at a time
            self.after(200, self._offer_sign_in, options, reports)
            return
        videos = "this video" if asked_for == 1 else f"{asked_for} of these videos"
        if messagebox.askyesno(
            "Use Your YouTube Sign-in?",
            f"YouTube wants you to sign in for {videos}.\n\n"
            "Try again with the sign-in from your browser? For that, "
            f"{HOW_TO_SIGN_IN}, and then answer Yes.{_ONLY_FIREFOX}\n\n"
            "Only the cookies of YouTube are used, and only to talk to YouTube.\n\n"
            "The makers of yt-dlp warn that YouTube can ban an account for this, for a time or "
            "for good, above all after many downloads.\n\n"
            f'This stays on until you untick "{SIGN_IN_OPTION}".',
        ):
            self.cookies_var.set(True)
            self._retry_failed()  # which saves the settings

    def _take_out_urls(self, done: set[str]) -> None:
        """Take *done* out of the URL box. More may have been typed meanwhile."""
        if done.isdisjoint(self._get_urls()):
            return  # and leave the cursor where it is
        text = without_links(self.url_text.get("1.0", "end"), done)
        self.url_text.delete("1.0", "end")
        self.url_text.insert("1.0", text)

    def _on_error(self, msg: str) -> None:
        self.progress.configure(mode="determinate", value=0)
        self._hide_thumbnail()
        self._set_status(f"\u274c  {msg[:200]}", "error")


# ---------------------------------------------------------------------------
def run_app(update_result: UpdateResult | None = None) -> None:
    """Open the main window. The launcher calls this once the update is done;
    it owns the single-instance lock for the whole run."""
    # yt-dlp still writes warnings/errors carrying the video title; if the app
    # was launched from a console with stdout redirected, an unencodable title
    # would otherwise raise inside the worker thread.
    _make_stdout_lenient()
    App(update_result).mainloop()


def main() -> int:
    """The ``yt-downloader-gui`` entry point before it moved to ``launcher:main``.

    Kept so scripts installed from older versions still start the app. yt-dlp
    is already imported by the time this runs, so the launcher reports the
    update as skipped instead of replacing packages in use.
    """
    import launcher

    return launcher.main()
