"""Shared test fixtures.

Two jobs, both about making the suite hermetic:

1. Install a minimal ``tkinter`` stub *once*, before any test module imports
   ``gui``, so the GUI module is importable without a display.
2. Fail every test that opens the browser cookie stores of whoever runs
   pytest. They are private, and what is in them differs from machine to
   machine.
"""

import sys
import types
from collections.abc import Iterator

import pytest

from tests.helpers import FakeBrowsers, cookie_stores_locked, no_network
from tests.media import Tube, local_tube


def _install_tkinter_stub() -> None:
    """Register a stub ``tkinter`` in sys.modules if the real one is unusable."""
    tk = types.ModuleType("tkinter")
    widget_names = (
        "Tk",
        "Frame",
        "Label",
        "Misc",
        "Widget",
        "StringVar",
        "BooleanVar",
        "IntVar",
        "Text",
        "Entry",
        "Listbox",
        "Scrollbar",
        "OptionMenu",
        "Checkbutton",
        "Button",
        "PhotoImage",
    )
    for name in widget_names:
        setattr(tk, name, type(name, (), {}))

    # gui._safe_after suppresses tk.TclError, so the stub must expose it.
    tk.TclError = type("TclError", (Exception,), {})  # type: ignore[attr-defined]

    constants = {
        "END": "end",
        "NORMAL": "normal",
        "DISABLED": "disabled",
        "SINGLE": "single",
        "X": "x",
        "Y": "y",
        "BOTH": "both",
        "LEFT": "left",
        "RIGHT": "right",
        "TOP": "top",
        "BOTTOM": "bottom",
        "W": "w",
        "E": "e",
    }
    for key, value in constants.items():
        setattr(tk, key, value)

    filedialog = types.ModuleType("tkinter.filedialog")
    filedialog.askdirectory = lambda *_a, **_k: ""  # type: ignore[attr-defined]
    filedialog.asksaveasfilename = lambda *_a, **_k: ""  # type: ignore[attr-defined]

    ttk = types.ModuleType("tkinter.ttk")
    for name in ("Progressbar", "Combobox", "Style"):
        setattr(ttk, name, type(name, (), {}))

    messagebox = types.ModuleType("tkinter.messagebox")
    for name in ("showerror", "showinfo", "showwarning", "askyesno"):
        setattr(messagebox, name, lambda *_a, **_k: None)

    tk.filedialog = filedialog  # type: ignore[attr-defined]
    sys.modules["tkinter"] = tk
    sys.modules["tkinter.filedialog"] = filedialog
    sys.modules["tkinter.ttk"] = ttk
    sys.modules["tkinter.messagebox"] = messagebox


_install_tkinter_stub()


@pytest.fixture(autouse=True, scope="session")
def cookie_stores() -> Iterator[list[str]]:
    """For the whole session, so that it covers fixtures of any scope."""
    with cookie_stores_locked() as opened:
        yield opened


@pytest.fixture(autouse=True)
def _no_browser_cookies(cookie_stores: list[str]) -> Iterator[None]:
    """Fail a test that tried to open a real browser's cookies."""
    yield
    opened = list(cookie_stores)
    cookie_stores.clear()
    assert not opened, f"the test tried to open the cookies of {', '.join(opened)}"


@pytest.fixture
def browsers(monkeypatch: pytest.MonkeyPatch) -> FakeBrowsers:
    """The user's browsers: none are installed until the test adds one."""
    fake = FakeBrowsers()
    monkeypatch.setattr("yt_dlp.cookies.extract_cookies_from_browser", fake)
    return fake


@pytest.fixture(autouse=True)
def _no_real_update_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep the updater's log and state out of the real data directory and venv,
    and do not ask GitHub about new versions."""
    import updater

    scratch = tmp_path_factory.mktemp("update-files")
    monkeypatch.setattr(updater, "LOG_FILE", str(scratch / "update.log"))
    monkeypatch.setattr(updater, "STATE_FILE", str(scratch / "update_state.json"))
    monkeypatch.setattr(updater, "RELEASE_FILE", str(scratch / "app-release.json"))
    monkeypatch.setattr(updater, "_fetch_latest_release", no_network)


@pytest.fixture(autouse=True)
def _not_the_windows_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed start of the Windows app deletes the file this variable names."""
    import launcher

    monkeypatch.delenv(launcher.REPAIR_MARKER_ENV, raising=False)


@pytest.fixture
def tube() -> Iterator[Tube]:
    """A local YouTube for the real yt-dlp to download from: see tests/media.py."""
    with local_tube() as running:
        yield running
