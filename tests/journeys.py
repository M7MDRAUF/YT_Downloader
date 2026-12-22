"""Run a whole download the way a user does, and report what they would see.

``run_gui`` types links into the window and presses Download, ``open_window``
keeps the window for more than that, and ``run_cli`` runs the command. They
return what is on disk and what the user was told, and nothing about how the
app got there, so the tests written against them survive moving code between
modules. This file is the only one that knows private
names: when the app's internals move, change it here and not in the tests.

Pair these with the ``tube`` fixture (see ``tests/media.py``).
"""

import _thread
import contextlib
import io
import os
import pathlib
import re
import tempfile
import threading
import traceback
import types
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from unittest import mock

import config
import download
import gui
from tests.media import HarnessError

# What yt-dlp leaves beside a file it has not finished.
_UNFINISHED_RE = re.compile(r"\.(part|ytdl|temp\.\w+|part-Frag\d+(\.part)?|f\d+\.\w+)$")


@dataclass(frozen=True)
class Run:
    """The outcome of one press of Download, or of one command."""

    files: dict[str, bytes]  # everything below the output folder, by relative path
    ok: bool  # the app called it a success
    text: str  # everything the user can read once it is over

    @property
    def finished(self) -> dict[str, bytes]:
        """The files that look complete to the user, whatever is in them."""
        return {name: data for name, data in self.files.items() if not _UNFINISHED_RE.search(name)}


@dataclass(frozen=True)
class GuiRun(Run):
    status: str  # the final status line
    state: str  # and its colour: "success", "error", "warn" or "idle"
    history: list[dict[str, str]]  # entries added by this run, oldest first
    urls_left: list[str]  # still in the URL box, so one press starts them again
    can_retry: bool  # "Retry failed" is on offer
    questions: list[str]  # that the window asked before it began


@dataclass(frozen=True)
class CliRun(Run):
    exit_code: int


class Cancel:
    """The user cancelling at a moment the test chooses.

    Pass one to ``run_gui`` or ``run_cli`` and call it from any thread, for
    example from ``route.hold(cancel)``. It presses the Cancel button of the
    window, or Ctrl+C in the terminal. A run that ends without it having been
    called raises ``HarnessError``: the moment the test waits for never came.
    """

    def __init__(self) -> None:
        self._press: Callable[[], object] | None = None
        self._pressed = False

    def __call__(self) -> None:
        if self._press is None:
            raise HarnessError("cancelled before the run began, or after it ended")
        self._press()
        self._pressed = True

    @contextlib.contextmanager
    def _connected_to(self, press: Callable[[], object]) -> Iterator[None]:
        self._press, self._pressed = press, False
        try:
            yield
        finally:
            self._press = None
        if not self._pressed:
            raise HarnessError("the run ended before the moment to cancel came")


def _files_below(folder: pathlib.Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------


class _Var:
    """A tk variable: the stub's have no methods."""

    def __init__(self, value: Any = "") -> None:
        self._value = value

    def get(self) -> Any:
        return self._value

    def set(self, value: Any) -> None:
        self._value = value


class _UrlBox:
    """The URL text field, for the calls that take or replace all of it."""

    def __init__(self, text: str) -> None:
        self.text = text

    def get(self, _first: str, _last: str) -> str:
        return self.text

    def delete(self, _first: str, _last: str) -> None:
        self.text = ""

    def insert(self, _index: str, text: str) -> None:
        self.text += text

    def focus_set(self) -> None:
        pass


class _InlineThread(threading.Thread):
    """A worker that has finished by the time start() returns."""

    def start(self) -> None:
        self.run()


class _HeadlessApp(gui.App):
    """The real App on top of stand-in widgets.

    A widget or attribute the app starts to use has to be added here. It is a
    plain list on purpose: an automatic stand-in for unknown names would
    answer True to an option this file has never heard of.
    """

    def __init__(  # deliberately without super().__init__(): there is no display
        self, urls: Sequence[str], output_dir: pathlib.Path, options: dict[str, Any]
    ) -> None:
        self.said: list[tuple[str, str]] = []  # every (status line, state)
        self.on_history: Callable[[], object] | None = None
        self.on_status: Callable[[str], object] | None = None

        self._download_active = False
        self._destroyed = False
        self._cancel_event = threading.Event()
        self._end_new = threading.Event()
        self._history = []
        self._last_title = ""
        self._saved_in = ""
        self._thumb_photo = None
        self._queue_total = 0
        self._retry = []
        self._links_seen = set()
        self._closing = False
        self._px = round
        self._pad = 20
        self._close_question_open = False
        self._progress_determinate = False
        self._close_retries = 0
        self._child_procs = set()
        self._procs_lock = threading.Lock()

        variables = {
            "dir_var": str(output_dir),
            "format_var": gui.FORMAT_LABELS[options.pop("format_preset")],
            "sub_var": options.pop("subtitles"),
            "sponsor_var": options.pop("sponsorblock"),
            "playlist_var": options.pop("playlist"),
            "prefer_direct_var": options.pop("prefer_direct_formats"),
            "cookies_var": options.pop("use_cookies"),
            "auto_update_var": True,
            "status_var": "",
        }
        for name, value in variables.items():
            setattr(self, name, _Var(value))
        self.url_text: Any = _UrlBox("\n".join(urls))
        for name in (
            "btn",
            "cancel_btn",
            "copy_title_btn",
            "eta_lbl",
            "hist_list",
            "open_btn",
            "progress",
            "retry_btn",
            "speed_eta_frame",
            "speed_lbl",
            "status_lbl",
            "thumb_frame",
            "thumb_label",
            "thumb_title_lbl",
        ):
            setattr(self, name, mock.MagicMock(name=name))

    def after(self, _ms: Any, func: Any = None, *args: Any) -> str:  # type: ignore[override]
        """Run it now, on the worker: the order of events is then the same
        every time, and what the worker does next has already happened."""
        func(*args)
        return ""

    def focus_lastfor(self) -> None:
        return None

    def winfo_viewable(self) -> bool:  # type: ignore[override]
        return False

    def winfo_width(self) -> int:
        return 800

    def _set_status(self, msg: str, state: str = "idle") -> None:
        super()._set_status(msg, state)
        self.said.append((msg, state))
        if self.on_status is not None:
            self.on_status(msg)

    def _add_history(self, *args: Any, **kwargs: Any) -> None:
        super()._add_history(*args, **kwargs)
        if self.on_history is not None:
            self.on_history()


def _is_shown(button: Any) -> bool:
    calls = [name for name, _args, _kwargs in button.method_calls if name.startswith("pack")]
    return calls[-1:] == ["pack"]


class Window:
    """The open window. ``open_window`` makes one."""

    def __init__(self, app: _HeadlessApp, output_dir: pathlib.Path, ask: mock.MagicMock) -> None:
        self._app = app
        self._output_dir = output_dir
        self._ask = ask

    def type(self, text: str) -> None:
        """Add a line to the URL box, at any moment."""
        self._app.url_text.text += f"\n{text}"

    def set_folder(self, folder: pathlib.Path) -> None:
        self._app.dir_var.set(str(folder))
        self._output_dir = folder

    def download(self, **moments: Any) -> GuiRun:
        """Press Download and wait until it is done. See ``run_gui``."""
        return self._press(self._app._start_download, **moments)

    def refused_by_download(self) -> list[str]:
        """Press Download, which must complain. What it names, one by one."""
        with mock.patch.object(gui.messagebox, "showwarning") as warned:
            self._app._start_download()
        text: str = warned.call_args.args[1]
        return text.splitlines()[1:]

    def folder_opened(self) -> str:
        """Press "Open Folder"."""
        with mock.patch.object(self._app, "_open_path") as opened:
            self._app._open_folder()
        folder: str = opened.call_args.args[0]
        return folder

    def settings(self) -> dict[str, Any]:
        """What the next start of the app would find."""
        return config.load_config()

    def retry(self, **moments: Any) -> GuiRun:
        """The same for "Retry failed"."""
        if not _is_shown(self._app.retry_btn):
            raise HarnessError("there is no retry button to press")
        return self._press(self._app._retry_failed, **moments)

    def _press(
        self,
        button: Callable[[], None],
        *,
        cancel: Cancel | None = None,
        on_history: Callable[[], object] | None = None,
        on_status: Callable[[str], object] | None = None,
    ) -> GuiRun:
        app = self._app
        app.said.clear()
        app.on_history, app.on_status = on_history, on_status
        self._ask.reset_mock()
        before = len(app._history)
        connected = cancel._connected_to(app._cancel_download) if cancel else None
        with connected or contextlib.nullcontext():
            button()
        if not app.said:
            raise HarnessError("the app refused to start the download")
        if app._download_active:
            raise HarnessError("the worker ended without giving the window back")
        status, state = app.said[-1]
        history = app._history[before:]
        return GuiRun(
            files=_files_below(self._output_dir),
            ok=state == "success",
            text="\n".join([status, *(entry["title"] for entry in history)]),
            status=status,
            state=state,
            history=history,
            urls_left=app._get_urls(),
            can_retry=_is_shown(app.retry_btn),
            questions=[call.args[1] for call in self._ask.call_args_list],
        )


@contextlib.contextmanager
def open_window(
    urls: str | Sequence[str],
    output_dir: pathlib.Path,
    *,
    format_preset: str = "best",
    subtitles: bool = False,
    sponsorblock: bool = False,
    playlist: bool = False,
    prefer_direct_formats: bool = False,
    use_cookies: bool = False,
    answer: bool = False,
) -> Iterator[Window]:
    """Open the window with *urls* in the box and the options set.

    *answer* is what the user says to every question.
    """
    options = {
        "format_preset": format_preset,
        "subtitles": subtitles,
        "sponsorblock": sponsorblock,
        "playlist": playlist,
        "prefer_direct_formats": prefer_direct_formats,
        "use_cookies": use_cookies,
    }
    app = _HeadlessApp([urls] if isinstance(urls, str) else urls, output_dir, options)
    # Only gui's own view of the module: the server and yt-dlp need real threads.
    inline = types.SimpleNamespace(**{**vars(threading), "Thread": _InlineThread})
    with (
        tempfile.TemporaryDirectory() as user_data,
        mock.patch.object(config, "CONFIG_FILE", os.path.join(user_data, "config.json")),
        mock.patch.object(gui, "HISTORY_FILE", os.path.join(user_data, "history.json")),
        mock.patch.object(gui, "has_ffmpeg", return_value=True),
        mock.patch.object(gui, "threading", inline),
        mock.patch.object(gui.messagebox, "askyesno", return_value=answer) as ask,
    ):
        yield Window(app, output_dir, ask)


def run_gui(
    urls: str | Sequence[str],
    output_dir: pathlib.Path,
    *,
    cancel: Cancel | None = None,
    on_history: Callable[[], object] | None = None,
    on_status: Callable[[str], object] | None = None,
    **options: Any,
) -> GuiRun:
    """Put *urls* in the window, press Download and wait until it is done.

    *on_history* is called after every entry added to the history, which is
    the moment between one URL of a queue and the next. *on_status* gets every
    status line. For the other options see ``open_window``.
    """
    with open_window(urls, output_dir, **options) as window:
        return window.download(cancel=cancel, on_history=on_history, on_status=on_status)


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def run_cli(
    args: Sequence[str], output_dir: pathlib.Path, *, cancel: Cancel | None = None
) -> CliRun:
    """Run ``yt-downloader *args -o output_dir`` in this process."""
    output = io.StringIO()
    exit_code = 0
    with (
        contextlib.redirect_stdout(output),
        contextlib.redirect_stderr(output),
        mock.patch.object(download, "has_ffmpeg", return_value=True),
        cancel._connected_to(_thread.interrupt_main) if cancel else contextlib.nullcontext(),
    ):
        try:
            download.main([*args, "-o", str(output_dir)])
        except SystemExit as exc:
            exit_code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
        except Exception:
            # What the interpreter does with an exception nobody caught.
            traceback.print_exc()
            exit_code = 1
    return CliRun(
        files=_files_below(output_dir),
        ok=exit_code == 0,
        text=output.getvalue(),
        exit_code=exit_code,
    )


# ---------------------------------------------------------------------------
# Either of them, for behaviour both must share
# ---------------------------------------------------------------------------


class FrontEnd(Protocol):
    def __call__(
        self,
        url: str,
        output_dir: pathlib.Path,
        /,
        *,
        format_preset: str = ...,
        subtitles: bool = ...,
        playlist: bool = ...,
        use_cookies: bool = ...,
        cancel: Cancel | None = ...,
    ) -> Run: ...


def _cli_front_end(
    url: str,
    output_dir: pathlib.Path,
    *,
    format_preset: str = "best",
    subtitles: bool = False,
    playlist: bool = False,
    use_cookies: bool = False,
    cancel: Cancel | None = None,
) -> Run:
    flags = ["--subtitles"] * subtitles + ["--playlist"] * playlist
    flags += ["--use-cookies"] * use_cookies
    return run_cli([url, "-f", format_preset, *flags], output_dir, cancel=cancel)


def _gui_front_end(url: str, output_dir: pathlib.Path, *, playlist: bool = False, **kw: Any) -> Run:
    # Whoever ticks the option means yes when the window asks again.
    return run_gui(url, output_dir, playlist=playlist, answer=playlist, **kw)


FRONT_ENDS: dict[str, FrontEnd] = {"gui": _gui_front_end, "cli": _cli_front_end}
