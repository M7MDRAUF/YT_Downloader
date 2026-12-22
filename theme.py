"""Colours and fonts shared by the GUI and the startup splash.

A module of its own because the splash (launcher.py) is on screen before
gui.py may be imported: gui.py loads yt-dlp, and the dependency update has to
finish before anything does.
"""

import contextlib
import os
import sys
from collections.abc import Callable
from typing import Any

BG = "#0d1117"
BG_CARD = "#161b22"
BG_INPUT = "#21262d"
ACCENT = "#e94560"
# White text on ACCENT is hard to read (3.8:1). These two have the 4.5:1 that
# WCAG asks for.
ACCENT_BUTTON = "#d42f4b"
ACCENT_DARK = "#c73652"
TXT_PRIMARY = "#f0f6fc"
TXT_MUTED = "#8b949e"
TXT_SUCCESS = "#3fb950"
TXT_ERROR = "#f85149"
TXT_WARN = "#d29922"
TXT_LINK = "#58a6ff"
BORDER = "#30363d"
BORDER_FIELD = "#6e7681"  # around what can be used: 3:1 against both sides


def _ui_font() -> str:
    """Return a platform-appropriate sans-serif font family."""
    if sys.platform == "win32":
        return "Segoe UI"
    if sys.platform == "darwin":
        return "Helvetica Neue"
    return "Helvetica"


_FONT = _ui_font()
FONT_TITLE = (_FONT, 20, "bold")
FONT_HEADING = (_FONT, 14, "bold")  # the title where there is less room for one
FONT_SUB = (_FONT, 11)
FONT_LABEL = (_FONT, 11, "bold")
FONT_INPUT = (_FONT, 12)
FONT_BTN = (_FONT, 12, "bold")
FONT_SMALL = (_FONT, 10)
FONT_HIST = (_FONT, 10)
FONT_LINK = (_FONT, 10, "underline")

# Beside the modules in both the repository and the Windows build; a plain
# `pip install .` does not ship it, and the windows simply keep Tk's default.
ICON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "icon.ico")


def scaler(window: Any) -> Callable[[float], int]:
    """What turns a number of pixels into as many as look the same on the screen
    of *window*.

    Tk does this itself for fonts, whose sizes are in points, and for nothing
    else: at 200% the texts would be twice as large and the gaps the same.
    """
    factor = max(1.0, window.winfo_fpixels("1i") / 96)
    return lambda pixels: round(pixels * factor)


def apply_icon(window: Any) -> None:
    """Give *window*, and every dialog it opens later, the app icon.

    Decoration only: a missing file, or a Tk that cannot read .ico files (X11),
    leaves the default icon in place.
    """
    if not os.path.isfile(ICON_FILE):
        return
    with contextlib.suppress(Exception):
        window.iconbitmap(default=ICON_FILE)
