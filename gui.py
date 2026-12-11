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
from collections.abc import Iterator
from contextlib import AbstractContextManager
from tkinter import filedialog, messagebox, ttk
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import yt_dlp

from config import DATA_DIR, atomic_write_json, load_config, save_config
from download import (
    FORMAT_LABELS,
    DownloadError,
    _make_stdout_lenient,
    build_ydl_opts,
    classify_stream_type,
    describe_ejs_status,
    extract_and_download,
    get_ydl_version,
    has_ffmpeg,
    is_valid_url,
    playlist_metadata_opts,
)
from theme import (
    ACCENT,
    ACCENT_DARK,
    ACCENT_GLOW,
    BG,
    BG_CARD,
    BG_INPUT,
    BORDER,
    FONT_BTN,
    FONT_HIST,
    FONT_INPUT,
    FONT_LABEL,
    FONT_SMALL,
    FONT_SUB,
    FONT_TITLE,
    TXT_ERROR,
    TXT_MUTED,
    TXT_PRIMARY,
    TXT_SUCCESS,
    TXT_WARN,
    apply_icon,
)
from updater import UpdateResult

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


# yt-dlp embeds ANSI color codes in _percent_str, _speed_str, _eta_str.
# Tkinter cannot render them — they show as squares.  Strip them.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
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


# yt-dlp appends "please report this issue on https://github.com/yt-dlp/..."
# plus template/update advice; it is noise for GUI users, so drop it.
_REPORT_BOILERPLATE_RE = re.compile(
    r"[;,.]?\s*please report this issue\b.*", re.IGNORECASE | re.DOTALL
)
_ERROR_PREFIX_RE = re.compile(r"^\s*ERROR:\s*", re.IGNORECASE)
_MAX_REASON_LEN = 140

# (hint, pattern) pairs checked in order; specific causes before the generic
# "yt-dlp is broken" class, since that class also matches report boilerplate.
_FRIENDLY_ERRORS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "YouTube wants you to sign in to confirm you're not a bot. "
        "Sign in to YouTube in Firefox or Chrome, then retry.",
        re.compile(r"sign in to confirm|not a bot", re.IGNORECASE),
    ),
    (
        "This video isn't accessible (private, unavailable, or members-only).",
        re.compile(
            r"private video|video is private|video unavailable|members[- ]only", re.IGNORECASE
        ),
    ),
    (
        "YouTube is rate-limiting requests. Wait a few minutes, then retry.",
        re.compile(r"HTTP Error 429|Too Many Requests", re.IGNORECASE),
    ),
    (
        "YouTube changed something and yt-dlp can't handle it yet. Restart the app "
        "to fetch the latest yt-dlp update; if it persists, try again later.",
        re.compile(
            r"an extractor error has occurred|please report this issue"
            r"|the page needs to be reloaded|n challenge solving failed|no video formats found",
            re.IGNORECASE,
        ),
    ),
)


def _friendly_error(msg: str) -> str:
    """Prefix known yt-dlp failure classes with an actionable hint.

    Unknown messages are returned unchanged. For known classes the result is
    ``"<hint> (Reason: <raw reason>)"`` with yt-dlp's bug-report boilerplate
    and leading ``ERROR:`` removed from the reason.
    """
    hint = next((h for h, pattern in _FRIENDLY_ERRORS if pattern.search(msg)), None)
    if hint is None:
        return msg
    reason = _ERROR_PREFIX_RE.sub("", _REPORT_BOILERPLATE_RE.sub("", msg)).strip()
    if len(reason) > _MAX_REASON_LEN:
        reason = reason[: _MAX_REASON_LEN - 3].rstrip() + "..."
    return f"{hint} (Reason: {reason})" if reason else hint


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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
_HISTORY_KEYS = {"time", "title", "path", "status"}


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
                        and all(isinstance(entry[k], str) for k in _HISTORY_KEYS)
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


def history_csv_rows(history: list[dict[str, str]]) -> list[list[str]]:
    """Return *history* as CSV rows, header first."""
    rows = [list(_HISTORY_CSV_HEADER)]
    for item in history:
        rows.append(
            [
                item.get("time", ""),
                item.get("title", ""),
                item.get("path", ""),
                item.get("status", "success"),
            ]
        )
    return rows


def startup_status(update_result: UpdateResult | None, ejs_status: str) -> tuple[str, str]:
    """The (message, state) the status line opens with.

    Shows the startup dependency update's outcome, when one ran, beside the
    EJS solver readiness, so users see at a glance whether YouTube downloads
    are likely to work. Overwritten on the first action.
    """
    if update_result is None:
        return f"Ready \u2014 {ejs_status}", "idle"
    # Two lines: at the window's wrap width one line breaks mid-phrase.
    return f"{update_result.message}\n{ejs_status}", update_result.severity


def _make_card(parent: tk.Misc) -> tuple[tk.Frame, tk.Frame]:
    """Bordered card: returns (outer_border_frame, inner_content_frame)."""
    outer = tk.Frame(parent, bg=BORDER, bd=0)
    inner = tk.Frame(outer, bg=BG_CARD, bd=0)
    inner.pack(padx=1, pady=1, fill="both", expand=True)
    return outer, inner


@contextlib.contextmanager
def _track_child_processes(
    sink: set[Any], lock: AbstractContextManager[Any] | None = None
) -> Iterator[None]:
    """Register every ``Popen`` created inside the block into *sink*.

    yt-dlp spawns ffmpeg via :class:`subprocess.Popen`; tracking those handles
    lets the app terminate them on window close instead of orphaning them.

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

    subprocess.Popen.__init__ = tracking  # type: ignore[assignment]
    try:
        yield
    finally:
        subprocess.Popen.__init__ = original  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Main App
# ---------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self, update_result: UpdateResult | None = None) -> None:
        super().__init__()
        self.title("YouTube Downloader")
        apply_icon(self)
        self.configure(bg=BG)
        self.resizable(True, True)
        self.minsize(600, 500)
        self._download_active = False
        self._cancel_event = threading.Event()
        self._history: list[dict[str, str]] = load_history()
        self._last_title: str = ""
        self._thumb_photo: Any = None  # prevent GC of PhotoImage

        self._queue_total: int = 0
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
        self._set_status(*startup_status(update_result, describe_ejs_status()))
        self._center()

        self.bind(
            "<Return>",
            lambda e: (
                None
                if isinstance(e.widget, (tk.Text, tk.Entry, ttk.Entry, ttk.Combobox))
                else self._start_download()
            ),
        )
        self.protocol("WM_DELETE_WINDOW", self._on_closing)
        threading.Thread(target=self._fetch_version, daemon=True).start()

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
            thickness=6,
        )
        style.configure(
            "Dark.TCombobox",
            fieldbackground=BG_INPUT,
            background=BG_INPUT,
            foreground=TXT_PRIMARY,
            arrowcolor=TXT_MUTED,
            selectbackground=BG_INPUT,
            selectforeground=TXT_PRIMARY,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", BG_INPUT)],
            selectbackground=[("readonly", BG_INPUT)],
            selectforeground=[("readonly", TXT_PRIMARY)],
        )

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:  # pragma: no cover — 385 lines of pack() calls
        pad = 20

        # ── Header ────────────────────────────────────────────────────
        hdr = tk.Frame(self, bg=BG)
        hdr.pack(fill="x", padx=pad, pady=(pad, 6))

        tk.Frame(hdr, bg=ACCENT, width=4).pack(side="left", fill="y", padx=(0, 10))

        title_col = tk.Frame(hdr, bg=BG)
        title_col.pack(side="left")
        tk.Label(title_col, text="YouTube Downloader", bg=BG, fg=TXT_PRIMARY, font=FONT_TITLE).pack(
            anchor="w"
        )
        self.subtitle_var = tk.StringVar(value="Paste a URL, press Enter or click Download")
        tk.Label(
            title_col,
            textvariable=self.subtitle_var,
            bg=BG,
            fg=TXT_MUTED,
            font=FONT_SUB,
        ).pack(anchor="w")

        # ── URL card (multi-line Text) ────────────────────────────────
        outer, card = _make_card(self)
        outer.pack(fill="x", padx=pad, pady=(10, 0))

        tk.Label(
            card,
            text="YouTube URL(s) \u2014 one per line",
            bg=BG_CARD,
            fg=TXT_MUTED,
            font=FONT_LABEL,
        ).pack(anchor="w", padx=14, pady=(12, 2))

        url_row = tk.Frame(card, bg=BG_CARD)
        url_row.pack(fill="x", padx=14, pady=(0, 12))

        self.url_text = tk.Text(
            url_row,
            bg=BG_INPUT,
            fg=TXT_PRIMARY,
            insertbackground=TXT_PRIMARY,
            relief="flat",
            font=FONT_INPUT,
            bd=0,
            height=3,
            wrap="word",
            undo=True,
        )
        self.url_text.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 8))
        self.url_text.bind("<FocusIn>", self._auto_paste)

        tk.Button(
            url_row,
            text="Paste",
            bg=BG_INPUT,
            fg=TXT_MUTED,
            activebackground=BORDER,
            activeforeground=TXT_PRIMARY,
            relief="flat",
            font=FONT_SMALL,
            cursor="hand2",
            command=self._paste_url,
            padx=10,
        ).pack(side="left", ipady=8, anchor="n")

        # ── Save folder card ──────────────────────────────────────────
        outer2, card2 = _make_card(self)
        outer2.pack(fill="x", padx=pad, pady=(10, 0))

        tk.Label(card2, text="Save Folder", bg=BG_CARD, fg=TXT_MUTED, font=FONT_LABEL).pack(
            anchor="w", padx=14, pady=(12, 2)
        )

        dir_row = tk.Frame(card2, bg=BG_CARD)
        dir_row.pack(fill="x", padx=14, pady=(0, 12))

        self.dir_var = tk.StringVar(
            value=os.path.join(os.path.expanduser("~"), "Downloads", "YouTube")
        )
        tk.Entry(
            dir_row,
            textvariable=self.dir_var,
            bg=BG_INPUT,
            fg=TXT_PRIMARY,
            insertbackground=TXT_PRIMARY,
            relief="flat",
            font=FONT_INPUT,
            bd=0,
        ).pack(side="left", fill="x", expand=True, ipady=7, padx=(0, 8))

        tk.Button(
            dir_row,
            text="Browse",
            bg=BG_INPUT,
            fg=TXT_MUTED,
            activebackground=BORDER,
            activeforeground=TXT_PRIMARY,
            relief="flat",
            font=FONT_SMALL,
            cursor="hand2",
            command=self._browse_folder,
            padx=10,
        ).pack(side="left", ipady=7)

        # ── Options card ──────────────────────────────────────────────
        outer_opt, card_opt = _make_card(self)
        outer_opt.pack(fill="x", padx=pad, pady=(10, 0))

        tk.Label(card_opt, text="Options", bg=BG_CARD, fg=TXT_MUTED, font=FONT_LABEL).pack(
            anchor="w", padx=14, pady=(12, 2)
        )

        opts_inner = tk.Frame(card_opt, bg=BG_CARD)
        opts_inner.pack(fill="x", padx=14, pady=(0, 12))

        # Format selector
        fmt_row = tk.Frame(opts_inner, bg=BG_CARD)
        fmt_row.pack(fill="x", pady=(0, 6))

        tk.Label(fmt_row, text="Format:", bg=BG_CARD, fg=TXT_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 8)
        )

        self.format_var = tk.StringVar(value="Best Quality")
        self.format_combo = ttk.Combobox(
            fmt_row,
            textvariable=self.format_var,
            values=list(FORMAT_LABELS.values()),
            state="readonly",
            width=20,
            style="Dark.TCombobox",
        )
        self.format_combo.pack(side="left")

        # Checkboxes
        chk_row = tk.Frame(opts_inner, bg=BG_CARD)
        chk_row.pack(fill="x")

        self.sub_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            chk_row,
            text="Download Subtitles (en, ar)",
            variable=self.sub_var,
            bg=BG_CARD,
            fg=TXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TXT_PRIMARY,
            font=FONT_SMALL,
        ).pack(side="left", padx=(0, 16))

        self.sponsor_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            chk_row,
            text="Remove Sponsors (SponsorBlock)",
            variable=self.sponsor_var,
            bg=BG_CARD,
            fg=TXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TXT_PRIMARY,
            font=FONT_SMALL,
        ).pack(side="left", padx=(0, 16))

        self.playlist_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            chk_row,
            text="Download Playlist",
            variable=self.playlist_var,
            bg=BG_CARD,
            fg=TXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TXT_PRIMARY,
            font=FONT_SMALL,
        ).pack(side="left")

        perf_row = tk.Frame(opts_inner, bg=BG_CARD)
        perf_row.pack(fill="x", pady=(6, 0))

        self.prefer_direct_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            perf_row,
            text="Prefer direct HTTP formats",
            variable=self.prefer_direct_var,
            bg=BG_CARD,
            fg=TXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TXT_PRIMARY,
            font=FONT_SMALL,
        ).pack(side="left", padx=(0, 16))

        # Saved on toggle, not just on download: the launcher reads it at the
        # next start, before this window exists.
        self.auto_update_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            perf_row,
            text="Update yt-dlp & dependencies at startup",
            variable=self.auto_update_var,
            command=self._save_current_config,
            bg=BG_CARD,
            fg=TXT_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TXT_PRIMARY,
            font=FONT_SMALL,
        ).pack(side="left")

        # ── Thumbnail preview (hidden initially) ──────────────────────
        self.thumb_frame = tk.Frame(self, bg=BG)
        self.thumb_label = tk.Label(self.thumb_frame, bg=BG)
        self.thumb_label.pack(side="left", padx=(0, 12))
        self.thumb_title_lbl = tk.Label(
            self.thumb_frame,
            bg=BG,
            fg=TXT_PRIMARY,
            font=FONT_SMALL,
            wraplength=350,
            anchor="w",
            justify="left",
        )
        self.thumb_title_lbl.pack(side="left", fill="x", expand=True, anchor="w")

        # ── Progress bar ──────────────────────────────────────────────
        self.progress = ttk.Progressbar(
            self,
            style="Accent.Horizontal.TProgressbar",
            mode="indeterminate",
        )
        self.progress.pack(fill="x", padx=pad, pady=(14, 0))

        # ── Speed / ETA row (hidden initially) ────────────────────────
        self.speed_eta_frame = tk.Frame(self, bg=BG)
        self.speed_lbl = tk.Label(
            self.speed_eta_frame,
            text="",
            bg=BG,
            fg=TXT_MUTED,
            font=FONT_SMALL,
            anchor="w",
        )
        self.speed_lbl.pack(side="left")
        self.eta_lbl = tk.Label(
            self.speed_eta_frame,
            text="",
            bg=BG,
            fg=TXT_MUTED,
            font=FONT_SMALL,
            anchor="e",
        )
        self.eta_lbl.pack(side="right")

        # ── Status label ──────────────────────────────────────────────
        # Filled in by __init__ via startup_status(); overwritten on first action.
        self.status_var = tk.StringVar()
        self.status_lbl = tk.Label(
            self,
            textvariable=self.status_var,
            bg=BG,
            fg=TXT_MUTED,
            font=FONT_SMALL,
            wraplength=580,
            anchor="w",
            justify="left",
        )
        self.status_lbl.pack(fill="x", padx=pad, pady=(6, 0))

        # ── Buttons row ───────────────────────────────────────────────
        btn_row = tk.Frame(self, bg=BG)
        btn_row.pack(fill="x", padx=pad, pady=(12, 0))

        self.btn = tk.Button(
            btn_row,
            text="Download",
            bg=ACCENT,
            fg="white",
            activebackground=ACCENT_DARK,
            activeforeground="white",
            relief="flat",
            font=FONT_BTN,
            cursor="hand2",
            bd=0,
            command=self._start_download,
        )
        self.btn.pack(side="left", ipadx=24, ipady=10)
        self.btn.bind(
            "<Enter>",
            lambda e: (
                self.btn.config(bg=ACCENT_GLOW) if str(self.btn["state"]) != "disabled" else None
            ),
        )
        self.btn.bind(
            "<Leave>",
            lambda e: self.btn.config(bg=ACCENT) if str(self.btn["state"]) != "disabled" else None,
        )

        self.open_btn = tk.Button(
            btn_row,
            text="Open Folder",
            bg=BG_CARD,
            fg=TXT_MUTED,
            activebackground=BORDER,
            activeforeground=TXT_PRIMARY,
            relief="flat",
            font=FONT_BTN,
            cursor="hand2",
            bd=0,
            command=self._open_folder,
        )

        self.copy_title_btn = tk.Button(
            btn_row,
            text="Copy Title",
            bg=BG_CARD,
            fg=TXT_MUTED,
            activebackground=BORDER,
            activeforeground=TXT_PRIMARY,
            relief="flat",
            font=FONT_BTN,
            cursor="hand2",
            bd=0,
            command=self._copy_title,
        )

        self.cancel_btn = tk.Button(
            btn_row,
            text="Cancel",
            bg=BG_CARD,
            fg=TXT_ERROR,
            activebackground=BORDER,
            activeforeground=TXT_ERROR,
            relief="flat",
            font=FONT_BTN,
            cursor="hand2",
            bd=0,
            command=self._cancel_download,
        )

        # ── History panel ─────────────────────────────────────────────
        hist_hdr = tk.Frame(self, bg=BG)
        hist_hdr.pack(fill="x", padx=pad, pady=(18, 4))
        tk.Label(hist_hdr, text="Recent Downloads", bg=BG, fg=TXT_MUTED, font=FONT_LABEL).pack(
            side="left"
        )

        tk.Button(
            hist_hdr,
            text="Export",
            bg=BG,
            fg=TXT_MUTED,
            activebackground=BG,
            activeforeground=TXT_PRIMARY,
            relief="flat",
            font=FONT_SMALL,
            cursor="hand2",
            command=self._export_history,
            bd=0,
        ).pack(side="right", padx=(8, 0))

        tk.Button(
            hist_hdr,
            text="Clear",
            bg=BG,
            fg=TXT_MUTED,
            activebackground=BG,
            activeforeground=TXT_ERROR,
            relief="flat",
            font=FONT_SMALL,
            cursor="hand2",
            command=self._clear_history,
            bd=0,
        ).pack(side="right")

        outer3, card3 = _make_card(self)
        outer3.pack(fill="both", padx=pad, pady=(0, pad), expand=True)

        scrollbar = tk.Scrollbar(
            card3, bg=BG_CARD, troughcolor=BG_INPUT, relief="flat", bd=0, width=8
        )
        self.hist_list = tk.Listbox(
            card3,
            bg=BG_CARD,
            fg=TXT_MUTED,
            selectbackground=BG_INPUT,
            selectforeground=TXT_PRIMARY,
            relief="flat",
            bd=0,
            font=FONT_HIST,
            activestyle="none",
            yscrollcommand=scrollbar.set,
            height=6,
        )
        scrollbar.config(command=self.hist_list.yview)  # type: ignore[arg-type]
        self.hist_list.pack(side="left", fill="both", expand=True, padx=6, pady=6)
        scrollbar.pack(side="right", fill="y", pady=6)

        self.hist_list.bind("<Double-1>", self._history_dblclick)
        self._refresh_history_ui()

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
                "auto_update": self.auto_update_var.get(),
            }
        )
        if not ok:
            self._set_status("Warning: could not save settings", "error")

    # ------------------------------------------------------------------
    # Version check
    # ------------------------------------------------------------------
    def _fetch_version(self) -> None:
        try:
            ver = get_ydl_version()
        except Exception:
            ver = "unknown"
        self._safe_after(0, self._show_version, ver)

    def _show_version(self, ver: str) -> None:
        self.subtitle_var.set(f"Paste a URL, press Enter or click Download  \u2022  yt-dlp {ver}")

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

    def _center(self) -> None:
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        x = (self.winfo_screenwidth() - w) // 2
        y = (self.winfo_screenheight() - h) // 2
        self.geometry(f"+{x}+{y}")

    def _on_closing(self) -> None:
        """Handle window close: cancel active download first, then destroy.

        Forces destroy after ~5 seconds (25 retries) to prevent the window
        from staying open indefinitely if the download thread blocks.
        """
        if self._download_active:
            self._cancel_event.set()
            # Terminate tracked ffmpeg subprocesses to avoid orphans.  Drain
            # under the lock: a plain list()+clear() loses any process the
            # worker thread registers between the two statements.
            with self._procs_lock:
                pending = list(self._child_procs)
                self._child_procs.clear()
            for proc in pending:
                with contextlib.suppress(OSError):
                    proc.terminate()
            self._close_retries += 1
            if self._close_retries < 25:
                self.after(200, self._on_closing)
                return
        self._destroyed = True
        self.destroy()

    def _set_status(self, msg: str, state: str = "idle") -> None:
        colors = {
            "idle": TXT_MUTED,
            "loading": TXT_WARN,
            "warn": TXT_WARN,
            "success": TXT_SUCCESS,
            "error": TXT_ERROR,
        }
        self.status_var.set(msg)
        self.status_lbl.configure(fg=colors.get(state, TXT_MUTED))

    def _get_urls(self) -> list[str]:
        raw = self.url_text.get("1.0", "end").strip()
        return [u.strip() for u in raw.splitlines() if u.strip()]

    def _paste_url(self) -> None:
        try:
            text = self.clipboard_get().strip()
            self.url_text.delete("1.0", "end")
            self.url_text.insert("1.0", text)
        except Exception:  # noqa: S110
            pass

    def _auto_paste(self, _event: Any) -> None:
        if self.url_text.get("1.0", "end").strip():
            return
        try:
            text = self.clipboard_get().strip()
            # Only auto-paste lines that pass URL validation
            valid_lines = [
                ln for ln in text.splitlines() if ln.strip() and is_valid_url(ln.strip())
            ]
            if valid_lines:
                self.url_text.insert("1.0", "\n".join(valid_lines))
        except Exception:  # noqa: S110
            pass

    def _browse_folder(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.dir_var.get())
        if folder:
            self.dir_var.set(folder)

    def _open_folder(self) -> None:
        folder = self.dir_var.get().strip()
        self._open_path(folder)

    def _open_path(self, folder: str) -> None:
        """Open a folder in the system file manager, with error handling."""
        if not folder or not os.path.isdir(folder):
            return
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

    def _history_dblclick(self, _event: Any) -> None:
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
            with open(path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(history_csv_rows(self._history))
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
        """Fetch and show the video thumbnail; a failure here is never fatal.

        Guarded by _is_safe_url() so a hostile thumbnail URL cannot be used to
        reach localhost or private ranges, and capped at _MAX_THUMB_BYTES.
        """
        if not (thumb_url and _ensure_pil() and _is_safe_url(thumb_url)):
            return
        try:
            req = Request(thumb_url, headers={"User-Agent": "Mozilla/5.0"})  # noqa: S310
            with urlopen(req, timeout=_THUMB_TIMEOUT) as resp:  # noqa: S310
                thumb_data = resp.read(_MAX_THUMB_BYTES)
        except Exception:  # thumbnails are decorative — fail soft
            return
        self._safe_after(0, self._display_thumbnail, thumb_data, title)

    def _display_thumbnail(self, data: bytes, title: str) -> None:
        if not _ensure_pil():
            return
        try:
            img = _Image.open(io.BytesIO(data))
            w, h = img.size
            if w > 200:
                ratio = 200 / w
                img = img.resize((200, int(h * ratio)), _Image.LANCZOS)
            self._thumb_photo = _ImageTk.PhotoImage(img)
            self.thumb_label.configure(image=self._thumb_photo)
            self.thumb_title_lbl.configure(text=title)
            self.thumb_frame.pack(fill="x", padx=20, pady=(10, 0), before=self.progress)
        except Exception:  # noqa: S110
            pass

    def _hide_thumbnail(self) -> None:
        self.thumb_frame.pack_forget()
        self._thumb_photo = None

    # ------------------------------------------------------------------
    # Speed / ETA helpers
    # ------------------------------------------------------------------
    def _show_speed_eta(self) -> None:
        self.speed_eta_frame.pack(fill="x", padx=20, pady=(4, 0), after=self.progress)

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
        urls = self._get_urls()
        if not urls:
            messagebox.showwarning("No URL", "Please paste a YouTube URL first.")
            return
        invalid = [u for u in urls if not is_valid_url(u)]
        if invalid:
            messagebox.showwarning(
                "Invalid URL",
                "These don't look like YouTube URLs:\n" + "\n".join(invalid[:5]),
            )
            return

        # ffmpeg is required for video formats (merge video+audio streams)
        # and for audio extraction (FFmpegExtractAudio postprocessor)
        if not has_ffmpeg():
            messagebox.showwarning(
                "ffmpeg Not Found",
                "ffmpeg is required but was not found on your PATH.\n"
                "Install it from https://ffmpeg.org and restart the app.",
            )
            return

        self._download_active = True
        self._cancel_event.clear()

        self._queue_total = len(urls)
        self._progress_determinate = False

        self._save_current_config()

        # Read tkinter variables on the main thread (thread-safe)
        output_dir = self.dir_var.get().strip() or os.path.join(
            os.path.expanduser("~"), "Downloads", "YouTube"
        )
        format_key = _KEY_BY_LABEL.get(self.format_var.get(), "best")
        subtitles = self.sub_var.get()
        sponsorblock = self.sponsor_var.get()
        playlist = self.playlist_var.get()
        prefer_direct_formats = self.prefer_direct_var.get()

        # UI state
        self.btn.configure(state="disabled", bg="#444455")
        self.open_btn.pack_forget()
        self.copy_title_btn.pack_forget()
        self.cancel_btn.pack(side="left", padx=(10, 0), ipadx=20, ipady=10)
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(10)
        self._show_speed_eta()
        self._set_status("Starting download\u2026", "loading")

        threading.Thread(
            target=self._download_thread,
            args=(
                urls,
                output_dir,
                format_key,
                subtitles,
                sponsorblock,
                playlist,
                prefer_direct_formats,
            ),
            daemon=True,
        ).start()

    def _cancel_download(self) -> None:
        self._cancel_event.set()
        self._set_status("Cancelling\u2026", "idle")

    def _download_thread(
        self,
        urls: list[str],
        output_dir: str,
        format_key: str,
        subtitles: bool,
        sponsorblock: bool,
        playlist: bool,
        prefer_direct_formats: bool,
    ) -> None:
        try:
            os.makedirs(output_dir, exist_ok=True)
        except OSError as exc:
            self._safe_after(0, self._on_error, f"Cannot create folder: {exc}")
            self._safe_after(0, self._reset_ui)
            return

        # Track ffmpeg subprocesses so we can terminate them on window close.
        try:
            with _track_child_processes(self._child_procs, self._procs_lock):
                success_count = 0
                error_count = 0
                last_title = "Unknown"

                _last_hook_time = 0.0
                _current_queue_idx = 0
                _ansi_sub = _ANSI_RE.sub  # local ref avoids attribute lookup per call

                def gui_hook(d: dict[str, Any]) -> None:
                    nonlocal _last_hook_time
                    if self._cancel_event.is_set():
                        raise DownloadError("Cancelled by user")
                    # Throttle UI updates to ~5/sec; always forward "finished" status
                    now = time.monotonic()
                    if d.get("status") != "finished" and (now - _last_hook_time) < 0.2:
                        return
                    _last_hook_time = now
                    # Extract only needed fields — avoids holding a ref to the
                    # large, mutable info_dict that yt-dlp may recycle.
                    info: dict[str, Any] = d.get("info_dict") or {}

                    # Determine stream type so the UI can distinguish the
                    # separate video / audio downloads of a DASH format pair.
                    stream_type = classify_stream_type(info)

                    snap: dict[str, Any] = {
                        "status": d.get("status"),
                        "total_bytes": d.get("total_bytes"),
                        "total_bytes_estimate": d.get("total_bytes_estimate"),
                        "downloaded_bytes": d.get("downloaded_bytes", 0),
                        "_speed_str": _ansi_sub("", str(d.get("_speed_str", ""))),
                        "_eta_str": _ansi_sub("", str(d.get("_eta_str", ""))),
                        "_percent_str": _ansi_sub("", str(d.get("_percent_str", ""))),
                        "_queue_index": _current_queue_idx,
                        "_stream_type": stream_type,
                        "info_dict": {
                            "playlist_index": info.get("playlist_index"),
                            "playlist_autonumber": info.get("playlist_autonumber"),
                            "n_entries": info.get("n_entries"),
                            "playlist_count": info.get("playlist_count"),
                        },
                    }
                    self._safe_after(0, self._update_progress, snap)

                def pp_hook(d: dict[str, Any]) -> None:
                    """Check cancel during post-processing (ffmpeg merge, audio extract, etc.)."""
                    if self._cancel_event.is_set():
                        raise DownloadError("Cancelled by user")
                    status = d.get("status", "")
                    if status == "started":
                        self._safe_after(
                            0,
                            self._set_status,
                            f"Post-processing: {d.get('postprocessor', 'ffmpeg')}\u2026",
                            "loading",
                        )

                for i, url in enumerate(urls, 1):
                    if self._cancel_event.is_set():
                        break

                    _current_queue_idx = i
                    self._safe_after(0, self._reset_progress_for_url)

                    if self._queue_total > 1:
                        self._safe_after(
                            0,
                            self._set_status,
                            f"Fetching info \u2014 URL {i} / {len(urls)}\u2026",
                            "loading",
                        )
                    else:
                        self._safe_after(0, self._set_status, "Fetching info\u2026", "loading")

                    try:
                        opts = build_ydl_opts(
                            output_dir=output_dir,
                            progress_hooks=[gui_hook],
                            postprocessor_hooks=[pp_hook],
                            quiet=True,
                            format_preset=format_key,
                            subtitles=subtitles,
                            sponsorblock=sponsorblock,
                            playlist=playlist,
                            prefer_direct_formats=prefer_direct_formats,
                        )

                        if playlist:
                            # Playlist mode: use extract_flat for metadata.
                            # Full extract_info resolves every entry (~2 s each),
                            # blocking for minutes on large playlists and hanging
                            # on infinite YouTube Mix/Radio lists (list=RD…).
                            # extract_flat with playlistend=1 returns the playlist
                            # title + thumbnail in ~1-2 s without resolving entries.
                            flat_opts = playlist_metadata_opts(opts)
                            with yt_dlp.YoutubeDL(flat_opts) as flat_ydl:  # type: ignore[arg-type]
                                raw = flat_ydl.extract_info(url, download=False)
                            if not raw:
                                raise DownloadError("Could not extract playlist information")
                            info: dict[str, Any] = dict(raw)
                            title = str(info.get("title", "Unknown"))
                            thumb_url = info.get("thumbnail", "")

                            if self._cancel_event.is_set():
                                raise DownloadError("Cancelled by user")

                            self._maybe_show_thumbnail(thumb_url, title)

                            if self._cancel_event.is_set():
                                raise DownloadError("Cancelled by user")

                            # Download: yt-dlp resolves entries lazily via
                            # playlistend + lazy_playlist already in opts.
                            with yt_dlp.YoutubeDL(opts) as ydl:  # type: ignore[arg-type]
                                ydl.download([url])

                        else:
                            # Single video: full extract_info is fast (one page).
                            # Reuse the extracted info via process_info to avoid
                            # a redundant second page fetch.
                            with yt_dlp.YoutubeDL(opts) as ydl:  # type: ignore[arg-type]
                                raw = ydl.extract_info(url, download=False)
                                if not raw:
                                    raise DownloadError("Could not extract video information")
                                info = dict(raw)
                                title = str(info.get("title", "Unknown"))
                                thumb_url = info.get("thumbnail", "")

                                if self._cancel_event.is_set():
                                    raise DownloadError("Cancelled by user")

                                self._maybe_show_thumbnail(thumb_url, title)

                                if not info.get("formats") and not info.get("url"):
                                    raise DownloadError(f"No downloadable formats for: {title}")

                                if self._cancel_event.is_set():
                                    raise DownloadError("Cancelled by user")

                                extract_and_download(ydl, url, info)

                        success_count += 1
                        last_title = title
                        self._safe_after(0, self._add_history, title, output_dir, "success")

                    except DownloadError as e:
                        if "Cancelled" in str(e) or self._cancel_event.is_set():
                            self._safe_after(0, self._on_error, "Cancelled by user")
                            return
                        error_count += 1
                        err_msg = _friendly_error(_ANSI_RE.sub("", str(e)))[:300]
                        self._safe_after(
                            0, self._add_history, f"Failed: {err_msg}", output_dir, "error"
                        )
                    except Exception as e:
                        if self._cancel_event.is_set():
                            self._safe_after(0, self._on_error, "Cancelled by user")
                            return
                        error_count += 1
                        err_msg = _friendly_error(_ANSI_RE.sub("", str(e)))[:300]
                        self._safe_after(
                            0, self._add_history, f"Failed: {err_msg}", output_dir, "error"
                        )

                # All URLs processed — report accurate outcome
                if self._cancel_event.is_set() and success_count == 0:
                    self._safe_after(0, self._on_error, "Cancelled by user")
                elif self._cancel_event.is_set() and success_count > 0:
                    self._safe_after(
                        0,
                        self._on_partial,
                        output_dir,
                        last_title,
                        f"{success_count} succeeded before cancellation",
                    )
                elif error_count == 0:
                    self._safe_after(0, self._on_success, output_dir, last_title, success_count)
                elif success_count > 0:
                    self._safe_after(
                        0,
                        self._on_partial,
                        output_dir,
                        last_title,
                        f"{success_count} succeeded, {error_count} failed",
                    )
                else:
                    self._safe_after(0, self._on_error, f"All {error_count} download(s) failed")
        except Exception as exc:
            err_detail = (
                _friendly_error(_ANSI_RE.sub("", str(exc)))[:300] or "Unexpected error occurred"
            )
            self._safe_after(0, self._on_error, err_detail)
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

    # ------------------------------------------------------------------
    # Result handlers
    # ------------------------------------------------------------------
    def _add_history(self, title: str, path: str, status: str) -> None:
        self._history.append(
            {
                "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                "title": title,
                "path": path,
                "status": status,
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
        self.btn.configure(state="normal", bg=ACCENT, text="Download")
        self.btn.bind(
            "<Enter>",
            lambda e: (
                self.btn.config(bg=ACCENT_GLOW) if str(self.btn["state"]) != "disabled" else None
            ),
        )
        self.btn.bind(
            "<Leave>",
            lambda e: self.btn.config(bg=ACCENT) if str(self.btn["state"]) != "disabled" else None,
        )
        self.cancel_btn.pack_forget()
        self._hide_speed_eta()

    def _on_success(self, output_dir: str, title: str, count: int) -> None:
        self.progress.configure(mode="determinate", value=100)
        self._last_title = title
        self._hide_thumbnail()
        self.open_btn.pack(side="left", padx=(10, 0), ipadx=20, ipady=10)
        self.copy_title_btn.pack(side="left", padx=(10, 0), ipadx=20, ipady=10)

        msg = f"Download complete \u2014 {title}"
        if count > 1:
            msg = f"All {count} downloads complete \u2014 last: {title}"
        self._set_status(msg, "success")

        self.url_text.delete("1.0", "end")
        self.url_text.focus_set()

    def _on_partial(self, output_dir: str, title: str, msg: str) -> None:
        self.progress.configure(mode="determinate", value=50)  # partial: some succeeded
        self._last_title = title
        self._hide_thumbnail()
        self.open_btn.pack(side="left", padx=(10, 0), ipadx=20, ipady=10)
        self.copy_title_btn.pack(side="left", padx=(10, 0), ipadx=20, ipady=10)
        self._set_status(msg, "error")

    def _on_error(self, msg: str) -> None:
        self.progress.configure(mode="determinate", value=0)
        self._hide_thumbnail()
        if "Cancelled" in msg:
            self._set_status("Download cancelled.", "idle")
        else:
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
