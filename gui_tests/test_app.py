"""The main window, built for real, and the launcher handing over to it."""

import gc
import pathlib
import threading
import time
import tkinter as tk
from collections.abc import Callable

import pytest

import config
import gui
import launcher
import updater
from engine import ItemResult, ItemStatus, UrlReport
from gui_tests.helpers import find_widget
from tests.media import hls, local_tube, progressive
from theme import TXT_ERROR, TXT_MUTED, TXT_SUCCESS, TXT_WARN
from updater import Outcome, UpdateResult

CHECKBOX = "Update yt-dlp & dependencies at startup"


@pytest.fixture
def make_app(
    destroy_later: Callable[[tk.Misc], None],
) -> Callable[[UpdateResult | None], gui.App]:
    def make(result: UpdateResult | None = None) -> gui.App:
        app = gui.App(result)
        destroy_later(app)
        app.update()
        return app

    return make


class TestStatusLineAtStartup:
    def test_without_an_update(self, make_app: Callable[[UpdateResult | None], gui.App]) -> None:
        app = make_app(None)
        assert app.status_var.get().startswith("Ready \u2014 EJS solver:")
        assert str(app.status_lbl.cget("fg")) == TXT_MUTED

    def test_after_an_update(self, make_app: Callable[[UpdateResult | None], gui.App]) -> None:
        app = make_app(UpdateResult(Outcome.UPDATED, "Updated yt-dlp 2026.9.16.232951.dev0"))
        assert app.status_var.get().startswith("Updated yt-dlp 2026.9.16.232951.dev0\nEJS solver:")
        assert str(app.status_lbl.cget("fg")) == TXT_SUCCESS

    def test_after_a_failed_check(self, make_app: Callable[[UpdateResult | None], gui.App]) -> None:
        result = UpdateResult(
            Outcome.CHECK_FAILED,
            "Could not check for updates: no connection to the package index",
        )
        app = make_app(result)
        assert "no connection to the package index" in app.status_var.get()
        assert str(app.status_lbl.cget("fg")) == TXT_WARN


class TestWindowIcon:
    def test_main_window_gets_the_app_icon(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_app: Callable[[UpdateResult | None], gui.App],
    ) -> None:
        iconed: list[object] = []
        monkeypatch.setattr(gui, "apply_icon", iconed.append)
        app = make_app(None)
        assert iconed == [app]


class TestAutoUpdateCheckbox:
    def test_on_by_default(self, make_app: Callable[[UpdateResult | None], gui.App]) -> None:
        app = make_app(None)
        assert app.auto_update_var.get() is True

    def test_clicking_it_saves_at_once(
        self, make_app: Callable[[UpdateResult | None], gui.App]
    ) -> None:
        # The launcher reads the setting at the next start, before any
        # download has had a chance to save the settings.
        app = make_app(None)
        checkbox = find_widget(app, tk.Checkbutton, CHECKBOX)
        checkbox.invoke()
        assert config.load_config()["auto_update"] is False
        checkbox.invoke()
        assert config.load_config()["auto_update"] is True

    def test_shows_the_saved_choice(
        self, make_app: Callable[[UpdateResult | None], gui.App]
    ) -> None:
        config.save_config({**config.load_config(), "auto_update": False})
        assert make_app(None).auto_update_var.get() is False


class TestSignInCheckbox:
    def test_off_by_default_and_saved_at_once(
        self, make_app: Callable[[UpdateResult | None], gui.App]
    ) -> None:
        app = make_app(None)
        assert app.cookies_var.get() is False
        checkbox = find_widget(app, tk.Checkbutton, f"{gui.SIGN_IN_OPTION} (cookies)")
        checkbox.invoke()
        assert config.load_config()["use_cookies"] is True
        assert make_app(None).cookies_var.get() is True
        checkbox.invoke()
        assert config.load_config()["use_cookies"] is False


class TestAfterADownload:
    GOOD = "https://youtu.be/good"
    BAD = "https://youtu.be/bad"

    @pytest.fixture
    def app(self, make_app: Callable[[UpdateResult | None], gui.App]) -> gui.App:
        app = make_app(None)
        app.url_text.insert("1.0", f"{self.GOOD}\n{self.BAD}\n\nhttps://youtu.be/later")
        reports = [
            UrlReport(self.GOOD, "One", (ItemResult(ItemStatus.SAVED, "One", self.GOOD),)),
            UrlReport(
                self.BAD, "Two", (ItemResult(ItemStatus.FAILED, "Two", self.BAD, reason="Lost"),)
            ),
        ]
        jobs = [gui._Job(report.url, False, report.url) for report in reports]
        app._on_finished(jobs, reports)
        app.update()
        return app

    def test_only_the_finished_link_leaves_the_box(self, app: gui.App) -> None:
        assert app._get_urls() == [self.BAD, "https://youtu.be/later"]

    def test_the_retry_button_runs_the_failed_one(
        self, app: gui.App, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started: list[list[gui._Job]] = []
        monkeypatch.setattr(app, "_start", started.append)
        button = find_widget(app, tk.Button, "Retry failed")
        assert button.winfo_manager() == "pack"
        button.invoke()
        assert [[job.url for job in jobs] for jobs in started] == [[self.BAD]]

    def test_the_result_is_on_the_status_line(self, app: gui.App) -> None:
        assert app.status_var.get() == "Saved 1 \u00b7 failed 1\nLost"
        assert str(app.status_lbl.cget("fg")) == TXT_ERROR


class TestADownload:
    """The worker on its own thread, handing its news to a running main loop.

    tests/test_journeys.py goes through every case, but runs the worker inline.
    """

    @staticmethod
    def _forget_earlier_windows() -> None:
        """The app only ever has one. Left to be collected on the worker, those
        of the tests before this one take a second for each of their variables:
        Tk waits for a main loop that has long ended."""
        for thread in threading.enumerate():
            if thread is not threading.current_thread():
                thread.join(10)  # App._fetch_version holds on to its window
        gc.collect()

    @staticmethod
    def _press(app: gui.App, button: Callable[[], None]) -> None:
        deadline = time.monotonic() + 20

        def leave_when_done() -> None:
            if app._download_active and time.monotonic() < deadline:
                app.after(20, leave_when_done)
            else:
                app.quit()

        app.after(0, button)
        app.after(50, leave_when_done)
        app.mainloop()
        assert not app._download_active

    def test_cancelled_and_then_finished(
        self,
        make_app: Callable[[UpdateResult | None], gui.App],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        self._forget_earlier_windows()
        monkeypatch.setattr(gui, "has_ffmpeg", lambda: True)
        app, out = make_app(None), tmp_path / "videos"
        app.dir_var.set(str(out))
        with local_tube() as tube:
            good = tube.video("One", progressive("first"))
            slow = tube.video("Two", hls("second", segments=12))
            # Pressed from the server's thread, but run by the main loop.
            slow.segments[6].hold(lambda: app.after(0, app._cancel_download))
            slow.segments[6].bytes_per_second = 4000
            app.url_text.insert("1.0", f"{good.url}\n{slow.url}")
            self._press(app, app._start_download)
            assert app.status_var.get() == "Cancelled \u2014 saved 1"
            assert app._get_urls() == [slow.url]
            assert len(list(out.iterdir())) == 1

            slow.segments[6].bytes_per_second = 0
            self._press(app, app._start_download)
            assert app.status_var.get() == "Download complete \u2014 Two"
            assert app._get_urls() == []
            files = {path.name: path.read_bytes() for path in out.iterdir()}
            assert tube.names(files) == ["first", "second"]


class TestLauncherHandsOverToTheWindow:
    def test_main_opens_the_real_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Everything real except the update itself and how long the window stays.
        opened: list[str] = []
        real_mainloop = gui.App.mainloop

        def mainloop_briefly(self: gui.App, n: int = 0) -> None:
            opened.append(self.status_var.get())
            self.after(300, self.destroy)
            real_mainloop(self, n)

        monkeypatch.setattr(gui.App, "mainloop", mainloop_briefly)
        result = UpdateResult(Outcome.CURRENT, "Dependencies are up to date")
        code = launcher.main([], update=lambda _argv: result)
        assert code == 0
        assert len(opened) == 1
        assert opened[0].startswith("Dependencies are up to date\nEJS solver:")

    def test_no_update_flag_skips_the_update_entirely(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[str] = []
        real_mainloop = gui.App.mainloop

        def mainloop_briefly(self: gui.App, n: int = 0) -> None:
            opened.append(self.status_var.get())
            self.after(300, self.destroy)
            real_mainloop(self, n)

        def pip_must_not_run(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("--no-update ran the update")

        # If the flag ever broke, fail here instead of running pip for real.
        monkeypatch.setattr(updater, "update_dependencies", pip_must_not_run)
        monkeypatch.setattr(gui.App, "mainloop", mainloop_briefly)
        assert launcher.main(["--no-update"]) == 0  # real startup_update decides
        assert opened[0].startswith("Ready \u2014 EJS solver:")
