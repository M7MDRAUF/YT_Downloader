"""Tests for engine.py: what one link became, and what is on disk to show for it.

yt-dlp is the real one, on the local stand-in for YouTube (tests/media.py).
What the window and the command make of it is in tests/test_journeys.py.
"""

import dataclasses
import errno
import gc
import importlib.util
import os
import pathlib
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.error import URLError

import pytest
import yt_dlp
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegPostProcessor
from yt_dlp.postprocessor.modify_chapters import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError

import download
import engine
from engine import DownloadOptions, ItemResult, ItemStatus, UrlReport, download_url, summarise
from tests.helpers import SIGNED_IN, FakeBrowsers
from tests.media import (
    AGE_CHECK,
    BOT_CHECK,
    PRIVATE,
    REMOVED,
    Tube,
    audio_only,
    hls,
    needs_ffmpeg,
    probe,
    progressive,
    real_picture,
    real_sound,
    real_vp9,
    video_only,
)

SAVED, PRESENT = ItemStatus.SAVED, ItemStatus.PRESENT
UNAVAILABLE, FAILED = ItemStatus.UNAVAILABLE, ItemStatus.FAILED


class Listener:
    """Records what the engine says, and can act on it."""

    def __init__(self, on_step: Callable[[str], object] = lambda _name: None) -> None:
        self.videos: list[str] = []
        self.statuses: list[str] = []
        self.recorded: list[bool] = []
        self._on_step = on_step

    def video(self, title: str, thumbnail: str) -> None:
        self.videos.append(title)

    def progress(self, data: dict[str, Any]) -> None:
        self.statuses.append(data["status"])

    def postprocessing(self, name: str) -> None:
        self._on_step(name)

    def recording(self, going_on: bool) -> None:
        self.recorded.append(going_on)


@pytest.fixture
def out(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "videos"


def fetch(
    url: str,
    out: pathlib.Path,
    *,
    cancel: threading.Event | None = None,
    events: Listener | None = None,
    **options: Any,
) -> UrlReport:
    return download_url(
        url,
        DownloadOptions(str(out), **options),
        events or Listener(),
        cancel or threading.Event(),
    )


def statuses(report: UrlReport) -> list[ItemStatus]:
    return [item.status for item in report.items]


def files(out: pathlib.Path) -> list[str]:
    return sorted(path.name for path in out.iterdir())


_TAB = {"extractor": "youtube:tab", "extractor_key": "YoutubeTab", "webpage_url": "u"}


class TestReport:
    def test_a_saved_video(self, tube: Tube, out: pathlib.Path) -> None:
        video, events = tube.video("Intro", progressive("first")), Listener()
        report = fetch(video.url, out, events=events)
        path = out / f"Intro [{video.id}] 360p.mp4"
        assert report == UrlReport(
            video.url, "Intro", (ItemResult(SAVED, "Intro", video.url, str(path)),)
        )
        assert path.is_file()
        assert events.videos == ["Intro"]
        assert events.statuses[-1] == "finished"

    def test_a_video_that_was_already_there(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"))
        first, second = fetch(video.url, out), fetch(video.url, out)
        assert (statuses(first), statuses(second)) == ([SAVED], [PRESENT])
        assert second.items[0].path == first.items[0].path
        assert tube.requests.count(video.media[0].path) == 1

    def test_a_single_private_video_failed(self, tube: Tube, out: pathlib.Path) -> None:
        # Not "unavailable", which means that nothing is wrong with the rest.
        video = tube.video("Secret", unavailable=PRIVATE)
        report = fetch(video.url, out)
        assert statuses(report) == [FAILED]
        assert "Private video" in report.items[0].reason
        assert report.items[0].url == video.url

    def test_every_video_of_a_playlist(self, tube: Tube, out: pathlib.Path) -> None:
        broken = tube.video("Two", progressive("second"))
        broken.media[0].status = 403
        videos = [
            tube.video("One", progressive("first")),
            broken,
            tube.video("Three", unavailable=REMOVED),
            tube.video("Four", progressive("fourth")),
        ]
        report = fetch(tube.playlist("Course", videos).url, out, playlist=True)
        assert report.title == "Course"
        assert statuses(report) == [SAVED, FAILED, UNAVAILABLE, SAVED]
        # Its own link and title each time, not those of the playlist.
        assert [item.url for item in report.items] == [video.url for video in videos]
        assert [item.title for item in report.items] == ["One", "Two", "Three", "Four"]
        assert "403" in report.items[1].reason
        assert "removed by the uploader" in report.items[2].reason

    @pytest.mark.parametrize(
        ("reason", "status"),
        [
            (PRIVATE, UNAVAILABLE),
            (REMOVED, UNAVAILABLE),
            ("Join this channel to get access to members-only content", UNAVAILABLE),
            ("This video is no longer available because the account was closed", UNAVAILABLE),
            ("The uploader has not made this video available in your country", UNAVAILABLE),
            # YouTube says this one to someone who asks too often.
            (
                "Video unavailable. This content isn't available, try again later. The "
                "current session has been rate-limited by YouTube for up to an hour",
                FAILED,
            ),
            ("Sign in to confirm you're not a bot", FAILED),
            ("This live event will begin in 3 hours", FAILED),
        ],
    )
    def test_what_counts_as_unavailable(
        self, tube: Tube, out: pathlib.Path, reason: str, status: ItemStatus
    ) -> None:
        videos = [tube.video("One", unavailable=reason)]
        report = fetch(tube.playlist("Course", videos).url, out, playlist=True)
        assert statuses(report) == [status]

    def test_an_empty_playlist_is_no_success(self, tube: Tube, out: pathlib.Path) -> None:
        report = fetch(tube.playlist("Course", []).url, out, playlist=True)
        assert statuses(report) == [FAILED]
        assert "no videos" in report.items[0].reason

    def test_a_playlist_that_breaks_off(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"{n}")) for n in range(4)]
        listing = tube.playlist("Course", videos)
        listing.breaks_off_after = 2
        report = fetch(listing.url, out, playlist=True)
        assert statuses(report) == [SAVED, SAVED, FAILED]
        assert report.items[2].url == listing.url
        assert report.items[2].title == "Course"
        assert "stopped listing" in report.items[2].reason
        assert "If this keeps happening" in report.items[2].reason

    def test_a_video_whose_own_page_is_incomplete_is_not_the_list(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        # The same words, from the extractor of a single video.
        videos = [tube.video(f"Lesson {n}", progressive(f"{n}")) for n in range(3)]
        videos[1].page_incomplete = True
        report = fetch(tube.playlist("Course", videos).url, out, playlist=True)
        assert statuses(report) == [SAVED] * 3

    def test_the_same_warning_before_the_list_began_is_no_reason(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        # Such as about the button that shows unavailable videos: yt-dlp does
        # without it, and reads the whole list.
        options = DownloadOptions(str(out), playlist=True)
        ydl = engine.EngineYDL("https://youtu.be/x", options, Listener(), threading.Event())
        ydl.report_warning("Incomplete data received. Giving up after 3 retries")
        ydl.extract_info(tube.playlist("Course", [tube.video("One", progressive("1"))]).url)
        assert statuses(ydl.finish(cancelled=False)) == [SAVED]

    def test_yt_dlp_still_says_so_in_these_words(
        self, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The real extractor, with an answer from YouTube that lacks a page."""
        options = DownloadOptions(str(out), playlist=True)
        ydl = engine.EngineYDL("https://youtu.be/x", options, Listener(), threading.Event())
        extractor: Any = ydl.get_info_extractor("YoutubeTab")
        monkeypatch.setattr(extractor, "_call_api", lambda **_kwargs: {})

        def entries() -> Iterator[dict[str, Any]]:
            assert extractor._extract_response("PL page 2", {}, check_get_keys="contents") is None
            yield from ()

        ydl.process_ie_result(extractor.playlist_result(entries(), "PL", "Course") | _TAB)
        assert "stopped listing" in ydl.finish(cancelled=False).items[0].reason

    def test_a_list_with_playlists_off(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [tube.video(f"Clip {n}", progressive(f"clip-{n}")) for n in range(3)]
        report = fetch(tube.channel("Studio", videos).url, out)
        assert statuses(report) == [FAILED]
        assert "--playlist" in report.items[0].reason
        assert tube.extracted == []

    def test_a_video_opened_from_a_playlist_with_playlists_off(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        videos = [tube.video(f"Clip {n}", progressive(f"clip-{n}")) for n in range(3)]
        listing = tube.playlist("Course", videos)
        report = fetch(f"{videos[1].url}&list={listing.id}", out)
        assert statuses(report) == [SAVED]
        assert report.title == "Clip 1"
        assert tube.extracted == [videos[1].id]


class TestNothingIsSavedWithoutAFile:
    """yt-dlp returning normally is not enough."""

    def test_no_file(self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(yt_dlp.YoutubeDL, "dl", lambda *_a, **_k: (True, True))
        report = fetch(tube.video("Intro", progressive("first")).url, out)
        assert statuses(report) == [FAILED]
        assert "without a file" in report.items[0].reason

    def test_an_empty_file(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def dl(_self: Any, name: str, *_args: Any, **_kwargs: Any) -> tuple[bool, bool]:
            pathlib.Path(name).touch()
            return True, True

        monkeypatch.setattr(yt_dlp.YoutubeDL, "dl", dl)
        assert statuses(fetch(tube.video("Intro", progressive("first")).url, out)) == [FAILED]

    def test_an_empty_file_from_before_is_replaced(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"))
        path = pathlib.Path(fetch(video.url, out).items[0].path)
        whole = path.read_bytes()
        path.write_bytes(b"")
        assert statuses(fetch(video.url, out)) == [SAVED]
        assert path.read_bytes() == whole

    def test_an_error_after_the_download(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = yt_dlp.YoutubeDL.post_process

        def post_process(self: Any, *args: Any, **kwargs: Any) -> Any:
            self.report_error("something else went wrong")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(yt_dlp.YoutubeDL, "post_process", post_process)
        report = fetch(tube.video("Intro", progressive("first")).url, out)
        assert statuses(report) == [FAILED]
        assert report.items[0].reason == "something else went wrong"

    def test_an_error_beside_a_missing_file(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # yt-dlp goes on when it cannot give the finished file its name.
        def dl(self: Any, *_args: Any, **_kwargs: Any) -> tuple[bool, bool]:
            self.report_error("Unable to rename file: in use")
            return True, True

        monkeypatch.setattr(yt_dlp.YoutubeDL, "dl", dl)
        report = fetch(tube.video("Intro", progressive("first")).url, out)
        assert statuses(report) == [FAILED]
        assert "Unable to rename" in report.items[0].reason


class TestItNeverRaises:
    def test_when_the_report_cannot_be_made(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def finish(_self: Any, _cancelled: bool) -> None:
            raise AttributeError("renamed in yt-dlp")

        monkeypatch.setattr(engine.EngineYDL, "finish", finish)
        report = fetch(tube.video("Intro", progressive("first")).url, out)
        assert statuses(report) == [SAVED, FAILED]  # what was saved is not forgotten
        assert "renamed in yt-dlp" in report.items[1].reason

    def test_when_yt_dlp_keeps_its_ffmpeg_versions_elsewhere(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delattr(FFmpegPostProcessor, "_version_cache")
        video, cancel = tube.video("Intro", progressive("first")), threading.Event()
        video.page.hold(cancel.set)
        report = fetch(video.url, out, cancel=cancel)
        assert (report.cancelled, report.items) == (True, ())

    def test_a_folder_that_cannot_be_made(self, tmp_path: pathlib.Path) -> None:
        in_the_way = tmp_path / "videos"
        in_the_way.write_text("a file")
        report = fetch("https://youtu.be/x", in_the_way)
        assert statuses(report) == [FAILED]
        assert "Cannot create folder" in report.items[0].reason

    def test_the_folder_is_made(self, tube: Tube, tmp_path: pathlib.Path) -> None:
        target = tmp_path / "nested" / "folder"
        report = fetch(tube.video("Intro", progressive("first")).url, target)
        assert statuses(report) == [SAVED]
        assert len(files(target)) == 1

    @pytest.mark.parametrize("name", ["50% off", "100%", "%(title)s", "%TEMP%", "~"])
    def test_the_name_of_the_folder_is_taken_literally(
        self, tube: Tube, tmp_path: pathlib.Path, name: str
    ) -> None:
        # yt-dlp reads it as a part of its template for the file name.
        target = tmp_path / name
        report = fetch(tube.video("Intro", progressive("first")).url, target)
        assert statuses(report) == [SAVED], report.items[0].reason
        assert pathlib.Path(report.items[0].path).parent == target
        assert len(files(target)) == 1

    def test_options_yt_dlp_refuses(
        self, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(download.FORMAT_PRESETS, "best", "best[")
        report = fetch("https://youtu.be/x", out)
        assert statuses(report) == [FAILED]
        assert "Invalid format specification" in report.items[0].reason

    def test_a_network_error_is_not_blamed_on_the_folder(
        self, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # URLError is an OSError, like a folder that cannot be made.
        def extract_info(*_args: Any, **_kwargs: Any) -> None:
            raise URLError("Connection reset by peer")

        monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract_info)
        report = fetch("https://youtu.be/x", out)
        assert statuses(report) == [FAILED]
        assert "Connection reset" in report.items[0].reason
        assert "folder" not in report.items[0].reason

    def test_ctrl_c_is_a_cancel(self, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def extract_info(*_args: Any, **_kwargs: Any) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract_info)
        assert fetch("https://youtu.be/x", out) == UrlReport(
            "https://youtu.be/x", "https://youtu.be/x", (), cancelled=True
        )


class TestExpiredAddress:
    """YouTube's addresses are good for some hours, and then answer 403."""

    def test_the_video_is_looked_up_again_and_resumed(self, tube: Tube, out: pathlib.Path) -> None:
        tube.ydl_params["http_chunk_size"] = 300_000
        video = tube.video("Intro", progressive("first", size=1_000_000))
        (media,) = video.media

        def expire() -> None:
            media.status = 403
            video.page.hold(lambda: setattr(media, "status", 200))

        media.hold(expire, after=100_000)  # during the first of four requests
        report = fetch(video.url, out)
        assert statuses(report) == [SAVED], report.items[0].reason
        path = pathlib.Path(report.items[0].path)
        assert tube.names({path.name: path.read_bytes()}) == ["first"]
        assert tube.extracted == [video.id, video.id]
        assert tube.requests.count(media.path) == 5  # one refused, none repeated

    @pytest.mark.parametrize("change", [{"format_id": "other"}, {"filesize": 900_000}])
    def test_another_file_does_not_continue_the_first(
        self, tube: Tube, out: pathlib.Path, change: dict[str, Any]
    ) -> None:
        # Both would be called "Intro [id] 360p.mp4".
        tube.ydl_params["http_chunk_size"] = 300_000
        video = tube.video("Intro", progressive("first", size=1_000_000))
        other = tube.video("Other", progressive("second", size=900_000))
        video.formats[0]["filesize"] = 1_000_000
        (media,) = video.media

        def expire() -> None:
            media.status = 403
            video.formats[0].update(url=other.formats[0]["url"], **change)

        media.hold(expire, after=100_000)
        report = fetch(video.url, out)
        assert statuses(report) == [SAVED]
        path = pathlib.Path(report.items[0].path)
        assert tube.names({path.name: path.read_bytes()}) == ["second"]

    def test_the_list_of_segments_of_a_stream_expires_too(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        video = tube.video("Stream", hls("whole", segments=3))
        (manifest,) = video.media
        manifest.status = 403
        manifest.hold(lambda: video.page.hold(lambda: setattr(manifest, "status", 200)))
        assert statuses(fetch(video.url, out)) == [SAVED]

    def test_only_once(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"))
        video.media[0].status = 403
        report = fetch(video.url, out)
        assert statuses(report) == [FAILED]
        assert "403" in report.items[0].reason
        assert tube.extracted == [video.id, video.id]

    def test_in_a_playlist_only_that_video(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"{n}")) for n in range(3)]
        (media,) = videos[1].media
        media.status = 403
        media.hold(lambda: videos[1].page.hold(lambda: setattr(media, "status", 200)))
        report = fetch(tube.playlist("Course", videos).url, out, playlist=True)
        assert statuses(report) == [SAVED] * 3
        assert tube.extracted == [videos[n].id for n in (0, 1, 1, 2)]


def _convert(_self: Any, info: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """FFmpegExtractAudioPP.run without ffmpeg."""
    source = pathlib.Path(info["filepath"])
    info["filepath"] = str(source.with_suffix(".mp3"))
    pathlib.Path(info["filepath"]).write_bytes(b"converted")
    return [str(source)], info


def _copy(_self: Any, info: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """The same, with an "MP3" that shows what it was made from."""
    source = pathlib.Path(info["filepath"])
    info["filepath"] = str(source.with_suffix(".mp3"))
    shutil.copyfile(source, info["filepath"])
    return [str(source)], info


class TestFileNames:
    @pytest.mark.parametrize(
        ("info", "tag"),
        [
            ({"width": 1920, "height": 1080, "vcodec": "avc1"}, "1080p"),
            ({"width": 1080, "height": 1920, "vcodec": "avc1"}, "1080p"),  # a Short
            ({"height": 720, "vcodec": "avc1"}, "720p"),
            ({"width": 1920, "height": 1080}, "1080p"),
            ({"vcodec": "avc1"}, ""),
            ({"width": None, "height": None, "vcodec": "avc1"}, ""),
            ({"width": 1920, "height": 1080, "vcodec": "none"}, ""),
        ],
    )
    def test_quality_tag(self, info: dict[str, Any], tag: str) -> None:
        assert engine.quality_tag(info) == tag

    @staticmethod
    def _name(**info: Any) -> str:
        info = {"id": "dQw4w9WgXcQ", "title": "Intro", "ext": "mp4", **info}
        with yt_dlp.YoutubeDL(download.build_ydl_opts("videos")) as ydl:  # type: ignore[arg-type]
            return os.path.basename(ydl.prepare_filename(info))  # type: ignore[arg-type]

    def test_no_stray_space_without_a_tag(self) -> None:
        assert self._name(quality_tag="") == "Intro [dQw4w9WgXcQ].mp4"
        assert self._name(quality_tag="720p") == "Intro [dQw4w9WgXcQ] 720p.mp4"

    def test_the_longest_arabic_title_stays_whole(self) -> None:
        # YouTube allows 100 characters, and Linux 255 bytes for a file name,
        # which here has to hold what yt-dlp adds while downloading too.
        title = "\u0645" * 100
        name = self._name(title=title, quality_tag="1080p")
        assert name.startswith(title)
        assert len(f"{name}.f137.part-Frag1234.part".encode()) <= 255

    def test_a_title_that_is_too_long_keeps_its_id(self) -> None:
        name = self._name(title="\u4e2d" * 100, quality_tag="1080p")
        assert name.endswith("\u4e2d [dQw4w9WgXcQ] 1080p.mp4")
        assert len(name.encode()) < 230

    def test_an_mp3_has_no_tag(self, tube: Tube, out: pathlib.Path, monkeypatch: Any) -> None:
        monkeypatch.setattr(FFmpegExtractAudioPP, "run", _convert)
        video = tube.video("Intro", audio_only("sound", b"sound"))
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [SAVED]
        assert files(out) == [f"Intro [{video.id}].mp3"]


class TestMp3:
    """ffmpeg writes to the name it is given from the start, so that is not yet
    the final one."""

    def _done(self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path) -> Any:
        video = tube.video("Song", audio_only("sound", real_sound(tmp_path, 440)))
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [SAVED]
        return video, pathlib.Path(report.items[0].path)

    @needs_ffmpeg
    def test_a_finished_one_is_not_made_again(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        video, mp3 = self._done(tube, tmp_path, out)
        assert files(out) == [mp3.name]
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [PRESENT]
        assert report.items[0].path == str(mp3)
        assert tube.requests.count(video.media[0].path) == 1

    @needs_ffmpeg
    def test_one_that_was_cut_off_is_made_again(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        # As a power cut leaves it: half an MP3, and what it is made from.
        video, mp3 = self._done(tube, tmp_path, out)
        whole = mp3.read_bytes()
        mp3.unlink()
        (out / f"Song [{video.id}].source-0.mp3").write_bytes(whole[: len(whole) // 2])
        (out / f"Song [{video.id}].source-0.m4a").write_bytes(real_sound(tmp_path, 440))
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [SAVED]
        assert files(out) == [mp3.name]
        assert len(mp3.read_bytes()) == len(whole)
        assert tube.requests.count(video.media[0].path) == 1  # the source was reused

    @needs_ffmpeg
    def test_the_users_own_audio_is_neither_used_nor_deleted(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        # "Title [id].m4a" is what yt-dlp itself calls it.
        video = tube.video("Song", audio_only("sound", real_sound(tmp_path, 440)))
        own = out / f"Song [{video.id}].m4a"
        out.mkdir()
        own.write_bytes(b"the user's own")
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [SAVED], report.items[0].reason
        assert own.read_bytes() == b"the user's own"
        assert files(out) == [own.name, f"Song [{video.id}].mp3"]

    @pytest.mark.parametrize("beside", [".mp4", ".m4a", ".webm"])
    def test_a_file_beside_a_finished_one_changes_nothing(
        self, tube: Tube, out: pathlib.Path, beside: str
    ) -> None:
        video = tube.video("Song", audio_only("sound", b"sound"))
        out.mkdir()
        mp3, other = (out / f"Song [{video.id}]{ext}" for ext in (".mp3", beside))
        mp3.write_bytes(b"converted")
        other.write_bytes(b"the user's own")
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [PRESENT]
        assert (mp3.read_bytes(), other.read_bytes()) == (b"converted", b"the user's own")

    def test_another_sound_does_not_continue_the_first(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Cancelled halfway; by the next run YouTube offers another format.
        monkeypatch.setattr(FFmpegExtractAudioPP, "run", _copy)
        first, second = (
            audio_only(name, random.Random(name).randbytes(size))
            for name, size in (("first", 1_000_000), ("second", 900_000))
        )
        video, cancel = tube.video("Song", first), threading.Event()
        video.media[0].hold(cancel.set, after=600_000)
        assert fetch(video.url, out, format_preset="audio", cancel=cancel).cancelled
        (other,) = tube.video("Other", second).formats
        video.formats[:] = [{**other, "format_id": "other"}]
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [SAVED]
        mp3 = pathlib.Path(report.items[0].path)
        assert mp3.name == f"Song [{video.id}].mp3"
        assert tube.names({mp3.name: mp3.read_bytes()}) == ["second"]

    def test_the_sound_of_a_video_gets_no_resolution(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Where YouTube has no separate sound. The subtitles go by the MP3.
        monkeypatch.setattr(FFmpegExtractAudioPP, "run", _convert)
        video = tube.video("Song", progressive("both"), subtitles={"en": "english"})
        report = fetch(video.url, out, format_preset="audio", subtitles=True)
        assert statuses(report) == [SAVED]
        assert files(out) == [f"Song [{video.id}].en.srt", f"Song [{video.id}].mp3"]

    def test_a_percent_sign_in_the_folder(
        self, tube: Tube, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(FFmpegExtractAudioPP, "run", _convert)
        folder = tmp_path / "100%(id)s music"
        video = tube.video("Song", audio_only("sound", b"sound"))
        assert statuses(fetch(video.url, folder, format_preset="audio")) == [SAVED]
        assert files(folder) == [f"Song [{video.id}].mp3"]
        assert files(tmp_path) == [folder.name]  # nor was it made anywhere else

    def test_new_subtitles_get_the_name_of_the_mp3(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(FFmpegExtractAudioPP, "run", _convert)
        video = tube.video("Song", audio_only("sound", b"sound"), subtitles={"en": "english"})
        report = fetch(video.url, out, format_preset="audio", subtitles=True)
        assert statuses(report) == [SAVED]
        assert files(out) == [f"Song [{video.id}].en.srt", f"Song [{video.id}].mp3"]

    def test_subtitles_can_still_be_fetched_for_one(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Song", audio_only("sound", b"sound"), subtitles={"en": "english"})
        out.mkdir()
        (out / f"Song [{video.id}].mp3").write_bytes(b"converted")
        report = fetch(video.url, out, format_preset="audio", subtitles=True)
        assert statuses(report) == [PRESENT]
        assert files(out) == [f"Song [{video.id}].en.srt", f"Song [{video.id}].mp3"]
        assert video.media[0].path not in tube.requests

    @pytest.mark.parametrize("ending", [PostProcessingError("disk full"), KeyboardInterrupt()])
    def test_a_conversion_that_ends_early_leaves_none(
        self,
        tube: Tube,
        out: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        ending: BaseException,
    ) -> None:
        def run(_self: Any, info: dict[str, Any]) -> None:
            pathlib.Path(info["filepath"]).with_suffix(".mp3").write_bytes(b"half")
            raise ending

        monkeypatch.setattr(FFmpegExtractAudioPP, "run", run)
        video = tube.video("Song", audio_only("sound", b"sound"))
        report = fetch(video.url, out, format_preset="audio")
        assert not any(name.endswith(".mp3") for name in files(out))
        if isinstance(ending, KeyboardInterrupt):
            assert report.cancelled
        else:
            assert statuses(report) == [FAILED]
            assert "disk full" in report.items[0].reason

    def test_a_cancel_before_the_conversion_leaves_none(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        cancel = threading.Event()
        events = Listener(on_step=lambda _name: cancel.set())
        video = tube.video("Song", audio_only("sound", b"sound"))
        report = fetch(video.url, out, format_preset="audio", events=events, cancel=cancel)
        assert report.cancelled
        assert files(out) == [f"Song [{video.id}].source-0.m4a"]  # which the retry converts

    @needs_ffmpeg
    def test_a_cancel_after_the_conversion_keeps_it(
        self,
        tube: Tube,
        tmp_path: pathlib.Path,
        out: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cancel, real = threading.Event(), FFmpegExtractAudioPP.run_ffmpeg

        def run_ffmpeg(*args: Any) -> None:
            real(*args)
            cancel.set()

        monkeypatch.setattr(FFmpegExtractAudioPP, "run_ffmpeg", run_ffmpeg)
        video = tube.video("Song", audio_only("sound", real_sound(tmp_path, 440)))
        report = fetch(video.url, out, format_preset="audio", cancel=cancel)
        assert statuses(report) == [SAVED]
        assert files(out) == [f"Song [{video.id}].mp3"]


class TestSegmented:
    """HLS with the app's real eight segments at once, unless noted."""

    def test_a_missing_segment_leaves_nothing(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Stream", hls("whole", segments=20))
        video.segments[11].status = 403
        report = fetch(video.url, out)
        assert statuses(report) == [FAILED]
        assert "403" in report.items[0].reason
        assert files(out) == []

    def test_a_retry_after_a_cancel_is_whole(self, tube: Tube, out: pathlib.Path) -> None:
        # Resuming failed in 22 of 30 rounds, and in 1 of 60 it called a file
        # complete that lacked a segment. Every round cancels at another
        # segment, and the seven beside it are somewhere else every time.
        video = tube.video("Stream", hls("whole", segments=20))
        for number, segment in enumerate(video.segments):
            cancel = threading.Event()
            segment.hold(cancel.set, after=1000 * (number % 3))
            assert fetch(video.url, out, cancel=cancel).cancelled
            assert files(out) == [], f"left by a cancel at segment {number}"
            report = fetch(video.url, out)
            assert statuses(report) == [SAVED], report.items[0].reason
            path = pathlib.Path(report.items[0].path)
            assert tube.names({path.name: path.read_bytes()}) == ["whole"]
            path.unlink()

    def test_what_a_crash_left_is_not_resumed(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The .ytdl file says that three segments are done; only two are there.
        video = tube.video("Stream", hls("whole", segments=12))
        name = f"Stream [{video.id}] 360p.ts"
        out.mkdir()
        (out / f"{name}.part").write_bytes(b"x" * 8192)
        (out / f"{name}.ytdl").write_text('{"downloader": {"current_fragment": {"index": 3}}}')
        (out / f"{name}.part-Frag3").write_bytes(b"x" * 10)
        report = fetch(video.url, out)
        assert statuses(report) == [SAVED]
        assert tube.names({"": (out / name).read_bytes()}) == ["whole"]
        assert files(out) == [name]

    def test_nor_by_a_plain_download_of_the_same_name(self, tube: Tube, out: pathlib.Path) -> None:
        # YouTube offers most resolutions both ways, and the choice can change
        # between two attempts.
        video = tube.video("Intro", progressive("first", size=50_000))
        name = f"Intro [{video.id}] 360p.mp4"
        out.mkdir()
        (out / f"{name}.part").write_bytes(b"x" * 8192)
        (out / f"{name}.ytdl").write_text('{"downloader": {"current_fragment": {"index": 2}}}')
        fetch(video.url, out)
        assert tube.names({"": (out / name).read_bytes()}) == ["first"]
        assert files(out) == [name]

    def test_a_file_that_cannot_be_removed_is_not_resumed(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def remove(_path: str) -> None:
            raise PermissionError(13, "in use")

        monkeypatch.setattr(engine, "_remove", remove)
        report = fetch(tube.video("Stream", hls("whole", segments=3)).url, out)
        assert statuses(report) == [FAILED]
        assert "in use" in report.items[0].reason

    def test_control_a_plain_download_is_resumed(self, tube: Tube, out: pathlib.Path) -> None:
        video, cancel = tube.video("Intro", progressive("first", size=1_000_000)), threading.Event()
        video.media[0].hold(cancel.set, after=600_000)
        assert fetch(video.url, out, cancel=cancel).cancelled
        (part,) = files(out)
        assert part == f"Intro [{video.id}] 360p.mp4.part"
        resumed_from: list[int] = []
        real = yt_dlp.downloader.http.HttpFD.report_resuming_byte

        def report_resuming_byte(self: Any, resume_len: int) -> None:
            resumed_from.append(resume_len)
            real(self, resume_len)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                yt_dlp.downloader.http.HttpFD, "report_resuming_byte", report_resuming_byte
            )
            assert statuses(fetch(video.url, out)) == [SAVED]
        assert resumed_from
        assert resumed_from[0] > 0


@needs_ffmpeg
class TestLiveStream:
    """What goes wrong after a recording. The rest is in tests/test_journeys.py."""

    @staticmethod
    def _record(
        tube: Tube, out: pathlib.Path, *, last: int = 9, **options: Any
    ) -> tuple[UrlReport, Listener]:
        video, cancel, events = tube.live("Show"), threading.Event(), Listener()
        video.segments[last].hold(cancel.set)
        return fetch(video.url, out, cancel=cancel, events=events, **options), events

    @staticmethod
    def _deafen_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
        # As with a connection that is gone without a word.
        monkeypatch.setattr(engine, "_STOP_SECONDS", 0.5)
        monkeypatch.setattr(engine, "_ask_to_stop", lambda _process: None)

    @pytest.mark.parametrize("ending", ["cancel", "lost connection", "killed", "not mended"])
    @pytest.mark.parametrize(
        ("preset", "apart"),
        [("best", True), ("mp4", True), ("480p", True), ("audio", True), ("best", False)],
    )
    def test_its_name_says_what_it_is(
        self,
        tube: Tube,
        out: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        preset: str,
        ending: str,
        apart: bool,
    ) -> None:
        """However it ended: probe() compares the two. And there is sound."""
        video, cancel = tube.live("Show", apart=apart), threading.Event()
        video.segments[15].hold(video.drop if ending == "lost connection" else cancel.set)
        if ending in ("killed", "not mended"):
            self._deafen_ffmpeg(monkeypatch)
        if ending == "not mended":
            monkeypatch.setattr(engine.EngineYDL, "_mend", lambda _self, _path: None)
        report = fetch(video.url, out, cancel=cancel, format_preset=preset)
        assert statuses(report) == [SAVED]
        (name,) = files(out)
        assert name.endswith(" live.mp3" if preset == "audio" else " 360p live.mp4")
        seconds, codecs = probe(out / name)
        assert seconds >= 5
        assert codecs == (["mp3"] if preset == "audio" else ["aac", "h264"])

    def test_ffmpeg_has_the_time_to_finish(self, tube: Tube, out: pathlib.Path) -> None:
        # While it waits for the next segment it does not listen.
        video, cancel = tube.live("Show", pause=5), threading.Event()
        video.segments[2].hold(cancel.set)
        report = fetch(video.url, out, cancel=cancel)
        assert statuses(report) == [SAVED]
        recording = pathlib.Path(report.items[0].path)
        assert b"mfra" in recording.read_bytes()
        assert engine._has_end(str(recording))
        recording.write_bytes(recording.read_bytes()[:-16])
        assert not engine._has_end(str(recording))

    def test_in_a_list_it_is_left_out(self, tube: Tube, out: pathlib.Path) -> None:
        # It would go on until the disk is full, and nothing after it be saved.
        first, last = (tube.video(name, progressive(name)) for name in ("first", "last"))
        live = tube.live("Show")
        listing = tube.playlist("Course", [first, live, last])
        events = Listener()
        report = fetch(listing.url, out, playlist=True, events=events)
        assert statuses(report) == [SAVED, UNAVAILABLE, SAVED]
        assert "paste its own link" in report.items[1].reason
        assert report.items[1].url == live.url
        assert events.recorded == []
        assert not any("/live/" in path for path in tube.requests)
        assert "paste its own link" in engine.summarise([report])

    def test_the_front_end_hears_when_it_begins_and_ends(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        report, events = self._record(tube, out)
        assert events.recorded == [True, False]
        assert statuses(report) == [SAVED]
        assert not report.cancelled
        assert report.items[0].warnings == ("The recording was stopped here.",)

    def test_a_file_without_a_picture_in_it_is_none(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Stopped after ffmpeg made the file, and before anything arrived.
        monkeypatch.setattr(engine, "_has_fragment", lambda _path: False)
        report, _events = self._record(tube, out)
        assert (report.cancelled, report.items) == (True, ())
        assert files(out) == []

    @pytest.mark.parametrize("apart", [True, False])
    @pytest.mark.parametrize("ending", [PostProcessingError("disk full"), KeyboardInterrupt()])
    def test_a_conversion_that_fails_leaves_the_recording(
        self,
        tube: Tube,
        out: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        ending: BaseException,
        apart: bool,
    ) -> None:
        def run(_self: Any, info: dict[str, Any]) -> None:
            pathlib.Path(info["filepath"]).with_suffix(".mp3").write_bytes(b"half")
            raise ending

        monkeypatch.setattr(FFmpegExtractAudioPP, "run", run)
        video, cancel = tube.live("Show", apart=apart), threading.Event()
        video.segments[9].hold(cancel.set)
        report = fetch(video.url, out, cancel=cancel, format_preset="audio")
        assert statuses(report) == [SAVED]
        assert "could not be converted" in report.items[0].warnings[1]
        (name,) = files(out)
        assert name.endswith(" live.m4a" if apart else " live.mp4")
        assert report.items[0].path == str(out / name)
        assert probe(out / name)[1] == (["aac"] if apart else ["aac", "h264"])

    def test_a_repair_that_fails_leaves_the_recording(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def run_ffmpeg(*_args: Any, **_kwargs: Any) -> None:
            raise PostProcessingError("Conversion failed!")

        monkeypatch.setattr(FFmpegPostProcessor, "run_ffmpeg", run_ffmpeg)
        video, cancel = tube.live("Show", apart=False), threading.Event()
        video.formats[0]["stretched_ratio"] = 1.5
        video.segments[9].hold(cancel.set)
        report = fetch(video.url, out, cancel=cancel)
        assert statuses(report) == [SAVED]
        assert probe(pathlib.Path(report.items[0].path))[1] == ["aac", "h264"]

    @pytest.mark.parametrize("mended", [True, False])
    def test_an_ffmpeg_that_does_not_listen_is_ended(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mended: bool
    ) -> None:
        self._deafen_ffmpeg(monkeypatch)
        if not mended:
            real = FFmpegPostProcessor.run_ffmpeg

            def run_ffmpeg(self: Any, path: str, target: str, *args: Any, **kwargs: Any) -> None:
                real(self, path, target, *args, **kwargs)
                raise PostProcessingError("no space left")

            monkeypatch.setattr(FFmpegPostProcessor, "run_ffmpeg", run_ffmpeg)
        report, _events = self._record(tube, out, last=15)
        assert statuses(report) == [SAVED]
        (name,) = files(out)
        # Windows does not play fragments without the end that ffmpeg gives them.
        assert engine._has_fragment(str(out / name)) is not mended
        seconds, codecs = probe(out / name)
        assert seconds >= 5
        assert codecs == ["aac", "h264"]

    @pytest.mark.skipif(sys.platform != "win32", reason="how Chocolatey and Scoop install it")
    def test_the_ffmpeg_behind_a_stand_in_is_ended_too(self, tmp_path: pathlib.Path) -> None:
        # Theirs on PATH only starts the real one. That went on recording, and as
        # it had the file open the recording was reported as lost.
        recording = tmp_path / "Show.mp4.part"
        real = f"import time; f = open({str(recording)!r}, 'w'); print(flush=True); time.sleep(60)"
        starts_it = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {real!r}])"
        with subprocess.Popen([sys.executable, "-c", starts_it], stdout=subprocess.PIPE) as process:
            assert process.stdout is not None
            process.stdout.readline()  # it has the file open
            engine._end(process)
        engine._patiently(recording.unlink)

    def test_what_a_crash_left_of_one_is_not_touched(self, tube: Tube, out: pathlib.Path) -> None:
        video, kept = tube.live("Show"), {}
        for _ in range(2):  # within the minute that yt-dlp puts into the title
            video.live_since.clear()
            cancel = threading.Event()
            video.segments[9].hold(cancel.set)
            report = fetch(video.url, out, cancel=cancel)
            assert statuses(report) == [SAVED]
            path = pathlib.Path(report.items[0].path)
            left = path.rename(f"{path}.part")
            kept[left] = left.read_bytes()
        assert len(kept) == 2
        assert all(left.read_bytes() == content for left, content in kept.items())

    def test_the_video_of_a_stream_that_is_over_is_not_the_recording(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        # Also with a title so long that yt-dlp's date is cut off.
        video, cancel = tube.live("\u0645" * 100), threading.Event()
        video.segments[9].hold(cancel.set)
        assert statuses(fetch(video.url, out, cancel=cancel)) == [SAVED]
        video.is_live = False
        video.formats = tube.video("Other", progressive("whole")).formats
        report = fetch(video.url, out)
        assert statuses(report) == [SAVED]
        assert max(len(name.encode()) for name in files(out)) <= 250

    def test_one_that_cannot_be_opened_is_a_failure(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.live("Show")
        video.media[0].status = 404
        report = fetch(video.url, out)
        assert statuses(report) == [FAILED]
        assert files(out) == []

    def test_sponsor_segments_are_not_looked_for(self, tube: Tube, out: pathlib.Path) -> None:
        # The stand-in would complain about the question.
        report, _events = self._record(tube, out, sponsorblock=True)
        assert report.items[0].warnings == ("The recording was stopped here.",)


class TestHoldingFilesOpen:
    def test_control_yt_dlp_leaves_the_file_open(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Why engine.py collects garbage before it deletes the pieces. If this
        fails, yt-dlp closes the file itself now and that can go."""
        streams: list[Any] = []
        downloader: Any = FragmentFD
        real = downloader._prepare_frag_download

        def prepare(self: Any, ctx: dict[str, Any]) -> None:
            real(self, ctx)
            streams.append(ctx["dest_stream"])

        monkeypatch.setattr(downloader, "_prepare_frag_download", prepare)
        monkeypatch.setattr(engine.gc, "collect", lambda: 0)
        monkeypatch.setattr(engine, "_remove_pieces", lambda _name: None)
        video, cancel = tube.video("Stream", hls("whole", segments=12)), threading.Event()
        video.segments[6].hold(cancel.set)
        fetch(video.url, out, cancel=cancel)
        assert [stream.closed for stream in streams] == [False]
        streams[0].close()

    def test_another_thread_collecting_garbage_is_waited_for(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Python's collect() does nothing then, and returns at once.
        real, busy = gc.collect, [1, 2]
        monkeypatch.setattr(engine.gc, "collect", lambda: 0 if busy and busy.pop() else real())
        video, cancel = tube.video("Stream", hls("whole", segments=12)), threading.Event()
        video.segments[6].hold(cancel.set)
        assert fetch(video.url, out, cancel=cancel).cancelled
        assert files(out) == []

    @pytest.mark.skipif(sys.platform != "win32", reason="only Windows keeps open files")
    def test_but_not_for_long(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(engine.gc, "collect", lambda: 0)
        video, cancel = tube.video("Stream", hls("whole", segments=12)), threading.Event()
        video.segments[6].hold(cancel.set)
        report = fetch(video.url, out, cancel=cancel)
        assert report.cancelled
        assert len(files(out)) >= 2  # what the next download deletes before it starts
        monkeypatch.undo()
        gc.collect()
        assert statuses(fetch(video.url, out)) == [SAVED]
        assert len(files(out)) == 1


class TestVirusScanner:
    @pytest.fixture(autouse=True)
    def pauses(self, monkeypatch: pytest.MonkeyPatch) -> list[float]:
        """How long the app and yt-dlp have waited; here they do not."""
        pauses: list[float] = []
        monkeypatch.setattr(time, "sleep", pauses.append)
        return pauses

    def test_one_reading_the_finished_video_does_not_fail_it(
        self,
        tube: Tube,
        out: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        pauses: list[float],
    ) -> None:
        # yt-dlp's own four attempts are over within a hundredth of a second.
        real, refusals = os.replace, [1, 2, 3, 4, 5]

        def replace(source: Any, target: Any) -> None:
            if str(source).endswith(".part") and refusals:
                refusals.pop()
                raise PermissionError(13, "in use")
            real(source, target)

        monkeypatch.setattr(os, "replace", replace)
        video = tube.video("Intro", progressive("first"))
        report = fetch(video.url, out)
        assert statuses(report) == [SAVED], report.items[0].reason
        assert report.items[0].warnings == ()
        assert 1 < sum(pauses) < 5

    def test_one_reading_a_segment_does_not_fail_the_video(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real, refusals = os.remove, [True] * 7  # as often as yt-dlp tries

        def remove(path: Any, **kwargs: Any) -> None:
            if str(path).endswith("-Frag3") and refusals:
                refusals.pop()
                raise PermissionError(13, "in use")
            real(path, **kwargs)

        monkeypatch.setattr(os, "remove", remove)
        video = tube.video("Stream", hls("whole", segments=6))
        report = fetch(video.url, out)
        assert statuses(report) == [SAVED], report.items[0].reason
        assert "Unable to remove file" in report.items[0].warnings[0]
        assert files(out) == [f"Stream [{video.id}] 360p.ts"]

    def test_one_reading_the_mp3_does_not_fail_it(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real, refusals = os.replace, [1, 2]

        def replace(source: Any, target: Any) -> None:
            if str(target).endswith("].mp3") and refusals:
                refusals.pop()
                raise PermissionError(13, "in use")
            real(source, target)

        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(FFmpegExtractAudioPP, "run", _convert)
        video = tube.video("Song", audio_only("sound", b"sound"))
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [SAVED]
        assert files(out) == [f"Song [{video.id}].mp3"]

    def test_a_file_in_use_for_a_moment_is_removed(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path, real, refusals = tmp_path / "file", os.remove, [1, 2]
        path.touch()

        def remove(target: str) -> None:
            if refusals:
                refusals.pop()
                raise PermissionError(13, "in use")
            real(target)

        monkeypatch.setattr(engine.os, "remove", remove)
        monkeypatch.setattr(engine.time, "sleep", lambda _seconds: None)
        engine._remove(str(path))
        assert not path.exists()


class TestCancel:
    def test_before_it_starts(self, tube: Tube, out: pathlib.Path) -> None:
        cancel = threading.Event()
        cancel.set()
        report = fetch(tube.video("Intro", progressive("first")).url, out, cancel=cancel)
        assert report.cancelled
        assert report.items == ()
        assert tube.requests == []

    def test_while_youtube_makes_it_wait(self, tube: Tube, out: pathlib.Path) -> None:
        # The seconds an advertisement would take, which yt-dlp sleeps through.
        video, cancel = tube.video("Intro", progressive("first")), threading.Event()
        video.formats[0]["available_at"] = int(time.time()) + 30
        timer = threading.Timer(0.3, cancel.set)
        timer.start()
        began = time.monotonic()
        report = fetch(video.url, out, cancel=cancel)
        timer.join()
        assert report.cancelled
        assert time.monotonic() - began < 10

    def test_control_it_does_wait(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"))
        video.formats[0]["available_at"] = available_at = int(time.time()) + 2
        asked_at: list[float] = []
        video.media[0].hold(lambda: asked_at.append(time.time()))
        assert statuses(fetch(video.url, out)) == [SAVED]
        assert asked_at[0] >= available_at

    def test_what_was_finished_is_in_the_report(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"{n}")) for n in range(3)]
        cancel = threading.Event()
        videos[1].page.hold(cancel.set)
        report = fetch(tube.playlist("Course", videos).url, out, playlist=True, cancel=cancel)
        assert report.cancelled
        assert [(item.title, item.status) for item in report.items] == [("Lesson 0", SAVED)]

    def test_a_video_that_was_failing_is_not_a_failure(self, tube: Tube, out: pathlib.Path) -> None:
        # The server refuses because of the cancel, as a killed ffmpeg fails.
        video, cancel = tube.video("Intro", progressive("first")), threading.Event()
        video.media[0].status = 403
        video.media[0].hold(cancel.set)
        report = fetch(video.url, out, cancel=cancel)
        assert report.cancelled
        assert report.items == ()

    def test_yt_dlp_can_find_ffmpeg_again_afterwards(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # What yt-dlp notes when the ffmpeg it asked for its version was ended.
        versions = {None: None, "ffmpeg": False, "ffprobe": "9.1"}
        monkeypatch.setattr(FFmpegPostProcessor, "_version_cache", versions)
        video, cancel = tube.video("Intro", progressive("first")), threading.Event()
        video.page.hold(cancel.set)
        fetch(video.url, out, cancel=cancel)
        assert versions == {None: None, "ffprobe": "9.1"}


class TestMerge:
    def _video(self, tube: Tube, tmp_path: pathlib.Path) -> Any:
        return tube.video(
            "Intro",
            video_only("picture", real_picture(tmp_path)),
            audio_only("sound", real_sound(tmp_path, 440)),
        )

    @needs_ffmpeg
    def test_the_merged_file_is_the_one_reported(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        video = self._video(tube, tmp_path)
        for expected in (SAVED, PRESENT):
            report = fetch(video.url, out)
            assert statuses(report) == [expected]
            assert files(out) == [f"Intro [{video.id}] 360p.mp4"]
            assert report.items[0].path == str(out / files(out)[0])

    @needs_ffmpeg
    def test_a_merge_that_fails_leaves_no_video(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        video = tube.video(
            "Intro",
            video_only("picture", real_picture(tmp_path)),
            audio_only("sound", b"this is no sound"),
        )
        report = fetch(video.url, out)
        assert statuses(report) == [FAILED]
        assert "Postprocessing" in report.items[0].reason
        # The two halves stay, as a retry can use them. No name looks finished.
        assert [name.split("]")[1] for name in files(out)] == [" 360p.f0.mp4", " 360p.f1.m4a"]

    @needs_ffmpeg
    def test_vp9_and_aac_become_an_mkv(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        picture = video_only("picture", real_vp9(tmp_path))
        sound = audio_only("sound", real_sound(tmp_path, 440))
        video = tube.video("Intro", dataclasses.replace(picture, ext="webm"), sound)
        video.formats[0]["vcodec"] = "vp9"
        for expected in (SAVED, PRESENT):
            report = fetch(video.url, out)
            assert statuses(report) == [expected], report.items[0].reason
            assert files(out) == [f"Intro [{video.id}] 360p.mkv"]

    @needs_ffmpeg
    @pytest.mark.parametrize(("codec", "made"), [("avc1.4d401f", "mp4"), ("vp09.00.40.08", "mkv")])
    def test_the_codec_of_the_sound_may_be_unknown(
        self, tube: Tube, out: pathlib.Path, tmp_path: pathlib.Path, codec: str, made: str
    ) -> None:
        # In YouTube's HLS streams it always is, and yt-dlp then makes an MKV.
        body = real_vp9(tmp_path) if made == "mkv" else real_picture(tmp_path)
        sound = audio_only("sound", real_sound(tmp_path, 440))
        video = tube.video(
            "Intro",
            video_only("picture", body),
            dataclasses.replace(sound, ext="mp4", fields={"vcodec": "none"}),
        )
        video.formats[0]["vcodec"] = codec
        assert statuses(fetch(video.url, out, format_preset="mp4")) == [SAVED]
        (name,) = files(out)
        assert name.endswith(f".{made}")
        probe(out / name)

    def test_a_codec_that_is_known_is_left_as_it_is(self) -> None:
        # Dolby is no AAC, and what a recording does with AAC would end it.
        formats: list[dict[str, Any]] = [
            {"ext": "mp4", "vcodec": "none", "acodec": "ec-3"},
            {"ext": "mhtml", "vcodec": "none", "acodec": "none"},
            {"ext": "mp4", "vcodec": "avc1", "acodec": None},
        ]
        before = [dict(fmt) for fmt in formats]
        engine._name_the_sound(formats)
        assert formats == before


class TestRepairs:
    def test_a_failed_repair_is_not_skipped_by_the_retry(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """yt-dlp repairs a stream it has just downloaded, but not a file that
        was there: the retry would have called the unrepaired one present."""
        repaired: list[str] = []

        def run_ffmpeg(_self: Any, path: str, out_path: str, *_args: Any, **_kwargs: Any) -> None:
            repaired.append(path)
            if len(repaired) == 1:
                raise PostProcessingError("Conversion failed!")
            pathlib.Path(out_path).write_bytes(b"repaired")

        monkeypatch.setattr(FFmpegPostProcessor, "run_ffmpeg", run_ffmpeg)
        monkeypatch.setattr(FFmpegPostProcessor, "available", True)
        video = tube.video("Intro", progressive("first"))
        video.formats[0]["stretched_ratio"] = 1.5
        report = fetch(video.url, out)
        assert statuses(report) == [FAILED]
        assert files(out) == []
        report = fetch(video.url, out)
        assert statuses(report) == [SAVED]
        assert pathlib.Path(report.items[0].path).read_bytes() == b"repaired"


class TestSponsorBlock:
    def test_a_cut_that_fails_halfway_gives_the_video_back(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # yt-dlp moves the original aside before it puts the shorter one in
        # its place, and a virus scanner can be reading that one.
        def run(_self: Any, info: dict[str, Any]) -> None:
            path = pathlib.Path(info["filepath"])
            path.with_suffix(".temp.mp4").write_bytes(b"shorter")
            path.rename(path.with_suffix(".uncut.mp4"))
            raise PermissionError(13, "in use")

        monkeypatch.setattr(ModifyChaptersPP, "run", run)
        video = tube.video("Intro", progressive("first"))
        tube.sponsors(video)
        report = fetch(video.url, out, sponsorblock=True)
        assert statuses(report) == [SAVED]
        assert "in use" in report.items[0].warnings[0]
        assert files(out) == [f"Intro [{video.id}] 360p.mp4"]
        assert tube.names({"": pathlib.Path(report.items[0].path).read_bytes()}) == ["first"]

    @staticmethod
    def _twice(tube: Tube, out: pathlib.Path, monkeypatch: Any, **options: Any) -> UrlReport:
        """The same video without cutting, then with it."""

        def run(_self: Any, info: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
            pathlib.Path(info["filepath"]).write_bytes(b"cut")
            return [], info

        video = tube.video("Intro", progressive("first"), subtitles={"en": "a", "ar": "b"})
        first = fetch(video.url, out)
        whole = pathlib.Path(first.items[0].path).read_bytes()
        monkeypatch.setattr(ModifyChaptersPP, "run", run)
        second = fetch(video.url, out, sponsorblock=True, **options)
        assert statuses(second) == [PRESENT]
        assert pathlib.Path(second.items[0].path).read_bytes() == whole
        return second

    def test_a_video_that_was_there_is_not_cut(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Nor is SponsorBlock asked, which the stand-in would complain about.
        (warning,) = self._twice(tube, out, monkeypatch).items[0].warnings
        assert "only cut out of new downloads" in warning
        assert "subtitles" not in warning

    def test_after_a_cancel_the_user_hears_how_to_get_it_cut(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        # The video is whole by then, so it is kept, but it is not cut.
        cancel = threading.Event()
        video = tube.video("Intro", progressive("first"))
        events = Listener(on_step=lambda _name: cancel.set())
        report = fetch(video.url, out, sponsorblock=True, events=events, cancel=cancel)
        assert report.cancelled
        assert files(out) == [f"Intro [{video.id}] 360p.mp4"]
        report = fetch(video.url, out, sponsorblock=True)
        assert statuses(report) == [PRESENT]
        assert "delete its file first" in report.items[0].warnings[0]

    def test_new_subtitles_beside_it_may_not_match(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        report = self._twice(tube, out, monkeypatch, subtitles=True)
        (warning,) = report.items[0].warnings
        assert "new subtitles may not match" in warning

    def test_nor_is_a_finished_mp3(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Song", audio_only("sound", b"sound"))
        out.mkdir()
        (out / f"Song [{video.id}].mp3").write_bytes(b"converted")
        report = fetch(video.url, out, format_preset="audio", sponsorblock=True)
        assert statuses(report) == [PRESENT]
        assert "only cut out of new downloads" in report.items[0].warnings[0]


class TestSubtitles:
    def test_the_user_hears_nothing_about_impersonation(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        video = tube.video("Intro", progressive("first"), subtitles={"en": "a", "ar": "b"})
        report = fetch(video.url, out, subtitles=True)
        assert statuses(report) == [SAVED]
        assert report.items[0].warnings == ()
        assert len(files(out)) == 3

    def test_they_never_cost_the_video(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # _write_subtitles is private to yt-dlp, and can be renamed any day.
        if "_write_subtitles" in vars(engine.EngineYDL):
            monkeypatch.delattr(engine.EngineYDL, "_write_subtitles")
        video = tube.video("Intro", progressive("first"), subtitles={"en": "a", "ar": "b"})
        video.subtitles["en"].status = 429
        report = fetch(video.url, out, subtitles=True)
        assert statuses(report) == [SAVED]
        assert report.items[0].warnings == (
            "The English subtitles could not be downloaded (HTTP Error 429: Too Many Requests)",
        )

    @pytest.mark.parametrize("status", [404, 429, 503])
    def test_one_that_cannot_be_fetched_is_a_warning(
        self, tube: Tube, out: pathlib.Path, status: int
    ) -> None:
        video = tube.video("Intro", progressive("first"), subtitles={"en": "a", "ar": "b"})
        video.subtitles["en"].status = status
        report = fetch(video.url, out, subtitles=True)
        assert statuses(report) == [SAVED]
        (warning,) = report.items[0].warnings
        assert str(status) in warning
        name = f"Intro [{video.id}] 360p"
        assert files(out) == [f"{name}.ar.srt", f"{name}.mp4"]

    def test_an_error_after_them_is_still_a_failure(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"), subtitles={"en": "a", "ar": "b"})
        video.media[0].status = 403
        report = fetch(video.url, out, subtitles=True)
        assert statuses(report) == [FAILED]

    def test_each_missing_language_is_named(self, tube: Tube, out: pathlib.Path) -> None:
        report = fetch(tube.video("Intro", progressive("first")).url, out, subtitles=True)
        assert report.items[0].warnings == (
            "There are no English subtitles",
            "There are no Arabic subtitles",
        )


_FROM_NAMED = "ar-en-j3PyPqV-e1s"


class TestSubtitleLanguages:
    # As YouTube lists them: a translation into every language, of the
    # automatic captions ("ar") and of every real track ("ar-en-US").
    AUTOMATIC = (
        *("en", "en-orig", "ar", "fr", "de"),
        *(f"{into}-{track}" for into in ("en", "ar", "fr") for track in ("en-US", "fr", "de")),
    )

    @pytest.mark.parametrize(
        ("real", "expected"),
        [
            ((), ["en", "ar"]),
            (("fr", "de"), ["en", "ar"]),
            # No automatic captions in a language that has real ones.
            (("en-US", "en-GB", "fr"), ["en-US", "en-GB", "ar"]),
            (("en", "ar-EG", "ar-001"), ["en", "ar-EG", "ar-001"]),
        ],
    )
    def test_which_are_fetched(
        self, out: pathlib.Path, real: tuple[str, ...], expected: list[str]
    ) -> None:
        options = DownloadOptions(str(out), subtitles=True)
        ydl = engine.EngineYDL("https://youtu.be/x", options, Listener(), threading.Event())
        tracks = [{"ext": "srt", "url": "u"}]
        chosen = ydl.process_subtitles(
            "id", dict.fromkeys(real, tracks), dict.fromkeys(self.AUTOMATIC, tracks)
        )
        assert list(chosen or {}) == expected

    @pytest.mark.parametrize(
        ("real", "expected"),
        [
            # As on YouTube's first video, which nobody speaks clearly in.
            (("de", "en"), {"en": "en", "ar": "ar-en"}),
            (("de", "en-GB"), {"en-GB": "en-GB", "ar": "ar-en-GB"}),
            (("fr", "de"), {"en": "en-fr", "ar": "ar-fr"}),
            ((), {}),
            # The uploader gave these tracks a name, which YouTube adds as an ID.
            (("en-j3PyPqV-e1s", "en-eEY6OEpapPo"), {"en": "en-j3PyPqV-e1s", "ar": _FROM_NAMED}),
            (("en-j3PyPqV-e1s", "en-US"), {"en-US": "en-US", "ar": _FROM_NAMED}),
            # "ar!": there are automatic Arabic captions as well.
            (("de", "ar!"), {"en": "en-de", "ar": "ar"}),
        ],
    )
    def test_a_translation_when_there_is_nothing_else(
        self, out: pathlib.Path, real: tuple[str, ...], expected: dict[str, str]
    ) -> None:
        options = DownloadOptions(str(out), subtitles=True)
        ydl = engine.EngineYDL("https://youtu.be/x", options, Listener(), threading.Event())
        plain = [key.rstrip("!") for key in real if key.endswith("!")]
        real = tuple(key for key in real if not key.endswith("!"))
        translations = [f"{into}-{track}" for track in real for into in ("en", "ar", "fr")]
        chosen: Any = ydl.process_subtitles(
            "id",
            {key: [{"ext": "srt", "url": key}] for key in real},
            {key: [{"ext": "srt", "url": key}] for key in (*plain, *translations)},
        )
        assert {key: track["url"] for key, track in (chosen or {}).items()} == expected

    def test_a_named_track_is_saved_under_the_plain_code(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        video = tube.video(
            "Intro",
            progressive("first"),
            subtitles={"en-j3PyPqV-e1s": "with a name"},
            automatic={"en": "automatic", "ar": "automatic too"},
        )
        report = fetch(video.url, out, subtitles=True)
        assert report.items[0].warnings == ()
        name = f"Intro [{video.id}] 360p"
        assert files(out) == [f"{name}.ar.srt", f"{name}.en.srt", f"{name}.mp4"]
        assert "with a name" in (out / f"{name}.en.srt").read_text()

    def test_a_translation_is_saved_under_the_plain_code(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        video = tube.video(
            "Intro",
            progressive("first"),
            subtitles={"en": "english", "de": "german"},
            automatic={"ar-de": "from german", "ar-en": "from english", "de-en": "other"},
        )
        report = fetch(video.url, out, subtitles=True)
        assert statuses(report) == [SAVED]
        assert report.items[0].warnings == ()
        name = f"Intro [{video.id}] 360p"
        assert files(out) == [f"{name}.ar.srt", f"{name}.en.srt", f"{name}.mp4"]
        assert "from english" in (out / f"{name}.ar.srt").read_text()


class TestSignIn:
    """The browser's YouTube sign-in, which YouTube wants for some videos."""

    @pytest.fixture(autouse=True)
    def _with_deno(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(download, "_find_deno", lambda: "/fake/deno")

    def test_no_browser_is_opened_unless_asked_to(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        browsers.cookies = {"firefox": SIGNED_IN}
        report = fetch(tube.video("Intro", progressive("first")).url, out)
        assert statuses(report) == [SAVED]
        assert browsers.opened == []
        assert tube.cookies == [set()]

    def test_yt_dlp_gets_the_cookies_of_youtube_alone(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        browsers.cookies = {"firefox": (*SIGNED_IN, ".google.com SID", ".bank.example session")}
        video = tube.video("Intro", progressive("first"), sign_in=AGE_CHECK)
        report = fetch(video.url, out, use_cookies=True)
        assert statuses(report) == [SAVED]
        assert report.notice == ""
        assert tube.cookies == [{".youtube.com"}]

    def test_a_sign_in_that_was_read_before_is_used(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        browsers.cookies = {"firefox": SIGNED_IN}
        sign_in = download.read_sign_in()
        browsers.opened.clear()
        for name in ("One", "Two"):
            video = tube.video(name, progressive(name), sign_in=BOT_CHECK)
            report = download_url(
                video.url,
                DownloadOptions(str(out), use_cookies=True),
                Listener(),
                threading.Event(),
                sign_in,
            )
            assert statuses(report) == [SAVED]
        assert browsers.opened == []

    def test_the_download_goes_on_without_one(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        browsers.cookies = {"firefox": PermissionError(13, "in use")}
        report = fetch(tube.video("Intro", progressive("first")).url, out, use_cookies=True)
        assert statuses(report) == [SAVED]
        assert "Firefox" in report.notice
        assert summarise([report]).splitlines()[1:] == [report.notice]

    def test_a_missing_javascript_runtime_is_mentioned(
        self,
        tube: Tube,
        out: pathlib.Path,
        browsers: FakeBrowsers,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(download, "_find_deno", lambda: None)
        browsers.cookies = {"firefox": SIGNED_IN}
        report = fetch(tube.video("Intro", progressive("first")).url, out, use_cookies=True)
        assert "Deno" in report.notice

    @pytest.mark.parametrize(
        ("fields", "wanted"),
        [
            ({"sign_in": BOT_CHECK}, True),
            ({"sign_in": AGE_CHECK}, True),
            ({"unavailable": PRIVATE}, False),  # being signed in rarely helps
            ({"unavailable": REMOVED}, False),
        ],
    )
    def test_which_failures_it_would_help(
        self, tube: Tube, out: pathlib.Path, fields: dict[str, Any], wanted: bool
    ) -> None:
        report = fetch(tube.video("Intro", progressive("first"), **fields).url, out)
        assert statuses(report) == [FAILED]
        assert report.items[0].wants_sign_in is wanted


class TestOptions:
    def test_they_reach_yt_dlp(self, out: pathlib.Path) -> None:
        options = DownloadOptions(
            str(out),
            format_preset="audio",
            subtitles=True,
            sponsorblock=True,
            playlist=True,
            prefer_direct_formats=True,
        )
        ydl = engine.EngineYDL("https://youtu.be/x", options, Listener(), threading.Event())
        params: Any = ydl.params
        assert str(out) in params["outtmpl"]["default"]
        assert params["format"] == download.FORMAT_PRESETS["audio"]
        assert params["writesubtitles"] is True
        assert params["postprocessors"][0]["key"] == "SponsorBlock"
        assert params["noplaylist"] is False
        assert params["format_sort"] == download._format_sort("audio", True)

    @pytest.mark.parametrize(
        ("url", "playlist", "limit"),
        [
            ("https://www.youtube.com/watch?v=x&list=RDx", True, 200),
            ("https://www.youtube.com/playlist?list=PLx", True, None),
            ("https://www.youtube.com/watch?v=x&list=RDx", False, 1),
        ],
    )
    def test_only_a_mix_is_limited(
        self, out: pathlib.Path, url: str, playlist: bool, limit: int | None
    ) -> None:
        options = DownloadOptions(str(out), playlist=playlist)
        ydl = engine.EngineYDL(url, options, Listener(), threading.Event())
        params: Any = ydl.params
        assert params.get("playlistend") == limit


_BROKEN_HINT = "YouTube changed something and yt-dlp can't handle it yet."
_BOT_HINT = "YouTube wants you to sign in for this video."
_ACCESS_HINT = "This video isn't accessible"
_RATE_HINT = "YouTube is rate-limiting requests."
_REPORT_TAIL = (
    "; please report this issue on https://github.com/yt-dlp/yt-dlp/issues?q= , "
    "filling out the appropriate issue template. Confirm you are on the latest "
    "version using  yt-dlp -U"
)


class TestFriendlyError:
    """friendly_error() adds actionable hints to known yt-dlp failures."""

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
            (
                f"ERROR: [youtube] abc: {AGE_CHECK}",
                _BOT_HINT,
                "[youtube] abc: Sign in to confirm your age. This video may be inappropriate for "
                "some users.",
            ),
            (
                "ERROR: [youtube:tab] WL: Login details are needed to download this content. "
                "Use --cookies-from-browser or --cookies for the authentication",
                _BOT_HINT,
                "[youtube:tab] WL: Login details are needed to download this content.",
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
            (
                "ERROR: [youtube] abc: Video unavailable. The current session has been "
                "rate-limited by YouTube for up to an hour",
                _RATE_HINT,
                "[youtube] abc: Video unavailable. The current session has been "
                "rate-limited by YouTube for up to an hour",
            ),
        ],
    )
    def test_maps_known_classes(self, raw: str, hint: str, reason: str) -> None:
        result = engine.friendly_error(raw)
        assert hint in result
        assert result.endswith(f"(Reason: {reason})")

    @pytest.mark.parametrize(
        "raw",
        [
            BOT_CHECK,
            AGE_CHECK,
            PRIVATE,
            "Join this channel to get access to members-only content like this video",
        ],
    )
    def test_names_the_option_that_would_help(self, raw: str) -> None:
        hint = engine.friendly_error(raw)
        assert "Use my browser's YouTube sign-in" in hint
        assert "--use-cookies" in hint
        assert "--cookies-from-browser" not in hint  # which is not an option of this app
        assert len(hint) <= 300

    @pytest.mark.parametrize("raw", [BOT_CHECK, AGE_CHECK, PRIVATE, REMOVED])
    def test_but_not_when_it_is_on_or_no_use(self, raw: str) -> None:
        hint = engine.friendly_error(raw, use_cookies=raw != REMOVED)
        assert "--use-cookies" not in hint

    def test_strips_report_boilerplate(self) -> None:
        result = engine.friendly_error(
            f"ERROR: abc: An extractor error has occurred.{_REPORT_TAIL}"
        )
        assert "please report" not in result.lower()
        assert "github.com" not in result
        assert "yt-dlp -U" not in result

    def test_strips_truncated_boilerplate(self) -> None:
        raw = f"ERROR: abc: An extractor error has occurred.{_REPORT_TAIL}"[:90]
        result = engine.friendly_error(raw)
        assert "please report" not in result.lower()

    @pytest.mark.parametrize(
        "raw",
        ["ERROR: Unable to download webpage: timed out", "Postprocessing: ffmpeg not found", ""],
    )
    def test_passthrough_unknown(self, raw: str) -> None:
        assert engine.friendly_error(raw) == raw

    def test_long_reason_fits_history_cap(self) -> None:
        raw = "ERROR: An extractor error has occurred. " + "x" * 1000
        result = engine.friendly_error(raw)
        assert result.startswith(_BROKEN_HINT)
        assert len(result) <= 300
        assert result.endswith("...)")


class TestAnotherCopy:
    """The command beside the window, or two of the command."""

    HOLD = (
        "import sys, engine\n"
        "release = engine._claim(sys.argv[1])\n"
        "print('claimed', flush=True)\n"
        "sys.stdin.read()\n"
    )

    def test_one_video_is_downloaded_by_one_of_them(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"))
        path = out / f"Intro [{video.id}] 360p.mp4"
        app = str(pathlib.Path(engine.__file__).parent)
        other = subprocess.Popen(
            [sys.executable, "-c", self.HOLD, str(path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": app},
        )
        try:
            assert other.stdout is not None
            assert other.stdout.readline().strip() == b"claimed"
            report = fetch(video.url, out)
            assert statuses(report) == [FAILED]
            assert "already downloading" in report.items[0].reason
            assert video.media[0].path not in tube.requests
        finally:
            other.kill()
            other.communicate()
        # Its end, however it came, sets the video free.
        assert statuses(fetch(video.url, out)) == [SAVED]

    def test_control_two_videos_do_not_wait_for_each_other(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        release = engine._claim(str(out / "Another [video000001] 360p.mp4"))
        assert release is not None
        try:
            assert statuses(fetch(tube.video("Intro", progressive("first")).url, out)) == [SAVED]
        finally:
            release()

    @staticmethod
    def _no_temporary_folder() -> str:
        raise FileNotFoundError(2, "No usable temporary directory found")

    def test_without_a_temporary_folder_it_downloads_all_the_same(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tempfile, "gettempdir", self._no_temporary_folder)
        assert statuses(fetch(tube.video("Intro", progressive("first")).url, out)) == [SAVED]

    def test_nor_does_that_stop_the_app_from_opening(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(tempfile, "gettempdir", self._no_temporary_folder)
        spec = importlib.util.spec_from_file_location("engine_copy", engine.__file__)
        assert spec is not None
        assert spec.loader is not None
        copy = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "engine_copy", copy)  # dataclasses look there
        spec.loader.exec_module(copy)

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            # What msvcrt.locking and fcntl.lockf say of a byte that is taken.
            (PermissionError(errno.EACCES, "Permission denied"), FAILED),
            (BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"), FAILED),
            # And what a network folder says that has no locks.
            (OSError(errno.ENOLCK, "No locks available"), SAVED),
            (OSError(errno.EINVAL, "Invalid argument"), SAVED),
        ],
    )
    def test_only_a_taken_byte_means_another_copy(
        self,
        tube: Tube,
        out: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        error: OSError,
        status: ItemStatus,
    ) -> None:
        def lock_byte(*_args: Any) -> None:
            raise error

        monkeypatch.setattr(engine, "_lock_byte", lock_byte)
        report = fetch(tube.video("Intro", progressive("first")).url, out)
        assert statuses(report) == [status]


class TestNewerYtDlp:
    """The app updates yt-dlp by itself, so its inside can change any day."""

    def test_every_method_replaced_is_known_to_the_self_test(self) -> None:
        # One that yt-dlp renames is never called again, without any error.
        own = {name for name in vars(engine.EngineYDL) if not name.startswith("__")}
        replaced = {name for name in own if hasattr(yt_dlp.YoutubeDL, name)}
        assert replaced == set(engine._REPLACED)
        assert not any(name.startswith("_") for name in replaced)

    @pytest.mark.parametrize(
        ("name", "args"),
        [
            ("dl", ("name", {"url": "http://127.0.0.1/x", "protocol": "http"})),
            ("process_ie_result", ({"_type": "video"},)),
            ("process_info", ({"id": "x", "title": "x", "ext": "mp4"},)),
            ("process_subtitles", ("x", {}, {})),
            ("report_warning", ("x",)),
            ("run_pp", (None, {})),
            ("trouble", ("x",)),
            ("urlopen", ("http://127.0.0.1/x",)),
        ],
    )
    def test_a_new_argument_is_passed_on(
        self, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str, args: Any
    ) -> None:
        got: list[Any] = []

        def newer(*_args: Any, brand_new: str = "", **_kwargs: Any) -> tuple[bool, bool]:
            got.append(brand_new)
            return False, True

        options = DownloadOptions(str(out))
        ydl = engine.EngineYDL("https://youtu.be/x", options, Listener(), threading.Event())
        monkeypatch.setattr(yt_dlp.YoutubeDL, name, newer)
        getattr(ydl, name)(*args, brand_new="yes")
        assert got[0] == "yes"


class TestSelfTest:
    """What updater.py runs in a new interpreter; here it only has to fail."""

    @pytest.fixture(autouse=True)
    def _own_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("no_proxy", "set by the test")
        monkeypatch.setattr(time, "sleep", lambda _seconds: None)  # between its attempts

    def test_passes(self, capfd: pytest.CaptureFixture[str]) -> None:
        engine.self_test()
        assert capfd.readouterr() == ("", "")

    def test_a_method_that_is_gone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine, "_REPLACED", (*engine._REPLACED, "no_such_method"))
        with pytest.raises(RuntimeError, match="no_such_method"):
            engine.self_test()

    def test_a_place_for_the_sign_in_that_is_gone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The cookies would be set on a name that yt-dlp no longer reads.
        monkeypatch.delattr(yt_dlp.YoutubeDL, "cookiejar")
        with pytest.raises(RuntimeError, match="no longer has cookiejar"):
            engine.self_test()

    def test_a_download_without_a_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(yt_dlp.YoutubeDL, "dl", lambda *_a, **_k: (True, True))
        with pytest.raises(RuntimeError, match="without a file"):
            engine.self_test()

    def test_a_virus_scanner_is_not_yt_dlps_fault(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # It holds the finished file for longer than yt-dlp tries to rename it,
        # and once more in the second attempt.
        real = os.replace
        refused: list[Any] = []

        def replace(source: Any, target: Any) -> None:
            if str(source).endswith(".part") and len(refused) < 14:
                refused.append(source)
                raise PermissionError(13, "in use")
            real(source, target)

        monkeypatch.setattr(os, "replace", replace)
        engine.self_test()
        assert len(refused) == 14

    def test_it_gives_up_after_three_attempts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        attempts: list[str] = []

        def dl(_self: Any, name: str, *_args: Any, **_kwargs: Any) -> tuple[bool, bool]:
            attempts.append(name)
            return True, True

        monkeypatch.setattr(yt_dlp.YoutubeDL, "dl", dl)
        with pytest.raises(RuntimeError, match="without a file"):
            engine.self_test()
        assert len(attempts) == 3

    def test_an_error_nobody_hears_of(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(yt_dlp.YoutubeDL, "report_error", lambda *_a, **_k: None)
        with pytest.raises(RuntimeError, match="404"):
            engine.self_test()

    def test_no_network_even_to_itself_is_not_yt_dlps_fault(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        def connect(*_args: Any) -> None:
            raise OSError("blocked by the firewall")

        monkeypatch.setattr("socket.socket.connect", connect)
        engine.self_test()
        assert "not checked" in capfd.readouterr().err


def _report(*items: ItemResult, **fields: Any) -> UrlReport:
    return UrlReport("url", "Course", items, **fields)


def _item(status: ItemStatus, reason: str = "", warnings: tuple[str, ...] = ()) -> ItemResult:
    return ItemResult(status, "Intro", "url", reason=reason, warnings=warnings)


class TestSummarise:
    def test_every_kind_is_counted(self) -> None:
        items = [_item(SAVED)] * 37 + [_item(PRESENT)] * 2 + [_item(UNAVAILABLE), _item(FAILED)]
        assert summarise([_report(*items)]) == (
            "Saved 37 \u00b7 already there 2 \u00b7 unavailable 1 \u00b7 failed 1\n"
        )

    def test_a_kind_there_is_none_of_is_left_out(self) -> None:
        assert summarise([_report(_item(PRESENT)), _report(_item(PRESENT))]) == "Already there 2"

    @pytest.mark.parametrize(
        ("item", "sentence"),
        [
            (_item(SAVED), "Download complete \u2014 Intro"),
            (_item(PRESENT), "Already there \u2014 Intro"),
            (_item(FAILED, "Too slow."), "Too slow."),
            (_item(UNAVAILABLE, "Private video."), "Private video."),
        ],
    )
    def test_one_video_gets_a_sentence(self, item: ItemResult, sentence: str) -> None:
        assert summarise([_report(item)]) == sentence

    def test_a_reason_they_all_share_is_given(self) -> None:
        reports = [_report(_item(FAILED, "Cannot create folder"))] * 3
        assert summarise(reports) == "Failed 3\nCannot create folder"

    def test_reasons_that_differ_are_not(self) -> None:
        reports = [_report(_item(FAILED, "One")), _report(_item(FAILED, "Two"))]
        assert summarise(reports) == "Failed 2"

    def test_a_cancel_keeps_what_was_saved(self) -> None:
        reports = [_report(_item(SAVED)), _report(cancelled=True)]
        assert summarise(reports) == "Cancelled \u2014 saved 1"

    def test_a_cancel_before_anything_was_saved(self) -> None:
        assert summarise([_report(cancelled=True)]) == "Download cancelled."

    def test_notices_and_warnings_follow(self) -> None:
        report = _report(_item(SAVED, warnings=("No subtitles",)), notice="only the first 200")
        assert summarise([report]).splitlines()[1:] == ["only the first 200", "No subtitles"]

    def test_the_same_notice_is_given_once(self) -> None:
        reports = [_report(_item(SAVED), notice="No sign-in")] * 2
        assert summarise(reports) == "Saved 2\nNo sign-in"

    def test_the_same_warning_is_given_once(self) -> None:
        items = [_item(SAVED, warnings=("No subtitles",))] * 3
        assert summarise([_report(*items)]) == "Saved 3\nNo subtitles (3 videos)"
