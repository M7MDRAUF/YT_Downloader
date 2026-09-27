"""The update splash, driven through a real Tk."""

import queue
import threading
import time
import tkinter as tk
from collections.abc import Callable
from typing import Any

import pytest

import launcher
import updater
from gui_tests.helpers import find_widget
from updater import CommandResult, Outcome, UpdateResult

CURRENT = UpdateResult(Outcome.CURRENT, "Dependencies are up to date")


@pytest.fixture
def splash(
    destroy_later: Callable[[tk.Misc], None],
) -> tuple[launcher.UpdateSplash, threading.Event]:
    cancel = threading.Event()
    window = launcher.UpdateSplash(cancel)
    destroy_later(window.root)
    window.root.update()
    return window, cancel


def close_window(window: launcher.UpdateSplash) -> None:
    """What the window manager's close button does: run the registered handler."""
    window.root.tk.call(window.root.protocol("WM_DELETE_WINDOW"))


class TestUpdateSplash:
    def test_opens_on_the_check_with_skip_available(
        self, splash: tuple[launcher.UpdateSplash, threading.Event]
    ) -> None:
        window, _cancel = splash
        assert window.root.winfo_viewable()
        assert window.status_var.get() == "Checking for updates\u2026"
        assert str(window.skip_btn["state"]) == "normal"

    def test_skip_cancels_the_check(
        self, splash: tuple[launcher.UpdateSplash, threading.Event]
    ) -> None:
        window, cancel = splash
        window.skip_btn.invoke()
        assert cancel.is_set()
        assert str(window.skip_btn["state"]) == "disabled"

    def test_closing_the_window_during_the_check_skips_it(
        self, splash: tuple[launcher.UpdateSplash, threading.Event]
    ) -> None:
        window, cancel = splash
        close_window(window)
        assert cancel.is_set()

    def test_install_can_be_neither_skipped_nor_closed(
        self, splash: tuple[launcher.UpdateSplash, threading.Event]
    ) -> None:
        window, cancel = splash
        window.show("Installing 2 updates: certifi, yt-dlp\u2026", False)
        assert str(window.skip_btn["state"]) == "disabled"
        window.skip_btn.invoke()  # Tk ignores invoke() on a disabled button
        close_window(window)
        assert not cancel.is_set()
        assert window.root.winfo_exists()

    def test_run_follows_progress_and_closes_when_done(
        self, destroy_later: Callable[[tk.Misc], None]
    ) -> None:
        window = launcher.UpdateSplash(threading.Event())
        destroy_later(window.root)
        events: launcher.Events = queue.Queue()
        seen: list[tuple[str, str]] = []

        def look_then_finish() -> None:
            seen.append((window.status_var.get(), str(window.skip_btn["state"])))
            events.put(("done", CURRENT))

        events.put(("progress", ("Installing 1 update: yt-dlp\u2026", False)))
        window.root.after(400, look_then_finish)
        window.run(events)  # returns once "done" is handled

        assert seen == [("Installing 1 update: yt-dlp\u2026", "disabled")]
        with pytest.raises(tk.TclError):
            window.root.winfo_exists()  # destroyed


class TestSplashForOtherWork:
    """The same window, used by the Windows build's first-start setup."""

    def test_title_message_and_no_skip(self, destroy_later: Callable[[tk.Misc], None]) -> None:
        cancel = threading.Event()
        window = launcher.UpdateSplash(
            cancel,
            title="Setting up YouTube Downloader",
            message="Preparing the first start\u2026",
            skippable=False,
        )
        destroy_later(window.root)
        window.root.update()
        find_widget(window.root, tk.Label, "Setting up YouTube Downloader")
        assert window.status_var.get() == "Preparing the first start\u2026"
        assert str(window.skip_btn["state"]) == "disabled"
        close_window(window)
        assert not cancel.is_set()
        assert window.root.winfo_exists()

    def test_gets_the_app_icon(
        self, monkeypatch: pytest.MonkeyPatch, destroy_later: Callable[[tk.Misc], None]
    ) -> None:
        iconed: list[Any] = []
        monkeypatch.setattr(launcher, "apply_icon", iconed.append)
        window = launcher.UpdateSplash(threading.Event())
        destroy_later(window.root)
        assert iconed == [window.root]


class TestRunUpdateWithTheRealSplash:
    """The worker thread and the Tk main loop together, as at startup."""

    def test_progress_from_the_worker_reaches_the_window(self) -> None:
        # A handshake, not a sleep: the worker holds its result until the
        # window has shown its progress, however slow the machine is.
        shown: list[tuple[str, str]] = []
        seen = threading.Event()

        def update(progress: updater.Progress, _cancel: threading.Event) -> UpdateResult:
            progress("Installing 1 update: yt-dlp\u2026", False)
            assert seen.wait(10), "the window never showed the progress"
            return CURRENT

        def watched_splash(cancel: threading.Event) -> launcher.UpdateSplash:
            window = launcher.UpdateSplash(cancel)

            def look() -> None:
                if window.status_var.get() != "Installing 1 update: yt-dlp\u2026":
                    window.root.after(20, look)
                    return
                shown.append((window.status_var.get(), str(window.skip_btn["state"])))
                seen.set()

            window.root.after(20, look)
            return window

        assert (
            launcher.run_update_with_splash(update=update, splash_factory=watched_splash) is CURRENT
        )
        assert shown == [("Installing 1 update: yt-dlp\u2026", "disabled")]

    def test_a_bad_progress_event_does_not_stall_the_window(
        self, destroy_later: Callable[[tk.Misc], None]
    ) -> None:
        # If one event breaks show(), polling must go on: a window that
        # never sees "done" (and ignores close during an install) would
        # keep the app from opening at all.
        window = launcher.UpdateSplash(threading.Event())
        destroy_later(window.root)
        window.root.report_callback_exception = lambda *_exc: None  # type: ignore[method-assign]
        events: launcher.Events = queue.Queue()
        events.put(("progress", ("a message without its skippable flag",)))
        window.root.after(300, lambda: events.put(("done", CURRENT)))
        window.root.after(5000, window.root.destroy)  # the safety net if it stalls
        window.run(events)
        assert events.empty(), "the window stopped polling and never saw done"

    def test_skip_ends_a_check_that_hangs(self) -> None:
        # pip stuck on a dead network: Skip has to get the user to the app.
        def hanging_pip(
            _cmd: Any,
            _timeout: float | None,
            cancel: threading.Event | None,
            _stop_when: Any = None,
        ) -> CommandResult:
            assert cancel is not None
            while not cancel.is_set():
                time.sleep(0.01)
            return CommandResult(returncode=1, stdout="", stderr="", cancelled=True)

        def update(progress: updater.Progress, cancel: threading.Event) -> UpdateResult:
            return updater.update_dependencies(
                progress,
                cancel,
                runner=hanging_pip,
                version_of=lambda _name: None,
                log_path=None,
            )

        def user_presses_skip(cancel: threading.Event) -> launcher.UpdateSplash:
            window = launcher.UpdateSplash(cancel)
            window.root.after(300, window.skip_btn.invoke)
            return window

        result = launcher.run_update_with_splash(update=update, splash_factory=user_presses_skip)
        assert result.outcome is Outcome.SKIPPED

    def test_window_waits_for_the_install(self) -> None:
        # Closing the window mid-install must neither end it nor let the GUI load.
        installed = threading.Event()

        def update(progress: updater.Progress, _cancel: threading.Event) -> UpdateResult:
            progress("Installing 1 update: yt-dlp\u2026", False)
            time.sleep(0.6)
            installed.set()
            return UpdateResult(Outcome.UPDATED, "Updated yt-dlp 2026.9.16.232951.dev0")

        def user_closes_it(cancel: threading.Event) -> launcher.UpdateSplash:
            window = launcher.UpdateSplash(cancel)
            window.root.after(300, lambda: close_window(window))
            return window

        result = launcher.run_update_with_splash(update=update, splash_factory=user_closes_it)
        assert installed.is_set()
        assert result.outcome is Outcome.UPDATED
