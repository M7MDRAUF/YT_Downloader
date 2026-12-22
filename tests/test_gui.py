"""Tests for gui.py — URL safety, history persistence, helpers."""

import csv
import json
import os
import pathlib
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import unquote
from urllib.request import Request

import pytest

import config
import download
import gui  # imported after conftest installs the tkinter stub
import launcher
from engine import ItemResult, ItemStatus, UrlReport
from gui import history_csv_rows, history_lines
from updater import Outcome, UpdateResult


class TestIsSafeUrl:
    """_is_safe_url() blocks localhost, private IPs, and non-HTTP schemes."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://i.ytimg.com/vi/abc/maxresdefault.jpg",
            "https://example.com/thumb.jpg",
            "http://cdn.example.org/image.png",
        ],
    )
    def test_allows_safe_urls(self, url: str) -> None:
        assert gui._is_safe_url(url) is True  # pyright: ignore[reportPrivateUsage]

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost/evil",
            "http://127.0.0.1/evil",
            "http://[::1]/evil",
            "http://0.0.0.0/evil",
            "ftp://example.com/file",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "",
            "not-a-url",
            "http://10.0.0.1/internal",
            "http://192.168.1.1/internal",
            "http://172.16.0.1/internal",
        ],
    )
    def test_blocks_unsafe_urls(self, url: str) -> None:
        assert gui._is_safe_url(url) is False  # pyright: ignore[reportPrivateUsage]


class TestFormatSpeedLabel:
    """_format_speed_label() adds an ISP-style megabits/sec view."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("5.66MiB/s", "5.66MiB/s (47.5 Mb/s)"),
            ("1.6 MiB/s", "1.6 MiB/s (13.4 Mb/s)"),
            ("950KiB/s", "950KiB/s (7.8 Mb/s)"),
            ("?", "?"),
        ],
    )
    def test_formats_speed(self, raw: str, expected: str) -> None:
        assert gui._format_speed_label(raw) == expected  # pyright: ignore[reportPrivateUsage]


class TestLoadHistory:
    """load_history() loads valid entries and survives corruption."""

    def test_returns_empty_when_no_file(self, tmp_path: pathlib.Path) -> None:
        fake_path = str(tmp_path / "nonexistent.json")
        with mock.patch.object(gui, "HISTORY_FILE", fake_path):
            assert gui.load_history() == []

    def test_loads_valid_entries(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "hist.json")
        entries = [{"time": "2024-01-01", "title": "Test", "path": "/tmp", "status": "success"}]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(entries, f)
        with mock.patch.object(gui, "HISTORY_FILE", path):
            result = gui.load_history()
        assert len(result) == 1
        assert result[0]["title"] == "Test"

    def test_skips_invalid_entries(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "hist.json")
        entries: list[dict[str, str] | str] = [
            {"time": "2024-01-01", "title": "Good", "path": "/tmp", "status": "success"},
            {"bad": "entry"},  # missing required keys
            "not a dict",
        ]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(entries, f)
        with mock.patch.object(gui, "HISTORY_FILE", path):
            result = gui.load_history()
        assert len(result) == 1

    def test_entries_of_older_versions_have_no_url(self, tmp_path: pathlib.Path) -> None:
        old = {"time": "2024-01-01", "title": "Old", "path": "/tmp", "status": "success"}
        new = {**old, "title": "New", "url": "https://youtu.be/x"}
        path = tmp_path / "hist.json"
        path.write_text(json.dumps([old, new, {**old, "url": 5}]), encoding="utf-8")
        with mock.patch.object(gui, "HISTORY_FILE", str(path)):
            assert gui.load_history() == [old, new]

    def test_survives_corrupt_file(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "hist.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{corrupt")
        with mock.patch.object(gui, "HISTORY_FILE", path):
            assert gui.load_history() == []


class TestSaveHistory:
    """save_history() persists entries and caps at 50."""

    def test_saves_and_loads(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "hist.json")
        entries = [{"time": "2024-01-01", "title": "Test", "path": "/tmp", "status": "success"}]
        with mock.patch.object(gui, "HISTORY_FILE", path):
            assert gui.save_history(entries) is True
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert data == entries

    def test_caps_at_50(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "hist.json")
        entries = [
            {"time": f"t{i}", "title": f"v{i}", "path": "/tmp", "status": "success"}
            for i in range(100)
        ]
        with mock.patch.object(gui, "HISTORY_FILE", path):
            gui.save_history(entries)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert len(data) == 50

    def test_returns_false_on_failure(self) -> None:
        with mock.patch.object(gui, "HISTORY_FILE", "/nonexistent_xyz/hist.json"):
            assert gui.save_history([]) is False


class TestStreamTypeDependency:
    """gui_hook tags progress updates using download.classify_stream_type.

    The exhaustive cases live in tests/test_download.py, where the function
    does.  This asserts only the wiring — that gui.py still routes through the
    shared implementation rather than growing its own copy again, which is
    exactly the drift that produced the old mirrored test.
    """

    def test_gui_uses_the_shared_classifier(self) -> None:
        assert gui.classify_stream_type is download.classify_stream_type


class TestHistoryCsvRows:
    def test_header_comes_first(self) -> None:
        assert history_csv_rows([])[0] == ["time", "title", "path", "status"]

    def test_row_order_matches_header(self) -> None:
        rows = history_csv_rows([{"time": "T", "title": "Vid", "path": "/d", "status": "success"}])
        assert rows[1] == ["T", "Vid", "/d", "success"]

    def test_missing_status_defaults_to_success(self) -> None:
        rows = history_csv_rows([{"time": "T", "title": "V", "path": "/d"}])
        assert rows[1][3] == "success"

    @pytest.mark.parametrize("start", ["=", "+", "-", "@", "\t", "\r"])
    def test_a_title_cannot_be_a_formula(self, start: str) -> None:
        title = f"{start}HYPERLINK(1)"
        rows = history_csv_rows([{"time": "T", "title": title, "path": "/d"}])
        assert rows[1] == ["T", f"'{title}", "/d", "success"]

    def test_excel_can_tell_that_it_is_utf_8(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "history.csv"
        title = "\u0645\u0631\u062d\u0628\u0627, \u4f60\u597d"
        gui.write_history_csv(str(path), [{"time": "T", "title": title, "path": "/d"}])
        assert path.read_bytes().startswith(b"\xef\xbb\xbf")
        with open(path, newline="", encoding="utf-8-sig") as f:
            assert list(csv.reader(f))[1] == ["T", title, "/d", "success"]


class TestThumbnails:
    """What a video names as its thumbnail comes from outside."""

    @pytest.fixture
    def server(self) -> Iterator[str]:
        """Serves "picture", except where it sends on to somewhere else."""
        sent_on = {"/moved": "/public", "/trap": "/private", "/far trap": "/trap"}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                target = sent_on.get(unquote(self.path))
                if target is not None:
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"picture")

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
            threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
            yield f"http://127.0.0.1:{httpd.server_port}"
            httpd.shutdown()

    @pytest.fixture(autouse=True)
    def _private(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        # The real rule refuses this machine altogether.
        monkeypatch.setattr(gui, "_is_safe_url", lambda url: "private" not in url)

    def test_a_redirect_is_followed(self, server: str) -> None:
        assert gui._fetch_thumbnail(f"{server}/moved") == b"picture"

    def test_but_not_to_an_address_that_is_refused(self, server: str) -> None:
        assert gui._fetch_thumbnail(f"{server}/private") is None
        assert gui._fetch_thumbnail(f"{server}/trap") is None
        assert gui._fetch_thumbnail(f"{server}/far%20trap") is None

    def test_the_real_rule_is_the_one_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.undo()
        assert gui._fetch_thumbnail("http://127.0.0.1/x") is None
        redirects = gui._SafeRedirects()
        request = Request("https://i.ytimg.com/x.jpg")
        for url in ("http://192.168.1.1/x", "file:///etc/passwd", "http://localhost/x"):
            assert redirects.redirect_request(request, None, 302, "", {}, url) is None


class TestOpenPath:
    @pytest.fixture
    def app(self, monkeypatch: pytest.MonkeyPatch) -> gui.App:
        app = gui.App.__new__(gui.App)
        self.opened: list[str] = []
        self.said: list[str] = []
        app._set_status = lambda msg, _state="": self.said.append(msg)  # type: ignore[assignment, method-assign, misc]
        monkeypatch.setattr(gui.sys, "platform", "win32")
        monkeypatch.setattr(gui.os, "startfile", self.opened.append, raising=False)
        return app

    def test_it_cannot_be_taken_for_a_program(self, app: gui.App, tmp_path: pathlib.Path) -> None:
        # Windows starts Videos.exe when asked to open "...\\Videos".
        (tmp_path / "Videos").mkdir()
        (tmp_path / "Videos.exe").touch()
        app._open_path(str(tmp_path / "Videos"))
        assert self.opened == [str(tmp_path / "Videos") + os.sep]

    def test_a_folder_that_is_gone(self, app: gui.App, tmp_path: pathlib.Path) -> None:
        app._open_path(str(tmp_path / "Videos"))
        assert self.opened == []
        assert "Videos" in self.said[0]


class TestHistoryLines:
    @staticmethod
    def _failures(count: int) -> list[ItemResult]:
        return [
            ItemResult(ItemStatus.FAILED, f"Lesson {n}", f"u{n}", reason="No connection")
            for n in range(count)
        ]

    def test_one_that_failed(self) -> None:
        report = UrlReport("url", "url", tuple(self._failures(1)))
        assert history_lines(report) == [("Failed: No connection", "error", "url")]

    def test_a_cancel_before_the_first_video(self) -> None:
        assert history_lines(UrlReport("url", "Course", (), cancelled=True)) == []

    def test_many_failures_do_not_push_everything_else_out(self) -> None:
        lines = history_lines(UrlReport("url", "Course", tuple(self._failures(60))))
        assert len(lines) == 11
        assert lines[0] == ("Lesson 0: No connection", "error", "u0")
        assert lines[-1] == ("Course: Failed 60", "error", "url")


A, B, C = "https://youtu.be/aaaaaaaaaaa", "https://youtu.be/bbbbbbbbbbb", "https://youtu.be/ccc"


class TestLinksInTheBox:
    @pytest.mark.parametrize(
        ("text", "links"),
        [
            (f"{A}\n{B}\n", [A, B]),
            (f"  {A}  {B}\t{C}", [A, B, C]),
            (f"{A}{B}", [A, B]),  # pasted at the end of the first one
            (f"{A}, {B};", [A, B]),
            (f"{A}\n\n{B}\n{A}", [A, B]),
            (f"look: {A}", ["look:", A]),  # not dropped without a word
            # As links arrive in a chat: in brackets, in a sentence, and between
            # marks that nobody can see and that say which way to write.
            (f"({A})", [A]),
            (f"<{A}> [{B}].", [A, B]),
            (f"\u00ab{A}\u00bb '{B}'", [A, B]),
            (f"\u200f{A}\u200e", [A]),
            (f"\u202b{A}\u202c\u2066{B}\u2069", [A, B]),
            (f"{A}\u060c {B}\u061b", [A, B]),
            (f"{A}\u060c\u0634\u0627\u0647\u062f", [A, "\u0634\u0627\u0647\u062f"]),
            (
                "https://www.youtube.com/watch?list=PLx\u060c",
                ["https://www.youtube.com/watch?list=PLx"],
            ),
            ("( \u200f .", []),
            ("https://www.youtube.com/watch?v=x&list=PLx", None),
            ("", []),
            (" \n\n ", []),
        ],
    )
    def test_splitting(self, text: str, links: list[str] | None) -> None:
        assert gui.split_links(text) == ([text] if links is None else links)

    @pytest.mark.parametrize(
        ("text", "left"),
        [
            (f"{A}\n{B}\n{C}\n", f"{A}\n{C}"),
            (f"{A} {B}\n{C}", f"{A}\n{C}"),
            (f"{A}{B}{C}", f"{A} {C}"),
            (f"{B}\n{B}", ""),
            (f"{B}x\n  my note", f"{B}x\n  my note"),
            # The words around a link have no use without it.
            (f"look: ({B})\n{A}", A),
            (f"look: {B} and {A}", A),
            (f"{B} https://vimeo.com/1", "https://vimeo.com/1"),
        ],
    )
    def test_taking_one_out(self, text: str, left: str) -> None:
        assert gui.without_links(text, {B}) == left


class TestTrackChildProcesses:
    """The context manager that replaced the UnboundLocalError-prone try/finally."""

    def test_restores_popen_on_normal_exit(self) -> None:
        original = subprocess.Popen.__init__
        with gui._track_child_processes(set()):
            assert subprocess.Popen.__init__ is not original
        assert subprocess.Popen.__init__ is original

    def test_restores_popen_when_body_raises(self) -> None:
        # This is the regression: an exception inside the block must still
        # restore the patch.  The old code raised UnboundLocalError here and
        # left the app permanently disabled.
        original = subprocess.Popen.__init__
        with pytest.raises(ValueError, match="boom"), gui._track_child_processes(set()):
            raise ValueError("boom")
        assert subprocess.Popen.__init__ is original

    def test_registers_spawned_process(self) -> None:
        sink: set[object] = set()
        with gui._track_child_processes(sink):
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait()
        assert proc in sink

    def test_uses_lock_when_supplied(self) -> None:
        """The lock must actually be entered around the sink mutation.

        Asserting `not lock.locked()` afterwards proved nothing — a lock that
        was never acquired is also unlocked, so deleting the whole lock branch
        left this test passing.  Record the acquisitions instead.
        """
        acquisitions: list[str] = []

        class RecordingLock:
            def __init__(self) -> None:
                self._lock = threading.Lock()

            def __enter__(self) -> None:
                self._lock.acquire()
                acquisitions.append("enter")

            def __exit__(self, *_exc: object) -> None:
                self._lock.release()

        sink: set[object] = set()
        with gui._track_child_processes(sink, RecordingLock()):
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait()
        assert proc in sink
        assert acquisitions == ["enter"], "sink was mutated without holding the lock"

    def test_no_lock_still_registers(self) -> None:
        sink: set[object] = set()
        with gui._track_child_processes(sink, None):
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait()
        assert proc in sink

    def test_a_process_that_starts_after_the_cancel_is_ended(self) -> None:
        """Cancel can come between the check for it and the start of ffmpeg."""
        stop = threading.Event()
        with gui._track_child_processes(set(), None, stop):
            before = subprocess.Popen(_SLEEP)
            stop.set()
            after = subprocess.Popen(_SLEEP)
            try:
                assert after.wait(10) != 0
                assert before.poll() is None  # whoever cancels ends this one
            finally:
                before.kill()
                before.wait()


_SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]


class TestEndingChildProcesses:
    @staticmethod
    def _busy_app(proc: subprocess.Popen[bytes]) -> gui.App:
        app = gui.App.__new__(gui.App)
        app._download_active = True
        app._closing = False
        app._cancel_event = threading.Event()
        app._end_new = threading.Event()
        app._close_retries = 0
        app._procs_lock = threading.Lock()
        app._child_procs = {proc}
        app._set_status = lambda *_args: None  # type: ignore[method-assign]
        app.after = lambda *_args: ""  # type: ignore[method-assign, assignment]
        return app

    @pytest.mark.parametrize("button", ["_cancel_download", "_on_closing"])
    def test_cancel_and_close_end_what_is_running(
        self, button: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(gui.messagebox, "askyesno", lambda *_args: True)
        proc = subprocess.Popen(_SLEEP)
        app = self._busy_app(proc)
        try:
            getattr(app, button)()
            assert proc.wait(10) != 0
        finally:
            proc.kill()
        assert app._cancel_event.is_set()
        assert app._child_procs == set()

    def test_the_window_stays_if_the_user_thinks_better_of_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[str] = []

        def answer(title: str, _text: str) -> bool:
            asked.append(title)
            return len(asked) > 1

        monkeypatch.setattr(gui.messagebox, "askyesno", answer)
        proc = subprocess.Popen(_SLEEP)
        try:
            app = self._busy_app(proc)
            app._on_closing()
            assert not app._cancel_event.is_set()
            assert proc.poll() is None
            for _ in range(3):  # yes, and then it comes back until the worker is done
                app._on_closing()
            assert app._cancel_event.is_set()
            assert len(asked) == 2
        finally:
            proc.kill()
            proc.wait()


class TestStartupStatus:
    """The status line the window opens with, before any user action."""

    EJS = "EJS solver: bundled (yt-dlp-ejs) | JS runtime: deno"

    def test_without_an_update(self) -> None:
        assert gui.startup_status(None, self.EJS) == (f"Ready \u2014 {self.EJS}", "idle")

    def test_update_result_is_shown_with_its_severity(self) -> None:
        result = UpdateResult(Outcome.UPDATED, "Updated yt-dlp 2026.9.16.232951.dev0")
        assert gui.startup_status(result, self.EJS) == (
            f"Updated yt-dlp 2026.9.16.232951.dev0\n{self.EJS}",
            "success",
        )

    def test_failure_is_shown_as_a_warning(self) -> None:
        result = UpdateResult(Outcome.CHECK_FAILED, "Could not check for updates: timed out")
        assert gui.startup_status(result, self.EJS)[1] == "warn"

    def test_ready_is_not_said_when_something_is_missing(self) -> None:
        missing = ["ffmpeg is missing. Get it.", "Deno is missing. Get it."]
        updated = UpdateResult(Outcome.UPDATED, "Updated yt-dlp")
        for result in (None, updated):
            assert gui.startup_status(result, self.EJS, missing) == ("\n".join(missing), "warn")

    def test_nor_is_an_update_that_failed_forgotten(self) -> None:
        broken = UpdateResult(Outcome.BROKEN, "The update broke yt-dlp")
        assert gui.startup_status(broken, self.EJS, ["ffmpeg is missing."]) == (
            "The update broke yt-dlp\nffmpeg is missing.",
            "error",
        )


class TestEntryPoints:
    def test_run_app_opens_the_window_with_the_update_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = UpdateResult(Outcome.CURRENT, "Dependencies are up to date")
        opened: list[object] = []

        class FakeApp:
            def __init__(self, update_result: UpdateResult | None = None) -> None:
                opened.append(update_result)

            def mainloop(self) -> None:
                opened.append("mainloop")

        monkeypatch.setattr(gui, "App", FakeApp)
        gui.run_app(result)
        assert opened == [result, "mainloop"]

    def test_old_gui_main_entry_point_goes_through_the_launcher(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # yt-downloader-gui pointed at gui:main before it moved to
        # launcher:main; scripts installed from older versions still call it.
        monkeypatch.setattr(launcher, "main", lambda argv=None: 7)
        assert gui.main() == 7


class _Var:
    """Stands in for a tk variable: the stub's are bodyless."""

    def __init__(self, value: object) -> None:
        self._value = value

    def get(self) -> object:
        return self._value

    def set(self, value: object) -> None:
        self._value = value


class TestAutoUpdateCheckbox:
    """The Options checkbox that switches the startup update off and on."""

    @staticmethod
    def _app() -> gui.App:
        # No Tk under the stub: build only the state these two methods use.
        app = gui.App.__new__(gui.App)
        app.dir_var = _Var("/videos")  # type: ignore[assignment]
        app.format_var = _Var("720p")  # type: ignore[assignment]
        app.sub_var = _Var(False)  # type: ignore[assignment]
        app.sponsor_var = _Var(False)  # type: ignore[assignment]
        app.playlist_var = _Var(False)  # type: ignore[assignment]
        app.prefer_direct_var = _Var(False)  # type: ignore[assignment]
        app.cookies_var = _Var(False)  # type: ignore[assignment]
        app.auto_update_var = _Var(True)  # type: ignore[assignment]
        return app

    def test_switching_it_off_is_saved(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(config, "CONFIG_FILE", str(tmp_path / "cfg.json"))
        app = self._app()
        app.auto_update_var.set(False)
        app._save_current_config()  # pyright: ignore[reportPrivateUsage]
        assert config.load_config()["auto_update"] is False

    def test_saving_other_settings_keeps_the_choice(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        # save_config rewrites the whole file, so every download (which saves
        # the current settings) would silently switch updates back on.
        monkeypatch.setattr(config, "CONFIG_FILE", str(tmp_path / "cfg.json"))
        app = self._app()
        app.auto_update_var.set(False)
        app._save_current_config()  # pyright: ignore[reportPrivateUsage]
        app.format_var.set("480p")
        app._save_current_config()  # pyright: ignore[reportPrivateUsage]
        assert config.load_config()["auto_update"] is False

    def test_saved_choice_is_shown(self) -> None:
        app = self._app()
        app._cfg = {**config._DEFAULTS, "auto_update": False}  # pyright: ignore[reportPrivateUsage]
        app._populate_from_config()  # pyright: ignore[reportPrivateUsage]
        assert app.auto_update_var.get() is False
