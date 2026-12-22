"""Tests for engine.py: what one link became, and what is on disk to show for it.

yt-dlp is the real one, on the local stand-in for YouTube (tests/media.py).
What the window and the command make of it is in tests/test_journeys.py.
"""

import dataclasses
import os
import pathlib
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.error import URLError

import pytest
import yt_dlp
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegPostProcessor
from yt_dlp.postprocessor.modify_chapters import ModifyChaptersPP
from yt_dlp.utils import PostProcessingError, ThrottledDownload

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
        self._on_step = on_step

    def video(self, title: str, thumbnail: str) -> None:
        self.videos.append(title)

    def progress(self, data: dict[str, Any]) -> None:
        self.statuses.append(data["status"])

    def postprocessing(self, name: str) -> None:
        self._on_step(name)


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

    def test_an_error_beside_a_finished_file(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = yt_dlp.YoutubeDL.dl

        def dl(self: Any, *args: Any, **kwargs: Any) -> Any:
            result = real(self, *args, **kwargs)
            self.report_error("something else went wrong")
            return result

        monkeypatch.setattr(yt_dlp.YoutubeDL, "dl", dl)
        report = fetch(tube.video("Intro", progressive("first")).url, out)
        assert statuses(report) == [FAILED]
        assert report.items[0].reason == "something else went wrong"


class TestItNeverRaises:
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


class TestRecovery:
    def test_expired_addresses_are_looked_up_again(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """yt-dlp does this inside extract_info(). It failed the download when
        the app called process_info() itself."""
        real = yt_dlp.YoutubeDL.dl
        expired = [True]

        def dl(self: Any, *args: Any, **kwargs: Any) -> Any:
            if expired.pop() if expired else False:
                raise ThrottledDownload
            return real(self, *args, **kwargs)

        monkeypatch.setattr(yt_dlp.YoutubeDL, "dl", dl)
        video = tube.video("Intro", progressive("first"))
        report = fetch(video.url, out)
        assert statuses(report) == [SAVED]
        assert tube.extracted == [video.id, video.id]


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
        def run(_self: Any, info: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
            source = pathlib.Path(info["filepath"])
            info["filepath"] = str(source.with_suffix(".mp3"))
            pathlib.Path(info["filepath"]).write_bytes(b"sound")
            return [str(source)], info

        monkeypatch.setattr(FFmpegExtractAudioPP, "run", run)
        video = tube.video("Intro", audio_only("sound", b"sound"))
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [SAVED]
        assert files(out) == [f"Intro [{video.id}].mp3"]


class TestMp3:
    """ffmpeg writes to the final name from the start."""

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
    @pytest.mark.parametrize("source", [".m4a", ".webm", ".opus"])
    def test_one_that_was_cut_off_is_made_again(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path, source: str
    ) -> None:
        # As a power cut leaves it: half an MP3, and what it is made from.
        video, mp3 = self._done(tube, tmp_path, out)
        whole = mp3.read_bytes()
        mp3.write_bytes(whole[: len(whole) // 2])
        mp3.with_suffix(source).write_bytes(real_sound(tmp_path, 440))
        report = fetch(video.url, out, format_preset="audio")
        assert statuses(report) == [SAVED]
        assert len(mp3.read_bytes()) == len(whole)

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
        assert files(out) == [f"Song [{video.id}].m4a"]  # which the retry converts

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


class TestVirusScanner:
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


class TestSubtitles:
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
