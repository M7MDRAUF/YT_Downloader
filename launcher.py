"""Start the GUI: single-instance lock, dependency update, then the app.

gui.py imports yt-dlp at module level, so it is imported only once the update
has finished (updater.py explains why the order matters). Everything imported
at the top of this module is standard library or equally dependency-free.
"""

import contextlib
import ctypes
import dataclasses
import io
import os
import queue
import sys
import threading
import tkinter as tk
import traceback
from collections.abc import Callable, Mapping, Sequence
from tkinter import messagebox, ttk
from typing import Any, Protocol

import updater
from config import DATA_DIR, load_config
from theme import (
    ACCENT,
    BG,
    BG_INPUT,
    BORDER,
    FONT_SMALL,
    FONT_SUB,
    TXT_MUTED,
    TXT_PRIMARY,
    apply_icon,
    scaler,
)
from updater import Outcome, Progress, UpdateResult

_LOCK_FILE = os.path.join(DATA_DIR, ".yt_gui.lock")
_POLL_MS = 100

# Set by the Windows app (windows/bootstrap.py) to the marker file that makes
# it trust its venv. Its users have no pip to mend a broken environment with,
# so removing the marker is the repair: the next start rebuilds the venv from
# the wheels shipped with the app.
REPAIR_MARKER_ENV = "YT_DOWNLOADER_VENV_MARKER"
# Where the Windows app sends the GUI's output: pythonw has no console.
GUI_LOG = os.path.join(DATA_DIR, "gui.log")

Update = Callable[[Progress, threading.Event], UpdateResult]
AppRunner = Callable[[UpdateResult | None], None]
Events = queue.Queue[tuple[str, Any]]


class Splash(Protocol):
    def run(self, events: Events) -> None: ...


# ---------------------------------------------------------------------------
# Sharp windows
# ---------------------------------------------------------------------------


def make_dpi_aware() -> None:
    """Tell Windows that this program sizes its windows for the screen by itself.

    Otherwise, on a screen set to 125% or more, it draws them small and stretches
    the picture, and all text is blurred. Only possible before the first window
    of the process. For the scale of the main screen: Tk does not follow a window
    to a screen with another one, so there Windows still has to stretch.
    """
    if sys.platform == "win32":
        # OSError: it has been set before. AttributeError: Windows before 8.1.
        with contextlib.suppress(OSError, AttributeError):
            ctypes.OleDLL("shcore").SetProcessDpiAwareness(1)


# ---------------------------------------------------------------------------
# Single instance
# ---------------------------------------------------------------------------


def acquire_instance_lock() -> io.TextIOWrapper | None:
    """Try to acquire a single-instance advisory lock. Return the file handle
    on success, or None if another instance already holds the lock. Raises
    OSError if the lock file cannot be used at all (see lock_failure_text).

    Taken before the update: two launchers running pip against one
    environment at the same time can corrupt it. The Windows app's first
    start takes it too, before it replaces the environment the app runs from.
    """
    # Open in write mode; on Windows the file stays locked while open. That is
    # no obstacle to opening it here: a failure means the folder or the file.
    lock_fh = open(_LOCK_FILE, "w", encoding="utf-8")  # noqa: SIM115
    try:
        _lock(lock_fh)
        lock_fh.write(str(os.getpid()))
        lock_fh.flush()
        return lock_fh
    except OSError as exc:
        with contextlib.suppress(OSError):
            lock_fh.close()
        if isinstance(exc, (BlockingIOError, PermissionError)):
            return None  # what flock and msvcrt.locking say of a lock that is held
        raise


def _lock(lock_fh: io.TextIOWrapper) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)


def lock_failure_text(exc: OSError) -> str:
    """What to tell the user when acquire_instance_lock raised *exc*."""
    return (
        "YouTube Downloader cannot write to its data folder:\n"
        f"{os.path.dirname(_LOCK_FILE)}\n\n{exc.strerror or exc}\n\n"
        "Check that you may write to that folder and that the disk is not full."
    )


# ---------------------------------------------------------------------------
# The update
# ---------------------------------------------------------------------------


def startup_update(
    argv: Sequence[str],
    *,
    cfg: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    run: Callable[[], UpdateResult] | None = None,
) -> UpdateResult | None:
    """Update the dependencies unless that is switched off (then: None)."""
    settings = load_config() if cfg is None else cfg
    if not updater.auto_update_enabled(settings, argv, os.environ if environ is None else environ):
        return None
    reason = updater.unavailable_reason()
    if reason is not None:
        return UpdateResult(Outcome.UNAVAILABLE, reason)
    return (run or run_update_with_splash)()


def run_update_with_splash(
    *,
    update: Update | None = None,
    splash_factory: Callable[[threading.Event], Splash] | None = None,
) -> UpdateResult:
    """Run the update on a worker thread while the splash shows its progress."""
    do_update: Update = update or (
        lambda progress, cancel: updater.update_dependencies(progress, cancel)
    )
    cancel = threading.Event()
    events: Events = queue.Queue()
    results: list[UpdateResult] = []

    def report(message: str, skippable: bool) -> None:
        events.put(("progress", (message, skippable)))

    def work() -> None:
        outcome = UpdateResult(Outcome.FAILED, "Update failed unexpectedly")
        try:
            outcome = do_update(report, cancel)
        except Exception as exc:  # update_dependencies never raises; this is the backstop
            outcome = UpdateResult(Outcome.FAILED, f"Update failed: {exc}")
        finally:
            results.append(outcome)
            events.put(("done", outcome))  # always: the splash waits for it

    worker = threading.Thread(target=work, name="dependency-update", daemon=True)
    splash: Splash | None
    try:
        splash = (splash_factory or UpdateSplash)(cancel)
    except tk.TclError:
        splash = None  # no display: update without a window
    worker.start()
    try:
        if splash is not None:
            with contextlib.suppress(tk.TclError):  # the window died: carry on without it
                splash.run(events)
    except BaseException:
        cancel.set()  # e.g. Ctrl+C in the console: abandon the check or download
        raise
    finally:
        # Never hand over to the GUI — or, via main(), give up the lock —
        # while pip may still be running, even if the window went away early.
        worker.join()
    return results[0]


class UpdateSplash:
    """The small window on screen while the dependencies update.

    Skip (or closing the window) abandons the check or the download. Once pip
    is installing both are ignored: an interrupted install can leave a package
    half removed.
    The Windows build's first-start setup reuses it with its own title and
    message, and with nothing to skip.
    """

    def __init__(
        self,
        cancel: threading.Event,
        *,
        title: str = "Updating YouTube Downloader",
        message: str = "Checking for updates\u2026",
        skippable: bool = True,
    ) -> None:
        self._cancel = cancel
        self._skippable = skippable
        make_dpi_aware()  # not only main() opens it: the first-start setup does too
        self.root = tk.Tk()
        try:
            self._build(title, message)
        except BaseException:
            self.root.destroy()
            raise

    def _build(self, title: str, message: str) -> None:
        root = self.root
        root.title("YouTube Downloader")
        apply_icon(root)
        root.configure(bg=BG)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.skip)
        px = scaler(root)

        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True, padx=px(24), pady=px(20))

        header = tk.Frame(body, bg=BG)
        header.pack(fill="x")
        tk.Frame(header, bg=ACCENT, width=px(4)).pack(side="left", fill="y", padx=(0, px(10)))
        tk.Label(
            header,
            text=title,
            bg=BG,
            fg=TXT_PRIMARY,
            font=(FONT_SUB[0], 14, "bold"),
        ).pack(anchor="w")

        self.status_var = tk.StringVar(value=message)
        tk.Label(
            body,
            textvariable=self.status_var,
            bg=BG,
            fg=TXT_MUTED,
            font=FONT_SMALL,
            wraplength=px(380),
            justify="left",
            anchor="w",
        ).pack(fill="x", pady=(px(14), px(8)))

        style = ttk.Style(root)
        style.theme_use("default")
        style.configure(
            "Splash.Horizontal.TProgressbar",
            troughcolor=BG_INPUT,
            background=ACCENT,
            bordercolor=BG_INPUT,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=px(6),
        )
        self.progress = ttk.Progressbar(
            body, style="Splash.Horizontal.TProgressbar", mode="indeterminate", length=px(380)
        )
        self.progress.pack(fill="x")
        self.progress.start(12)

        self.skip_btn = tk.Button(
            body,
            text="Skip",
            command=self.skip,
            bg=BG_INPUT,
            fg=TXT_MUTED,
            activebackground=BORDER,
            activeforeground=TXT_PRIMARY,
            disabledforeground=BORDER,
            relief="flat",
            font=FONT_SMALL,
            cursor="hand2",
            bd=0,
            padx=px(16),
        )
        self.skip_btn.pack(anchor="e", pady=(px(14), 0), ipady=px(4))
        if not self._skippable:
            self.skip_btn.configure(state="disabled")

        root.update_idletasks()
        x = (root.winfo_screenwidth() - root.winfo_reqwidth()) // 2
        y = (root.winfo_screenheight() - root.winfo_reqheight()) // 3
        root.geometry(f"+{x}+{y}")

    def run(self, events: Events) -> None:
        """Show progress from *events* until "done" arrives, then close."""
        self.root.after(_POLL_MS, self._poll, events)
        self.root.mainloop()

    def _poll(self, events: Events) -> None:
        done = False
        try:
            while not done:
                kind, payload = events.get_nowait()
                if kind == "done":
                    done = True
                else:
                    self.show(*payload)
        except queue.Empty:
            pass
        finally:
            # Even when show() raises: a poll that stops rescheduling never
            # sees "done", and a splash that cannot be closed during an
            # install would then keep the app from ever opening.
            if done:
                self.progress.stop()
                self.root.destroy()
            else:
                self.root.after(_POLL_MS, self._poll, events)

    def show(self, message: str, skippable: bool) -> None:
        self._skippable = skippable
        self.status_var.set(message)
        self.skip_btn.configure(state="normal" if skippable else "disabled")

    def skip(self) -> None:
        if not self._skippable:
            return  # pip is installing; see the class docstring
        self._skippable = False
        self._cancel.set()
        self.status_var.set("Skipping the update\u2026")
        self.skip_btn.configure(state="disabled")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _load_app() -> AppRunner:
    """Import the GUI. Only now, after the update, may yt-dlp be loaded."""
    import gui

    return gui.run_app


def _environment_dir() -> str:
    return sys.prefix


def _repair_marker() -> str | None:
    """The Windows app's venv marker, if this process runs from that venv.

    Read once and taken out of the environment: pip, the self-test and ffmpeg
    are started from here, and a copy of the app installed elsewhere must not
    delete the Windows app's marker.
    """
    marker = os.environ.pop(REPAIR_MARKER_ENV, None)
    if not marker:
        return None
    here = os.path.normcase(os.path.realpath(_environment_dir()))
    if os.path.normcase(os.path.realpath(os.path.dirname(marker))) != here:
        return None
    return marker


def _repair(marker: str | None) -> str | None:
    """Have the Windows app rebuild its environment on its next start, and say
    what the user should do; None when this is not the Windows app."""
    if marker is None:
        return None
    try:
        os.remove(marker)
    except FileNotFoundError:
        pass  # already scheduled
    except OSError:
        return (
            f"Delete the folder {os.path.dirname(marker)} and start YouTube "
            "Downloader again: it will set up its Python environment afresh."
        )
    return (
        "Start YouTube Downloader again: it will set up its Python environment "
        "afresh from the files it came with."
    )


def _load_failure_advice(marker: str | None, update: UpdateResult | None) -> str:
    advice = _repair(marker)
    if advice:
        return (
            f"A dependency failed to load. {advice} If this keeps happening, "
            "extract a fresh copy of the app."
        )
    if update is not None and update.outcome is Outcome.BROKEN:
        return f"A dependency failed to load. {update.message}"  # which says what to run
    return (
        f"A dependency failed to load. To reinstall the dependencies:\n\n{updater.repair_advice()}"
    )


def show_message(title: str, text: str, error: bool = False) -> None:
    with contextlib.suppress(tk.TclError):  # no display: nowhere to show it
        root = tk.Tk()
        root.withdraw()
        try:
            (messagebox.showerror if error else messagebox.showinfo)(title, text, parent=root)
        finally:
            root.destroy()


def main(
    argv: Sequence[str] | None = None,
    *,
    update: Callable[[Sequence[str]], UpdateResult | None] = startup_update,
    load_app: Callable[[], AppRunner] = _load_app,
) -> int:
    """Entry point for ``yt-downloader-gui`` and ``python gui.py``.

    The lock handle is deliberately kept alive for the app's lifetime: the
    advisory lock is released when the file object is closed.
    """
    args = sys.argv[1:] if argv is None else list(argv)
    make_dpi_aware()
    repair_marker = _repair_marker()
    try:
        lock = acquire_instance_lock()
    except OSError as exc:
        show_message("YouTube Downloader could not start", lock_failure_text(exc), error=True)
        return 1
    if lock is None:
        show_message(
            "Already Running", "Another instance of YouTube Downloader is already running."
        )
        return 0
    try:
        try:
            result = update(args)
        except Exception as exc:  # a bug here must cost the update, not the app
            result = UpdateResult(Outcome.FAILED, f"Update failed: {exc}")
        if result is not None and result.outcome is Outcome.BROKEN:
            advice = _repair(repair_marker)
            if advice:
                result = dataclasses.replace(
                    result, message=f"The update broke yt-dlp and could not be undone. {advice}"
                )
        try:
            run_app = load_app()
        except Exception as exc:
            show_message(
                "YouTube Downloader could not start",
                f"{exc}\n\n{_load_failure_advice(repair_marker, result)}\n\n"
                f"The last update's log is at:\n{updater.LOG_FILE}",
                error=True,
            )
            return 1
        try:
            run_app(result)
        except Exception as exc:  # without a console (pythonw), nobody sees a traceback
            traceback.print_exc()
            where = f"\n\nThe details are in:\n{GUI_LOG}" if repair_marker else ""
            show_message(
                "YouTube Downloader stopped",
                f"An unexpected error stopped the app:\n\n{exc}{where}",
                error=True,
            )
            return 1
        return 0
    finally:
        # Close only — deliberately do NOT unlink the lock file.
        #
        # flock/msvcrt locks live on the inode, not the directory entry, so
        # unlinking would let a second instance that had already reopened the
        # path keep a valid lock on a now-nameless inode while a third instance
        # created a fresh file and locked that too — two apps running at once.
        # A leftover empty lock file is harmless: the guarantee comes from the
        # lock, not from the file's absence.
        with contextlib.suppress(OSError):
            lock.close()
