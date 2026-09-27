"""Colours and fonts shared by the GUI and the startup splash.

A module of its own because the splash (launcher.py) is on screen before
gui.py may be imported: gui.py loads yt-dlp, and the dependency update has to
finish before anything does.
"""

import contextlib
import os
import sys
from typing import Any

BG = "#0d1117"
BG_CARD = "#161b22"
BG_INPUT = "#21262d"
ACCENT = "#e94560"
ACCENT_DARK = "#c73652"
ACCENT_GLOW = "#ff6b84"
TXT_PRIMARY = "#f0f6fc"
TXT_MUTED = "#8b949e"
TXT_SUCCESS = "#3fb950"
TXT_ERROR = "#f85149"
TXT_WARN = "#d29922"
BORDER = "#30363d"


def _ui_font() -> str:
    """Return a platform-appropriate sans-serif font family."""
    if sys.platform == "win32":
        return "Segoe UI"
    if sys.platform == "darwin":
        return "Helvetica Neue"
    return "Helvetica"


_FONT = _ui_font()
FONT_TITLE = (_FONT, 20, "bold")
FONT_SUB = (_FONT, 11)
FONT_LABEL = (_FONT, 11, "bold")
FONT_INPUT = (_FONT, 12)
FONT_BTN = (_FONT, 12, "bold")
FONT_SMALL = (_FONT, 10)
FONT_HIST = (_FONT, 10)

# Beside the modules in both the repository and the Windows build; a plain
# `pip install .` does not ship it, and the windows simply keep Tk's default.
ICON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "icon.ico")


def apply_icon(window: Any) -> None:
    """Give *window*, and every dialog it opens later, the app icon.

    Decoration only: a missing file, or a Tk that cannot read .ico files (X11),
    leaves the default icon in place.
    """
    if not os.path.isfile(ICON_FILE):
        return
    with contextlib.suppress(Exception):
        window.iconbitmap(default=ICON_FILE)
