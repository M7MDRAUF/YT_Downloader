"""The main window, built for real, and the launcher handing over to it."""

import ctypes
import io
import pathlib
import sys
import threading
import time
import tkinter as tk
import types
from collections.abc import Callable, Iterator
from typing import Any, ClassVar

import pytest

import config
import download
import gui
import launcher
import updater
from engine import DownloadOptions, ItemResult, ItemStatus, UrlReport
from gui_tests.helpers import cut_off, find_widget
from tests.helpers import SIGNED_IN, FakeBrowsers
from tests.media import AGE_CHECK, hls, local_tube, needs_ffmpeg, probe, progressive
from theme import TXT_ERROR, TXT_MUTED, TXT_SUCCESS, TXT_WARN
from updater import Outcome, UpdateResult
from version import __version__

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

    def test_with_a_tool_missing(
        self,
        make_app: Callable[[UpdateResult | None], gui.App],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(gui, "missing_tools", lambda: ["ffmpeg is missing."])
        app = make_app(None)
        assert app.status_var.get() == "ffmpeg is missing."
        assert str(app.status_lbl.cget("fg")) == TXT_WARN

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


class TestVersions:
    PAGE = "https://github.com/M7MDRAUF/YT_Downloader/releases/tag/v9.9.9"
    ON = UpdateResult(Outcome.CURRENT, "Dependencies are up to date")

    @staticmethod
    def _run_for_a_moment(app: gui.App) -> None:
        app.after(300, app.quit)
        app.mainloop()

    @staticmethod
    def _buttons(app: gui.App) -> list[str]:
        return [app.new_version_btn.cget("text")] if app.new_version_btn.winfo_manager() else []

    def test_both_versions_are_shown(
        self, make_app: Callable[[UpdateResult | None], gui.App]
    ) -> None:
        text = f"Version {__version__}  \u2022  yt-dlp {download.get_ydl_version()}"
        assert find_widget(make_app(None), tk.Label, text).winfo_ismapped()

    def test_a_newer_one_is_a_line_to_click(
        self,
        make_app: Callable[[UpdateResult | None], gui.App],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        asked_on: list[threading.Thread] = []
        opened: list[str] = []

        def newer_app_release() -> tuple[str, str]:
            asked_on.append(threading.current_thread())
            return "9.9.9", self.PAGE

        monkeypatch.setattr(gui, "newer_app_release", newer_app_release)
        monkeypatch.setattr(gui.webbrowser, "open", opened.append)
        app = make_app(self.ON)
        self._run_for_a_moment(app)
        assert self._buttons(app) == ["Version 9.9.9 is available"]
        assert cut_off(app) == []
        assert opened == []  # not by itself
        app.new_version_btn.invoke()
        assert opened == [self.PAGE]
        assert asked_on != [threading.main_thread()]

    def test_nothing_is_shown_without_one(
        self, make_app: Callable[[UpdateResult | None], gui.App]
    ) -> None:
        app = make_app(self.ON)  # and GitHub cannot be reached
        self._run_for_a_moment(app)
        assert self._buttons(app) == []

    def test_nobody_is_asked_when_updates_are_off(
        self,
        make_app: Callable[[UpdateResult | None], gui.App],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        asked: list[str] = []
        monkeypatch.setattr(gui, "newer_app_release", lambda: asked.append("asked"))
        self._run_for_a_moment(make_app(None))
        assert asked == []


class TestEveryButtonCanBeSeen:
    """At the smallest size the window can have, whatever it is showing."""

    REASON = ("YouTube wants you to sign in for this video. " * 7)[:300]  # the longest
    NOTICE = "No YouTube sign-in was found in your browsers. " * 3
    WARNINGS = ("There are no Arabic subtitles", "The sponsor segments are there " * 5, "More")

    @pytest.fixture(autouse=True)
    def _large_screen(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Whatever this computer has. GitHub's have 1024x768: the window gets no
        larger than that, and enlarged to 150% not everything fits."""
        monkeypatch.setattr(gui.App, "winfo_screenwidth", lambda _self: 3840)
        monkeypatch.setattr(gui.App, "winfo_screenheight", lambda _self: 2160)

    @pytest.fixture(params=[1.0, 1.5, 2.0], ids="scale-{}".format)
    def app(
        self,
        request: pytest.FixtureRequest,
        make_app: Callable[[UpdateResult | None], gui.App],
        monkeypatch: pytest.MonkeyPatch,
    ) -> Iterator[gui.App]:
        """Smallest, on a screen that Windows is set to enlarge."""
        before: list[float] = []

        def enlarge(window: tk.Tk) -> None:
            before.append(window.tk.call("tk", "scaling"))
            window.tk.call("tk", "scaling", 96 / 72 * request.param)

        # The first thing the window does, before it makes any widget.
        monkeypatch.setattr(gui, "apply_icon", enlarge)
        app = self._smallest(make_app(None))
        yield app
        app.tk.call("tk", "scaling", before[0])  # which the next window would inherit

    @staticmethod
    def _smallest(app: gui.App) -> gui.App:
        app.geometry("{}x{}".format(*app.minsize()))
        app.update()
        return app

    def _go_through_a_download(self, app: gui.App) -> None:
        assert cut_off(app) == []
        app._show_buttons(app.cancel_btn)
        app._show_speed_eta()
        app._set_status("Downloading 1 / 2 URLs \u2014 42%", "loading")
        assert cut_off(app) == []
        if gui._ensure_pil():  # which is optional
            app._display_thumbnail(_picture("JPEG"), "A title " * 20)
        assert cut_off(app) == []
        app._reset_ui()
        app._on_finished(
            [gui._Job(url, False, url) for url in (FIRST, SECOND)],
            [
                UrlReport(
                    FIRST,
                    "One",
                    (ItemResult(ItemStatus.SAVED, "One", FIRST, warnings=self.WARNINGS),),
                ),
                UrlReport(
                    SECOND,
                    "Two",
                    (ItemResult(ItemStatus.FAILED, "Two", SECOND, reason=self.REASON),),
                    notice=self.NOTICE,
                ),
            ],
        )
        assert app.status_var.get().startswith("Saved 1 \u00b7 failed 1\nYouTube wants")
        assert app.retry_btn.winfo_manager() == app.copy_title_btn.winfo_manager() == "pack"
        assert cut_off(app) == []

    def test_at_any_scale(self, app: gui.App) -> None:
        self._go_through_a_download(app)

    @pytest.mark.skipif(sys.platform != "win32", reason="measured with the fonts of Windows")
    @pytest.mark.parametrize(
        ("width", "height", "app"),
        [
            (1366, 768, 1.0),
            (1366, 768, 1.25),
            (1920, 1080, 1.5),
            (1920, 1080, 1.75),
            (2560, 1440, 2.0),
        ],
        indirect=["app"],
    )
    def test_on_a_laptop(
        self,
        app: gui.App,
        make_app: Callable[[UpdateResult | None], gui.App],
        monkeypatch: pytest.MonkeyPatch,
        request: pytest.FixtureRequest,
        width: int,
        height: int,
    ) -> None:
        # The same window again, now that the scale is set.
        monkeypatch.setattr(gui.App, "winfo_screenwidth", lambda _self: width)
        monkeypatch.setattr(gui.App, "winfo_screenheight", lambda _self: height)
        small = make_app(None)
        # The taskbar is 48 high at 100%, the title bar 31.
        room = height - round(79 * request.node.callspec.params["app"])
        assert small.winfo_y() >= 0
        assert small.winfo_y() + small.winfo_height() <= room
        assert small.minsize()[1] <= room
        assert small.minsize()[0] <= width
        self._go_through_a_download(self._smallest(small))

    def test_control_a_smaller_window_would_hide_some(self, app: gui.App) -> None:
        app.minsize(1, 1)
        width, height = app.winfo_width(), app.winfo_height()
        app.geometry(f"{width}x{height * 2 // 3}")
        assert "Download" in cut_off(app)


def _picture(kind: str) -> bytes:
    image = pytest.importorskip("PIL.Image")
    data = io.BytesIO()
    image.new("RGB", (1280, 720), "navy").save(data, kind)
    return data.getvalue()


class TestThumbnail:
    @staticmethod
    def _with_room(app: gui.App) -> gui.App:
        app.maxsize(2000, 2000)  # or it gets no larger than the screen
        app.geometry("900x1000")
        app.update()
        return app

    @pytest.mark.parametrize(
        ("kind", "shown"), [("JPEG", True), ("PNG", True), ("WEBP", True), ("GIF", False)]
    )
    def test_only_the_kinds_youtube_sends(
        self, make_app: Callable[[UpdateResult | None], gui.App], kind: str, shown: bool
    ) -> None:
        app = self._with_room(make_app(None))
        app._display_thumbnail(_picture(kind), "Intro")
        app.update()
        assert bool(app.thumb_frame.winfo_manager()) is shown

    def test_it_is_below_the_buttons_and_left_out_without_room(
        self, make_app: Callable[[UpdateResult | None], gui.App]
    ) -> None:
        app = self._with_room(make_app(None))
        app._display_thumbnail(_picture("PNG"), "Intro")
        app.update()
        assert app.thumb_frame.winfo_rooty() > app.btn.winfo_rooty() + app.btn.winfo_height()
        app.geometry("{}x{}".format(*app.minsize()))
        app.update()
        app._display_thumbnail(_picture("PNG"), "Intro")
        app.update()
        assert app.thumb_frame.winfo_manager() == ""


FIRST, SECOND = "https://youtu.be/aaaaaaaaaaa", "https://youtu.be/bbbbbbbbbbb"


@pytest.fixture(autouse=True)
def clipboard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the user has copied. Autouse, because the window looks at it by
    itself, and what is really there would end up in the test."""
    copied = [""]

    def clipboard_get(_self: tk.Misc, **_kw: object) -> str:
        if not copied[0]:
            raise tk.TclError('CLIPBOARD selection doesn\'t exist or form "STRING" not defined')
        return copied[0]

    monkeypatch.setattr(gui.App, "clipboard_get", clipboard_get)
    return copied


@pytest.fixture
def app(make_app: Callable[[UpdateResult | None], gui.App]) -> gui.App:
    """A window that has the keyboard, whatever else is on the screen."""
    app = make_app(None)
    focused = app.focus_lastfor()
    assert focused is not None
    focused.focus_force()
    app.update()
    return app


def press(app: gui.App, keys: str) -> None:
    """Type *keys* wherever the focus is."""
    widget = app.focus_get()
    assert widget is not None
    widget.event_generate(keys)
    app.update()


class TestKeyboard:
    @pytest.fixture(autouse=True)
    def _started(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started: list[list[str]] = []
        monkeypatch.setattr(
            gui.App, "_start", lambda _app, jobs: self.started.append([job.url for job in jobs])
        )

    def test_the_link_box_has_the_focus_at_once(self, app: gui.App) -> None:
        assert app.focus_get() is app.url_text

    def test_enter_in_the_link_box_starts_the_download(self, app: gui.App) -> None:
        app.url_text.insert("1.0", FIRST)
        press(app, "<Return>")
        assert self.started == [[FIRST]]
        assert app.url_text.get("1.0", "end-1c") == FIRST  # and no line is added

    def test_shift_enter_adds_a_line(self, app: gui.App) -> None:
        app.url_text.insert("1.0", FIRST)
        press(app, "<Shift-Return>")
        assert self.started == []
        assert app.url_text.get("1.0", "end-1c") == f"{FIRST}\n"

    def test_tab_goes_from_top_to_bottom(self, app: gui.App) -> None:
        app._show_buttons(app.retry_btn, app.open_btn, app.copy_title_btn)
        app.update()
        seen: list[str] = []
        for _ in range(30):
            press(app, "<Tab>")
            widget = app.focus_get()
            if widget is app.url_text:
                break
            seen.append(str(widget.cget("text")) if isinstance(widget, tk.Button) else "")
        assert [text for text in seen if text] == [
            *("Paste", "Browse"),
            *("Download", "Retry failed", "Open Folder", "Copy Title"),
            *("Clear", "Export"),
        ]

    def test_tab_leaves_the_link_box_and_comes_back(self, app: gui.App) -> None:
        press(app, "<Tab>")
        after = app.focus_get()
        assert after is find_widget(app, tk.Button, "Paste")
        assert app.url_text.get("1.0", "end-1c") == ""
        app.url_text.focus_set()
        app.update()
        press(app, "<Shift-Tab>")
        assert app.focus_get() not in (app.url_text, after)

    def test_enter_on_a_button_presses_that_button(
        self, app: gui.App, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # It used to start the download, from any button and any checkbox.
        app.url_text.insert("1.0", FIRST)
        chosen: list[str] = []

        def askdirectory(**_kwargs: object) -> str:
            chosen.append("asked")
            return ""

        monkeypatch.setattr(gui.filedialog, "askdirectory", askdirectory)
        find_widget(app, tk.Button, "Browse").focus_set()
        app.update()
        press(app, "<Return>")
        assert chosen == ["asked"]
        app.format_combo.focus_set()
        app.update()
        press(app, "<Return>")
        assert self.started == []
        app.btn.focus_set()
        app.update()
        press(app, "<Return>")
        assert self.started == [[FIRST]]

    def test_enter_opens_the_folder_of_a_history_entry(
        self, app: gui.App, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(app, "_open_path", opened.append)
        for name in ("old", "new"):
            app._add_history(name, f"C:/{name}", "success", FIRST)
        app.hist_list.focus_set()
        app.update()
        press(app, "<Return>")
        press(app, "<Down>")
        press(app, "<Return>")
        assert opened == ["C:/new", "C:/old"]
        assert self.started == []


def _record_edits(widget: tk.Misc) -> list[str]:
    """What happens in *widget* from here on, instead of it happening: the
    clipboard is the user's."""
    done: list[str] = []
    for name in ("SelectAll", "Copy", "Paste", "Cut", "Redo", "Undo"):

        def record(_event: object, name: str = name) -> str:
            done.append(name)
            return "break"

        widget.bind(f"<<{name}>>", record)
    return done


@pytest.mark.skipif(sys.platform != "win32", reason="key numbers are those of Windows")
class TestShortcutsOnAnyKeyboard:
    KEYS = (("A", "SelectAll"), ("C", "Copy"), ("V", "Paste"), ("X", "Cut"), ("Y", "Redo"))
    CTRL, SHIFT, ALT = 0x4, 0x1, 0x20000

    @staticmethod
    def _fields(app: gui.App) -> list[tk.Misc]:
        (folder,) = (
            field
            for card in app.winfo_children()
            for frame in card.winfo_children()
            for content in frame.winfo_children()
            for field in content.winfo_children()
            if type(field) is tk.Entry
        )
        return [app.url_text, folder]

    @staticmethod
    def _press(widget: tk.Misc, letter: str, state: int, keysym: str = "Arabic_ra") -> None:
        """As Tk reports the key when the Arabic layout is on: "??" in Tk 8.6."""
        event = types.SimpleNamespace(
            widget=widget, keycode=ord(letter), keysym=keysym, state=state, char="\x16"
        )
        gui.edit_by_key_number(event)

    def test_the_key_counts_and_not_the_letter(self, app: gui.App) -> None:
        for field in self._fields(app):
            done = _record_edits(field)
            for letter, name in (*self.KEYS, ("Z", "Undo")):
                self._press(field, letter, self.CTRL, keysym="??")
                assert done.pop() == name
                assert done == []

    def test_altgr_writes_and_shift_does_nothing_new(self, app: gui.App) -> None:
        done = _record_edits(app.url_text)
        for more in (self.ALT, self.SHIFT):
            self._press(app.url_text, "V", self.CTRL | more)
        self._press(app.url_text, "B", self.CTRL)
        assert done == []

    def test_it_is_asked_only_when_tk_finds_nothing_for_the_letter(self, app: gui.App) -> None:
        for field in self._fields(app):
            bound = app.bind_class(field.winfo_class(), "<Control-Key>")
            assert "edit_by_key_number" in str(bound)

    def test_a_real_key_does_it_exactly_once(self, app: gui.App) -> None:
        # Whatever layout this computer uses. Posted to this window alone; the
        # state of Ctrl is that of this thread.
        if sys.platform != "win32":  # which mypy understands, unlike the mark above
            pytest.skip("the messages of Windows")
        user32: Any = ctypes.WinDLL("user32")
        user32.PostMessageW.argtypes = [
            *(ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
        ]
        ctrl_down = (ctypes.c_ubyte * 256)()
        ctrl_down[0x11] = ctrl_down[0xA2] = 0x80
        for field in self._fields(app):
            field.focus_force()
            app.update()
            done = _record_edits(field)
            for letter, name in self.KEYS:
                scan = user32.MapVirtualKeyW(ord(letter), 0) << 16
                user32.SetKeyboardState(ctrl_down)
                try:
                    user32.PostMessageW(field.winfo_id(), 0x100, ord(letter), 1 | scan)
                    app.update()
                finally:
                    user32.SetKeyboardState((ctypes.c_ubyte * 256)())
                user32.PostMessageW(field.winfo_id(), 0x101, ord(letter), 1 | scan | 3 << 30)
                app.update()
                assert done == [name]
                done.clear()


class TestOneThingAtATime:
    OPTIONS = DownloadOptions("videos")
    REPORTS: ClassVar = [
        UrlReport(
            FIRST,
            "One",
            (ItemResult(ItemStatus.FAILED, "One", FIRST, reason="Sign in", wants_sign_in=True),),
        )
    ]

    def test_no_question_opens_over_another(
        self, app: gui.App, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[str] = []
        open_now: list[str] = []

        def askyesno(title: str, _text: str) -> bool:
            assert open_now == [], f"{title!r} opened over {open_now[0]!r}"
            open_now.append(title)
            asked.append(title)
            if len(asked) == 1:
                # The download ends while the user looks at the first question.
                app.after(0, app._offer_sign_in, self.OPTIONS, self.REPORTS)
                app.after(500, app.quit)
                app.mainloop()
            open_now.pop()
            return False

        monkeypatch.setattr(gui.messagebox, "askyesno", askyesno)
        app._download_active = True
        app._on_closing()
        assert asked == ["Close While Downloading?"]
        app.after(500, app.quit)
        app.mainloop()
        assert asked[1:] == ["Use Your YouTube Sign-in?"]  # then, and once
        app._download_active = False


class TestFocusAfterADownload:
    @pytest.mark.parametrize("where", ["folder", "history", "button"])
    def test_it_is_not_taken_from_where_the_user_is(self, app: gui.App, where: str) -> None:
        widget: tk.Misc = {
            "folder": TestShortcutsOnAnyKeyboard._fields(app)[1],
            "history": app.hist_list,
            "button": app.btn,
        }[where]
        widget.focus_set()
        app.update()
        report = UrlReport(FIRST, "One", (ItemResult(ItemStatus.SAVED, "One", FIRST),))
        app._on_finished([gui._Job(FIRST, False, FIRST)], [report])
        app.update()
        assert app.focus_lastfor() is (app.url_text if where == "button" else widget)


class TestPasting:
    def test_a_copied_link_is_there_already(self, app: gui.App, clipboard: list[str]) -> None:
        clipboard[0] = f"see {FIRST}"
        app.url_text.event_generate("<FocusIn>")
        assert app._get_urls() == [FIRST]

    def test_but_only_once(self, app: gui.App, clipboard: list[str]) -> None:
        clipboard[0] = FIRST
        app.url_text.event_generate("<FocusIn>")
        app.url_text.delete("1.0", "end")  # the user does not want it
        app.url_text.event_generate("<FocusIn>")
        assert app._get_urls() == []
        clipboard[0] = f"{FIRST} {SECOND}"  # a new one is another matter
        app.url_text.event_generate("<FocusIn>")
        assert app._get_urls() == [SECOND]

    def test_nor_after_it_has_been_downloaded(
        self, app: gui.App, clipboard: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(gui, "has_ffmpeg", lambda: True)
        monkeypatch.setattr(app, "_download_thread", lambda *_args: None)
        app.url_text.insert("1.0", FIRST)
        app._start_download()
        clipboard[0] = FIRST
        app._take_out_urls({FIRST})
        app.url_text.event_generate("<FocusIn>")
        assert app._get_urls() == []

    def test_the_button_adds_to_what_is_there(self, app: gui.App, clipboard: list[str]) -> None:
        paste = find_widget(app, tk.Button, "Paste")
        clipboard[0] = FIRST
        paste.invoke()
        clipboard[0] = SECOND
        paste.invoke()
        assert app.url_text.get("1.0", "end-1c") == f"{FIRST}\n{SECOND}"
        clipboard[0] = ""
        paste.invoke()
        assert app._get_urls() == [FIRST, SECOND]


class TestClearingTheHistory:
    @pytest.mark.parametrize("sure", [False, True])
    def test_it_asks_first(self, app: gui.App, monkeypatch: pytest.MonkeyPatch, sure: bool) -> None:
        asked: list[str] = []

        def askyesno(_title: str, text: str) -> bool:
            asked.append(text)
            return sure

        monkeypatch.setattr(gui.messagebox, "askyesno", askyesno)
        clear = find_widget(app, tk.Button, "Clear")
        clear.invoke()
        assert asked == []  # there is nothing to lose
        app._add_history("Intro", "C:/videos", "success", FIRST)
        clear.invoke()
        assert "files you downloaded are not touched" in asked[0]
        assert len(gui.load_history()) == (0 if sure else 1)


class TestAfterADownload:
    GOOD = "https://youtu.be/good"
    BAD = "https://youtu.be/bad"

    @pytest.fixture
    def app(self, app: gui.App) -> gui.App:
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

    @needs_ffmpeg
    @pytest.mark.parametrize("preset", ["best", "audio"])
    def test_closing_the_window_keeps_a_recording(
        self,
        make_app: Callable[[UpdateResult | None], gui.App],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        preset: str,
    ) -> None:
        monkeypatch.setattr(gui, "has_ffmpeg", lambda: True)
        monkeypatch.setattr(gui.messagebox, "askyesno", lambda *_args: True)
        app, out = make_app(None), tmp_path / "videos"
        app.dir_var.set(str(out))
        app.format_var.set(gui.FORMAT_LABELS[preset])
        with local_tube() as tube:
            # As with YouTube: ffmpeg does not listen until the pause is over.
            video = tube.live("Show", pause=5)
            video.segments[2].hold(lambda: app.after(0, app._on_closing))
            app.url_text.insert("1.0", video.url)
            app.after(0, app._start_download)
            began = time.monotonic()
            app.mainloop()  # until the window is gone
        assert time.monotonic() - began < 20
        (recording,) = out.iterdir()
        # There may have been no time to make it an MP3.
        assert recording.suffix in ((".mp4",) if preset == "best" else (".m4a", ".mp3"))
        # Windows needs the end that ffmpeg gives the file.
        assert recording.suffix == ".mp3" or b"mfra" in recording.read_bytes()
        seconds, codecs = probe(recording)
        assert seconds >= 2
        assert (
            codecs == {".mp4": ["aac", "h264"], ".m4a": ["aac"], ".mp3": ["mp3"]}[recording.suffix]
        )

    def test_a_yes_to_the_sign_in_runs_it_again(
        self,
        make_app: Callable[[UpdateResult | None], gui.App],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        # The question comes when the first run is over and the window is free.
        busy: list[bool] = []

        def askyesno(_title: str, _text: str) -> bool:
            busy.append(window._download_active)
            return True

        monkeypatch.setattr(gui.messagebox, "askyesno", askyesno)
        monkeypatch.setattr(gui, "has_ffmpeg", lambda: True)
        browsers = FakeBrowsers(firefox=SIGNED_IN)
        monkeypatch.setattr("yt_dlp.cookies.extract_cookies_from_browser", browsers)
        window = app = make_app(None)
        app.dir_var.set(str(tmp_path / "videos"))
        deadline = time.monotonic() + 20

        def leave_when_saved() -> None:
            if app.status_var.get().startswith("Download complete"):
                app.quit()
            elif time.monotonic() < deadline:
                app.after(20, leave_when_saved)
            else:
                app.quit()

        with local_tube() as tube:
            video = tube.video("Intro", progressive("first"), sign_in=AGE_CHECK)
            app.url_text.insert("1.0", video.url)
            app.after(0, app._start_download)
            app.after(50, leave_when_saved)
            app.mainloop()
        assert app.status_var.get().startswith("Download complete")
        assert busy == [False]
        assert app.cookies_var.get() is True
        assert browsers.opened == ["firefox"]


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
