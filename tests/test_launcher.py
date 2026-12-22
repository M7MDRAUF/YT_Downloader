"""Tests for launcher.py — the startup sequence around the dependency update.

The splash window itself needs a real Tk and is covered in gui_tests/; here
it is replaced by small doubles so the ordering guarantees can be checked
under the headless tkinter stub.
"""

# pyright: reportPrivateUsage=false

import errno
import os
import pathlib
import stat
import subprocess
import sys
import threading
import tkinter as tk  # the conftest stub
from collections.abc import Callable, Sequence
from typing import Any, ClassVar

import pytest

import gui
import launcher
import updater
from updater import Outcome, UpdateResult

CURRENT = UpdateResult(Outcome.CURRENT, "Dependencies are up to date")


def recording(calls: list[Any], name: str, result: Any = None) -> Callable[..., Any]:
    """A stand-in that notes it was called, then returns *result*."""

    def record(*_args: object) -> Any:
        calls.append(name)
        return result

    return record


@pytest.fixture
def lock_path(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / ".yt_gui.lock"
    monkeypatch.setattr(launcher, "_LOCK_FILE", str(path))
    return path


@pytest.fixture
def messages(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, bool]]:
    """Dialogs the launcher showed, instead of blocking on a real messagebox."""
    shown: list[tuple[str, str, bool]] = []

    def record(title: str, text: str, error: bool = False) -> None:
        shown.append((title, text, error))

    monkeypatch.setattr(launcher, "show_message", record)
    return shown


def failing_load() -> Callable[[UpdateResult | None], None]:
    raise ImportError("DLL load failed while importing _brotli")


@pytest.fixture
def windows_app(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    """Run main() like the Windows app: from a venv whose marker bootstrap names."""
    venv = tmp_path / "venv"
    venv.mkdir()
    marker = venv / "yt-downloader-venv.json"
    marker.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(launcher, "_environment_dir", lambda: str(venv))
    monkeypatch.setenv(launcher.REPAIR_MARKER_ENV, str(marker))
    return marker


class TestSharpWindows:
    """Windows stretches, and blurs, what a program draws unless it is told not to."""

    @staticmethod
    def _awareness(call: str) -> str:
        """What Windows thinks of a new process that has run *call*."""
        code = (
            "import ctypes, launcher\n"
            f"{call}\n"
            "value = ctypes.c_int()\n"
            "ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(value))\n"
            "print(value.value)"
        )
        repo = pathlib.Path(launcher.__file__).parent
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=repo, check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    @pytest.mark.skipif(sys.platform != "win32", reason="only Windows does this")
    def test_windows_is_told(self) -> None:
        assert self._awareness("pass") == "0"  # control: Python itself does not
        # Twice, as the update window and then the app do.
        assert self._awareness("launcher.make_dpi_aware(); launcher.make_dpi_aware()") == "1"

    def test_before_the_first_window(
        self,
        monkeypatch: pytest.MonkeyPatch,
        lock_path: pathlib.Path,
        messages: list[tuple[str, str, bool]],
    ) -> None:
        calls: list[Any] = []

        class NoDisplay(tk.Tk):
            def __init__(self) -> None:
                calls.append("window")
                raise tk.TclError("no display")

        monkeypatch.setattr(launcher, "make_dpi_aware", recording(calls, "aware"))
        monkeypatch.setattr(launcher.tk, "Tk", NoDisplay)
        with pytest.raises(tk.TclError):
            launcher.UpdateSplash(threading.Event())  # as the first-start setup does
        assert calls == ["aware", "window"]

        calls.clear()
        launcher.main([], update=recording(calls, "update"), load_app=lambda: calls.append)
        assert calls == ["aware", "update", None]


class TestInstanceLock:
    def test_second_holder_is_refused(self, lock_path: pathlib.Path) -> None:
        first = launcher.acquire_instance_lock()
        assert first is not None
        try:
            assert launcher.acquire_instance_lock() is None
        finally:
            first.close()

    def test_lock_is_free_again_once_closed(self, lock_path: pathlib.Path) -> None:
        first = launcher.acquire_instance_lock()
        assert first is not None
        first.close()
        second = launcher.acquire_instance_lock()
        assert second is not None
        second.close()

    def test_a_folder_that_cannot_be_written_is_not_another_instance(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(launcher, "_LOCK_FILE", str(tmp_path / "missing" / ".yt_gui.lock"))
        with pytest.raises(OSError, match="No such file"):
            launcher.acquire_instance_lock()

    def test_a_read_only_lock_file_is_not_another_instance(self, lock_path: pathlib.Path) -> None:
        # The same PermissionError Windows gives for a lock somebody holds.
        lock_path.write_text("", encoding="utf-8")
        lock_path.chmod(stat.S_IREAD)
        if os.access(lock_path, os.W_OK):
            pytest.skip("root may write to a read-only file")
        try:
            with pytest.raises(PermissionError):
                launcher.acquire_instance_lock()
        finally:
            lock_path.chmod(stat.S_IWRITE | stat.S_IREAD)

    def test_a_drive_without_locks_is_not_another_instance(
        self, monkeypatch: pytest.MonkeyPatch, lock_path: pathlib.Path
    ) -> None:
        def no_locks(_file: Any) -> None:
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(launcher, "_lock", no_locks)
        with pytest.raises(OSError, match="No locks available"):
            launcher.acquire_instance_lock()
        os.remove(lock_path)  # Windows refuses if the file was left open


class TestStartupUpdate:
    @pytest.fixture(autouse=True)
    def _updatable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(updater, "unavailable_reason", lambda: None)

    def test_switched_off_does_not_run(self) -> None:
        ran: list[str] = []
        result = launcher.startup_update(
            ["--no-update"], cfg={}, environ={}, run=recording(ran, "run", CURRENT)
        )
        assert result is None
        assert ran == []

    def test_uses_the_saved_setting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(launcher, "load_config", lambda: {"auto_update": False})
        ran: list[str] = []
        assert launcher.startup_update([], environ={}, run=recording(ran, "run", CURRENT)) is None
        assert ran == []

    def test_unavailable_environment_is_explained_not_touched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reason = "Auto-update unavailable: pip is not installed for this Python"
        monkeypatch.setattr(updater, "unavailable_reason", lambda: reason)
        ran: list[str] = []
        result = launcher.startup_update([], cfg={}, environ={}, run=recording(ran, "run", CURRENT))
        assert result == UpdateResult(Outcome.UNAVAILABLE, reason)
        assert ran == []

    def test_runs_the_update(self) -> None:
        assert launcher.startup_update([], cfg={}, environ={}, run=lambda: CURRENT) is CURRENT


def _update_returning(
    result: UpdateResult,
) -> Callable[[updater.Progress, threading.Event], UpdateResult]:
    def update(_progress: updater.Progress, _cancel: threading.Event) -> UpdateResult:
        return result

    return update


class _DrainingSplash:
    """Consumes events like the real splash: until "done" arrives."""

    seen: ClassVar[list[tuple[str, Any]]] = []

    def __init__(self, cancel: threading.Event) -> None:
        self.cancel = cancel

    def run(self, events: launcher.Events) -> None:
        while True:
            event = events.get(timeout=10)
            type(self).seen.append(event)
            if event[0] == "done":
                return


class TestRunUpdateWithSplash:
    def test_progress_then_result_reach_the_splash(self) -> None:
        _DrainingSplash.seen = []

        def update(progress: updater.Progress, _cancel: threading.Event) -> UpdateResult:
            progress("Checking for updates\u2026", True)
            return CURRENT

        result = launcher.run_update_with_splash(update=update, splash_factory=_DrainingSplash)
        assert result is CURRENT
        assert _DrainingSplash.seen == [
            ("progress", ("Checking for updates\u2026", True)),
            ("done", CURRENT),
        ]

    def test_skip_reaches_the_update(self) -> None:
        class SkippingSplash(_DrainingSplash):
            def __init__(self, cancel: threading.Event) -> None:
                super().__init__(cancel)
                cancel.set()  # the user pressed Skip

        seen: list[bool] = []

        def update(_progress: updater.Progress, cancel: threading.Event) -> UpdateResult:
            seen.append(cancel.is_set())
            return UpdateResult(Outcome.SKIPPED, "Update check skipped")

        launcher.run_update_with_splash(update=update, splash_factory=SkippingSplash)
        assert seen == [True]

    def test_never_returns_while_pip_may_still_be_running(self) -> None:
        # If the window disappears early, loading the GUI then would import
        # packages pip is still replacing.
        window_gone = threading.Event()
        pip_done = threading.Event()
        finished: list[bool] = []

        def slow_update(_progress: updater.Progress, _cancel: threading.Event) -> UpdateResult:
            assert window_gone.wait(10)
            # pip keeps going well after the window has gone.
            threading.Timer(0.3, pip_done.set).start()
            assert pip_done.wait(10)
            finished.append(True)
            return CURRENT

        class VanishingSplash:
            def __init__(self, cancel: threading.Event) -> None:
                pass

            def run(self, events: launcher.Events) -> None:
                window_gone.set()  # returns at once, before the update finishes

        result = launcher.run_update_with_splash(update=slow_update, splash_factory=VanishingSplash)
        assert finished == [True]
        assert result is CURRENT

    def test_without_a_display_updates_headless(self) -> None:
        def no_display(_cancel: threading.Event) -> Any:
            raise tk.TclError("no display name and no $DISPLAY environment variable")

        result = launcher.run_update_with_splash(
            update=_update_returning(CURRENT), splash_factory=no_display
        )
        assert result is CURRENT

    def test_interrupted_splash_still_waits_for_pip(self) -> None:
        # Ctrl+C in the console that started the app: the check is
        # abandoned, but nothing (not the lock, not the error) goes until pip
        # has stopped.
        finished: list[bool] = []

        def check_until_cancelled(
            _progress: updater.Progress, cancel: threading.Event
        ) -> UpdateResult:
            finished.append(cancel.wait(10))
            return UpdateResult(Outcome.SKIPPED, "Update check skipped")

        class InterruptedSplash:
            def __init__(self, cancel: threading.Event) -> None:
                pass

            def run(self, events: launcher.Events) -> None:
                raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            launcher.run_update_with_splash(
                update=check_until_cancelled, splash_factory=InterruptedSplash
            )
        assert finished == [True]

    def test_crashing_update_still_releases_the_splash(self) -> None:
        def crash(_progress: updater.Progress, _cancel: threading.Event) -> UpdateResult:
            raise RuntimeError("boom")

        result = launcher.run_update_with_splash(update=crash, splash_factory=_DrainingSplash)
        assert result.outcome is Outcome.FAILED
        assert "boom" in result.message


class TestMain:
    def test_second_instance_neither_updates_nor_starts(
        self, monkeypatch: pytest.MonkeyPatch, messages: list[tuple[str, str, bool]]
    ) -> None:
        # Two launchers running pip against one environment corrupt it.
        monkeypatch.setattr(launcher, "acquire_instance_lock", lambda: None)
        calls: list[str] = []
        code = launcher.main(
            [],
            update=recording(calls, "update"),
            load_app=recording(calls, "load", lambda _result: None),
        )
        assert code == 0
        assert calls == []
        assert [title for title, _text, _error in messages] == ["Already Running"]

    def test_an_unwritable_data_folder_is_not_called_already_running(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        messages: list[tuple[str, str, bool]],
    ) -> None:
        folder = tmp_path / "missing"
        monkeypatch.setattr(launcher, "_LOCK_FILE", str(folder / ".yt_gui.lock"))
        calls: list[str] = []
        code = launcher.main(
            [],
            update=recording(calls, "update"),
            load_app=recording(calls, "load", lambda _result: None),
        )
        assert code == 1
        assert calls == []
        [(title, text, error)] = messages
        assert title == "YouTube Downloader could not start"
        assert error is True
        assert f"{folder}\n" in text  # the folder, on a line of its own
        assert "No such file or directory" in text

    def test_updates_before_loading_the_app(self, lock_path: pathlib.Path) -> None:
        calls: list[Any] = []

        def load_app() -> Callable[[UpdateResult | None], None]:
            calls.append("load")
            return lambda result: calls.append(("run", result))

        code = launcher.main([], update=recording(calls, "update", CURRENT), load_app=load_app)
        assert code == 0
        assert calls == ["update", "load", ("run", CURRENT)]

    def test_passes_the_command_line_to_the_update(self, lock_path: pathlib.Path) -> None:
        seen: list[list[str]] = []

        def update(argv: Sequence[str]) -> UpdateResult | None:
            seen.append(list(argv))
            return None

        launcher.main(["--no-update"], update=update, load_app=lambda: lambda _result: None)
        assert seen == [["--no-update"]]

    @pytest.fixture
    def held_locks(self, monkeypatch: pytest.MonkeyPatch, lock_path: pathlib.Path) -> list[Any]:
        """The lock handles main() took, kept referenced so that garbage
        collection cannot close them on main()'s behalf."""
        handles: list[Any] = []
        real_acquire = launcher.acquire_instance_lock

        def acquire() -> Any:
            handles.append(real_acquire())
            return handles[-1]

        monkeypatch.setattr(launcher, "acquire_instance_lock", acquire)
        return handles

    def test_lock_is_released_when_the_app_exits(self, held_locks: list[Any]) -> None:
        launcher.main([], update=lambda _argv: None, load_app=lambda: lambda _result: None)
        assert held_locks[0].closed

    def test_lock_is_released_when_the_app_crashes(
        self, held_locks: list[Any], messages: list[tuple[str, str, bool]]
    ) -> None:
        def crashing_app(_result: UpdateResult | None) -> None:
            raise RuntimeError("Tcl crashed")

        assert launcher.main([], update=lambda _argv: None, load_app=lambda: crashing_app) == 1
        assert held_locks[0].closed

    def test_update_that_raises_still_opens_the_app(self, lock_path: pathlib.Path) -> None:
        # A bug in the update path must cost the update, not the app.
        def broken_update(_argv: Sequence[str]) -> UpdateResult | None:
            raise RuntimeError("state file unreadable")

        opened: list[UpdateResult | None] = []
        code = launcher.main([], update=broken_update, load_app=lambda: opened.append)
        assert code == 0
        assert len(opened) == 1
        assert opened[0] is not None
        assert opened[0].outcome is Outcome.FAILED
        assert "state file unreadable" in opened[0].message

    def test_app_that_cannot_load_is_reported(
        self, lock_path: pathlib.Path, messages: list[tuple[str, str, bool]]
    ) -> None:
        # Under pythonw there is no console: a dialog is the only way to say it.
        def load_app() -> Callable[[UpdateResult | None], None]:
            raise ImportError("No module named 'yt_dlp'")

        code = launcher.main([], update=lambda _argv: None, load_app=load_app)
        assert code == 1
        assert len(messages) == 1
        _title, text, error = messages[0]
        assert error is True
        assert "No module named 'yt_dlp'" in text
        # With this Python: "python" may well be another one.
        assert os.path.dirname(sys.executable) in text
        assert '-m pip install --force-reinstall "yt-dlp[default,pin]"' in text

    def test_app_that_a_broken_update_keeps_from_loading(
        self, lock_path: pathlib.Path, messages: list[tuple[str, str, bool]]
    ) -> None:
        # The newest release is the one that broke it; only the update knows
        # the version to go back to.
        advice = 'Run: python -m pip install --force-reinstall "yt-dlp[default,pin]==2026.6.9"'
        broken = UpdateResult(Outcome.BROKEN, f"The update broke yt-dlp. {advice}")
        assert launcher.main([], update=lambda _argv: broken, load_app=failing_load) == 1
        [(_title, text, _error)] = messages
        assert advice in text
        assert text.count("pip install") == 1

    def test_windows_app_that_cannot_load_repairs_itself_next_start(
        self,
        windows_app: pathlib.Path,
        lock_path: pathlib.Path,
        messages: list[tuple[str, str, bool]],
    ) -> None:
        # Its users have no pip to run: removing the venv's marker makes the
        # next start rebuild the environment from the bundled wheels.
        assert launcher.main([], update=lambda _argv: None, load_app=failing_load) == 1
        assert not windows_app.exists()
        [(_title, text, _error)] = messages
        assert "again" in text
        assert "pip install" not in text

    def test_windows_app_broken_by_an_update_repairs_itself_next_start(
        self, windows_app: pathlib.Path, lock_path: pathlib.Path
    ) -> None:
        broken = UpdateResult(Outcome.BROKEN, "Run: python -m pip install yt-dlp==2026.6.9")
        shown: list[UpdateResult | None] = []
        launcher.main([], update=lambda _argv: broken, load_app=lambda: shown.append)
        assert not windows_app.exists()
        assert shown[0] is not None
        assert shown[0].outcome is Outcome.BROKEN
        assert "pip install" not in shown[0].message
        assert "again" in shown[0].message

    def test_broken_update_then_load_failure_still_says_start_again(
        self,
        windows_app: pathlib.Path,
        lock_path: pathlib.Path,
        messages: list[tuple[str, str, bool]],
    ) -> None:
        # The broken update already removed the marker: the repair is still on.
        broken = UpdateResult(Outcome.BROKEN, "broken")
        assert launcher.main([], update=lambda _argv: broken, load_app=failing_load) == 1
        [(_title, text, _error)] = messages
        assert "again" in text
        assert "pip install" not in text

    def test_a_marker_that_cannot_be_removed_asks_for_a_manual_reset(
        self,
        monkeypatch: pytest.MonkeyPatch,
        windows_app: pathlib.Path,
        lock_path: pathlib.Path,
        messages: list[tuple[str, str, bool]],
    ) -> None:
        # "Start again" would not help, as the next start would find the
        # marker; pip is no help to the Windows app's users either.
        stuck = windows_app.parent / "stuck"
        stuck.mkdir()
        monkeypatch.setenv(launcher.REPAIR_MARKER_ENV, str(stuck))
        assert launcher.main([], update=lambda _argv: None, load_app=failing_load) == 1
        [(_title, text, _error)] = messages
        assert str(windows_app.parent) in text
        assert "pip install" not in text

    def test_a_marker_outside_this_environment_is_left_alone(
        self,
        monkeypatch: pytest.MonkeyPatch,
        windows_app: pathlib.Path,
        lock_path: pathlib.Path,
        tmp_path: pathlib.Path,
        messages: list[tuple[str, str, bool]],
    ) -> None:
        # Inherited by something the Windows app started, say: a copy of the
        # app installed elsewhere must not delete the Windows app's marker.
        elsewhere = tmp_path / "other-venv" / "yt-downloader-venv.json"
        elsewhere.parent.mkdir()
        elsewhere.write_text("{}", encoding="utf-8")
        monkeypatch.setenv(launcher.REPAIR_MARKER_ENV, str(elsewhere))
        assert launcher.main([], update=lambda _argv: None, load_app=failing_load) == 1
        assert elsewhere.exists()
        [(_title, text, _error)] = messages
        assert "pip install" in text

    def test_the_windows_app_s_environment_is_this_python_s(self) -> None:
        # Only the venv this process runs from may be marked for a rebuild.
        assert launcher._environment_dir() == sys.prefix

    def test_the_marker_is_not_passed_on(
        self, windows_app: pathlib.Path, lock_path: pathlib.Path
    ) -> None:
        # pip, the self-test and ffmpeg are started from here.
        seen: list[str | None] = []

        def update(_argv: Sequence[str]) -> UpdateResult | None:
            seen.append(os.environ.get(launcher.REPAIR_MARKER_ENV))
            return None

        launcher.main([], update=update, load_app=lambda: lambda _result: None)
        assert seen == [None]

    def test_an_app_that_fails_while_opening_says_so(
        self,
        lock_path: pathlib.Path,
        messages: list[tuple[str, str, bool]],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Started without a console (pythonw), the traceback alone would be
        # seen by nobody.
        def run_app(_result: UpdateResult | None) -> None:
            raise RuntimeError("couldn't connect to display")

        assert launcher.main([], update=lambda _argv: None, load_app=lambda: run_app) == 1
        [(_title, text, error)] = messages
        assert error is True
        assert "couldn't connect to display" in text
        assert "Traceback" in capsys.readouterr().err

    def test_the_windows_app_says_where_the_details_are(
        self,
        windows_app: pathlib.Path,
        lock_path: pathlib.Path,
        messages: list[tuple[str, str, bool]],
    ) -> None:
        def run_app(_result: UpdateResult | None) -> None:
            raise RuntimeError("couldn't connect to display")

        assert launcher.main([], update=lambda _argv: None, load_app=lambda: run_app) == 1
        [(_title, text, _error)] = messages
        assert launcher.GUI_LOG in text
        assert windows_app.exists()  # nothing to repair: the environment loaded

    def test_real_loader_hands_over_to_the_gui(self) -> None:
        assert launcher._load_app() is gui.run_app
