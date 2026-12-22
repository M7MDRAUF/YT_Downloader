"""Real-Tk GUI tests: they build actual windows, so they need a display.

Run them on their own — tests/conftest.py swaps tkinter for a stub, and a
single pytest process cannot have both:

    python -m pytest gui_tests

On Linux without a desktop, use ``xvfb-run -a python -m pytest gui_tests``.
Everything here is skipped when no display is available, unless
``REQUIRE_DISPLAY=1`` is set: then the run fails. CI sets it, so that a broken
display there cannot pass for a successful run of no tests at all.
"""

import contextlib
import gc
import os
import pathlib
import tkinter as tk
from collections.abc import Callable, Iterator

import pytest

from tests.helpers import cookie_stores_locked


def _why_tk_is_unusable() -> str | None:
    if not hasattr(tk.Tk, "mainloop"):
        return "tkinter is stubbed out: run gui_tests in their own pytest invocation"
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        return f"no display: {exc}"
    root.destroy()
    return None


_SKIP_REASON = _why_tk_is_unusable()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _SKIP_REASON is None:
        return
    if os.environ.get("REQUIRE_DISPLAY") == "1":
        raise pytest.UsageError(f"REQUIRE_DISPLAY=1, but the tests cannot run: {_SKIP_REASON}")
    skip = pytest.mark.skip(reason=_SKIP_REASON)
    for item in items:
        if "gui_tests" in item.nodeid:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _no_earlier_windows() -> None:
    """Free the windows of the tests before this one, here on the main thread.

    The app only ever has one. Python frees the others whenever it next collects
    garbage, on whatever thread that happens to be. On a worker it then takes a
    second for each of their variables, as tkinter waits for a main loop that
    has long ended, and until it is done nobody else can collect garbage, which
    the engine does before it deletes what a cancel left.
    """
    gc.collect()


@pytest.fixture(autouse=True)
def _isolated_user_data(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """Never read or write the real settings, history or lock."""
    import config
    import gui
    import launcher
    import updater

    monkeypatch.setattr(config, "CONFIG_FILE", str(tmp_path / ".yt_config.json"))
    monkeypatch.setattr(gui, "HISTORY_FILE", str(tmp_path / ".yt_history.json"))
    monkeypatch.setattr(launcher, "_LOCK_FILE", str(tmp_path / ".yt_gui.lock"))
    monkeypatch.setattr(updater, "LOG_FILE", str(tmp_path / "update.log"))
    monkeypatch.setattr(updater, "STATE_FILE", str(tmp_path / "update_state.json"))
    monkeypatch.setattr(gui, "missing_tools", list)  # whatever this computer lacks
    # Its thread holds on to the window, and gives up on a main loop that does
    # not run, as in most tests, only after a second.
    monkeypatch.setattr(gui.App, "_fetch_version", lambda _self: None)
    # A failed start of the Windows app deletes the file this variable names.
    monkeypatch.delenv(launcher.REPAIR_MARKER_ENV, raising=False)


@pytest.fixture(autouse=True)
def _no_browser_cookies() -> Iterator[None]:
    """Fail a test that tried to open a real browser's cookies."""
    with cookie_stores_locked() as opened:
        yield
    assert not opened, f"the test tried to open the cookies of {', '.join(opened)}"


@pytest.fixture
def destroy_later() -> Iterator[Callable[[tk.Misc], None]]:
    """Register windows to close at teardown, even when a test fails."""
    roots: list[tk.Misc] = []
    yield roots.append
    for root in roots:
        with contextlib.suppress(tk.TclError):
            root.destroy()
