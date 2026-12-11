"""Tests for gui.py — URL safety, history persistence, helpers."""

import json
import pathlib
import subprocess
import sys
import threading
from unittest import mock

import pytest

import config
import download
import gui  # imported after conftest installs the tkinter stub
import launcher
from gui import history_csv_rows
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


_BROKEN_HINT = "YouTube changed something and yt-dlp can't handle it yet."
_BOT_HINT = "Sign in to YouTube in Firefox or Chrome, then retry."
_ACCESS_HINT = "This video isn't accessible"
_RATE_HINT = "YouTube is rate-limiting requests."
_REPORT_TAIL = (
    "; please report this issue on https://github.com/yt-dlp/yt-dlp/issues?q= , "
    "filling out the appropriate issue template. Confirm you are on the latest "
    "version using  yt-dlp -U"
)


class TestFriendlyError:
    """_friendly_error() adds actionable hints to known yt-dlp failures."""

    @pytest.mark.parametrize(
        ("raw", "hint", "reason"),
        [
            (
                "ERROR: jNQXAC9IVRw: An extractor error has occurred. "
                f"(caused by KeyError('main')){_REPORT_TAIL}",
                _BROKEN_HINT,
                "jNQXAC9IVRw: An extractor error has occurred. (caused by KeyError('main'))",
            ),
            (
                "ERROR: [youtube] abc: The page needs to be reloaded.",
                _BROKEN_HINT,
                "[youtube] abc: The page needs to be reloaded.",
            ),
            ("ERROR: n challenge solving failed", _BROKEN_HINT, "n challenge solving failed"),
            (
                "ERROR: [youtube] abc: No video formats found!",
                _BROKEN_HINT,
                "[youtube] abc: No video formats found!",
            ),
            (
                "ERROR: [youtube] abc: Sign in to confirm you're not a bot",
                _BOT_HINT,
                "[youtube] abc: Sign in to confirm you're not a bot",
            ),
            ("ERROR: [youtube] abc: Private video", _ACCESS_HINT, "[youtube] abc: Private video"),
            (
                "ERROR: [youtube] abc: Video unavailable",
                _ACCESS_HINT,
                "[youtube] abc: Video unavailable",
            ),
            (
                "ERROR: [youtube] abc: Join this channel to get access to members-only content",
                _ACCESS_HINT,
                "[youtube] abc: Join this channel to get access to members-only content",
            ),
            (
                "ERROR: HTTP Error 429: Too Many Requests",
                _RATE_HINT,
                "HTTP Error 429: Too Many Requests",
            ),
            ("error: too many requests", _RATE_HINT, "too many requests"),
        ],
    )
    def test_maps_known_classes(self, raw: str, hint: str, reason: str) -> None:
        result = gui._friendly_error(raw)  # pyright: ignore[reportPrivateUsage]
        assert hint in result
        assert result.endswith(f"(Reason: {reason})")

    def test_strips_report_boilerplate(self) -> None:
        result = gui._friendly_error(  # pyright: ignore[reportPrivateUsage]
            f"ERROR: abc: An extractor error has occurred.{_REPORT_TAIL}"
        )
        assert "please report" not in result.lower()
        assert "github.com" not in result
        assert "yt-dlp -U" not in result

    def test_strips_truncated_boilerplate(self) -> None:
        raw = f"ERROR: abc: An extractor error has occurred.{_REPORT_TAIL}"[:90]
        result = gui._friendly_error(raw)  # pyright: ignore[reportPrivateUsage]
        assert "please report" not in result.lower()

    @pytest.mark.parametrize(
        "raw",
        ["ERROR: Unable to download webpage: timed out", "Postprocessing: ffmpeg not found", ""],
    )
    def test_passthrough_unknown(self, raw: str) -> None:
        assert gui._friendly_error(raw) == raw  # pyright: ignore[reportPrivateUsage]

    def test_long_reason_fits_history_cap(self) -> None:
        raw = "ERROR: An extractor error has occurred. " + "x" * 1000
        result = gui._friendly_error(raw)  # pyright: ignore[reportPrivateUsage]
        assert result.startswith(_BROKEN_HINT)
        assert len(result) <= 300
        assert result.endswith("...)")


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
