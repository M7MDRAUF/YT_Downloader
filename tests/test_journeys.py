"""Whole downloads, from pressing Download to the files on disk.

yt-dlp here is the real one; only YouTube is not (``tests/media.py``). The
tests say what a user would see and never how the app does it
(``tests/journeys.py``), so they hold across a refactor.

``known_defect`` marks behaviour that is wrong today, by the ID the plan gives
it. The test starts passing when the defect is fixed, and strict xfail turns
that into a failure until the mark is removed. Each defect has a control
beside it: the same journey without the trigger, which works today.
"""

import pathlib
import shutil
import socket
import subprocess
from collections.abc import Iterator

import pytest

import download
from tests.journeys import FRONT_ENDS, Cancel, FrontEnd, GuiRun, Run, run_cli, run_gui
from tests.media import (
    PRIVATE,
    REMOVED,
    HarnessError,
    Tube,
    audio_only,
    hls,
    local_tube,
    progressive,
    video_only,
)

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def known_defect(defect: str, today: str) -> pytest.MarkDecorator:
    # raises: any other exception is a broken test, not the defect.
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"{defect}: {today}")


def require_success(run: Run) -> None:
    """For a step a known-defect test only passes through on its way there.

    An assert would count as the defect, and hide that the test is broken.
    """
    if not run.ok:
        raise HarnessError(f"this step has to work: {run.text}")


@pytest.fixture
def out(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "videos"


@pytest.fixture(params=sorted(FRONT_ENDS))
def get(request: pytest.FixtureRequest) -> FrontEnd:
    """The window and the command, for what both must do alike."""
    return FRONT_ENDS[request.param]


def _real_audio(folder: pathlib.Path, pitch: int) -> bytes:
    """A second of sound that ffmpeg can convert, different for each *pitch*."""
    return _ffmpeg(folder / f"{pitch}.m4a", "-i", f"sine=frequency={pitch}:duration=1")


def _real_picture(folder: pathlib.Path) -> bytes:
    return _ffmpeg(folder / "picture.mp4", "-i", "color=size=64x36:rate=5:duration=1")


def _ffmpeg(target: pathlib.Path, *args: str) -> bytes:
    command = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", *args, str(target)]
    subprocess.run(command, check=True, timeout=30)
    return target.read_bytes()


# ---------------------------------------------------------------------------
# The harness itself
# ---------------------------------------------------------------------------


class TestTheHarness:
    def test_every_byte_arrives(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Ranged requests on the way, as with any real video over 10 MB.
        tube.ydl_params["http_chunk_size"] = 300_000
        video = tube.video("Intro", progressive("first", size=1_000_000))
        run = get(video.url, out)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first"]
        assert tube.requests.count(video.media[0].path) > 1

    @needs_ffmpeg
    def test_separate_picture_and_sound_are_merged(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        video = tube.video(
            "Intro",
            video_only("picture", _real_picture(tmp_path)),
            audio_only("sound", _real_audio(tmp_path, 440)),
        )
        run = run_gui(video.url, out)
        assert run.ok, run.text
        assert len(run.files) == 1
        assert all(route.path in tube.requests for route in video.media)

    def test_a_connection_elsewhere_fails_the_test(self) -> None:
        # 192.0.2.0/24 is reserved for documentation: nothing is ever there.
        with pytest.raises(HarnessError, match=r"192\.0\.2\.1"), local_tube():  # noqa: SIM117
            with pytest.raises(OSError, match="may not connect"):
                socket.create_connection(("192.0.2.1", 80), timeout=1)

    def test_a_cancel_that_never_happens_fails_the_test(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        video = tube.video("Intro", progressive("first"))
        with pytest.raises(HarnessError, match="before the moment to cancel"):
            run_gui(video.url, out, cancel=Cancel())


# ---------------------------------------------------------------------------
# C1, C2: files
# ---------------------------------------------------------------------------


class TestTwoVideosWithOneTitle:
    @known_defect("C1", "the second video is never saved, yet reported as complete")
    def test_both_are_saved_as_mp4(self, tube: Tube, out: pathlib.Path, get: FrontEnd) -> None:
        for name in ("first", "second"):
            run = get(tube.video("Intro", progressive(name)).url, out)
            require_success(run)
        assert tube.names(run.files) == ["first", "second"]

    @needs_ffmpeg
    @known_defect("C1", "the second video overwrites the first one's MP3")
    def test_both_are_saved_as_mp3(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path, get: FrontEnd
    ) -> None:
        for pitch in (440, 880):
            video = tube.video("Intro", audio_only(str(pitch), _real_audio(tmp_path, pitch)))
            run = get(video.url, out, format_preset="audio")
            require_success(run)
        assert [pathlib.Path(name).suffix for name in run.files] == [".mp3", ".mp3"]
        assert len(set(run.files.values())) == 2

    def test_control_one_video_twice_is_one_file(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video = tube.video("Intro", progressive("first"))
        for _ in range(2):
            run = get(video.url, out)
            assert run.ok, run.text
        assert tube.names(run.files) == ["first"]


class TestOneVideoInTwoQualities:
    @staticmethod
    def _url(tube: Tube) -> str:
        streams = progressive("large", height=1080), progressive("small", height=720)
        return tube.video("Intro", *streams).url

    @known_defect("C1", "the second quality is never saved, yet reported as complete")
    def test_both_are_saved(self, tube: Tube, out: pathlib.Path, get: FrontEnd) -> None:
        url = self._url(tube)
        for preset in ("1080p", "720p"):
            run = get(url, out, format_preset=preset)
            require_success(run)
        assert tube.names(run.files) == ["large", "small"]

    def test_control_one_quality_twice_is_one_file(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        url = self._url(tube)
        for _ in range(2):
            run = get(url, out, format_preset="720p")
            assert run.ok, run.text
        assert tube.names(run.files) == ["small"]


class TestSegmentedStream:
    """HLS, where yt-dlp skips a segment it cannot get and carries on."""

    @known_defect("C2", "a video with a hole in it is saved and reported as complete")
    def test_a_refused_segment_is_a_failure(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video = tube.video("Stream", hls("whole", segments=12))
        video.segments[5].status = 403
        run = get(video.url, out)
        assert tube.names(run.finished) == []
        assert not run.ok

    @known_defect("C2", "the cancelled download leaves a short file that the retry accepts")
    def test_retrying_after_a_cancel_completes_the_file(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        # The app downloads eight segments at once, and what a cancel leaves
        # behind then depends on which of them were in flight. One at a time,
        # and stopped partway through the seventh, it is the same every time.
        tube.ydl_params.update(concurrent_fragment_downloads=1, buffersize=1024)
        video, cancel = tube.video("Stream", hls("whole", segments=12)), Cancel()
        video.segments[6].hold(cancel)
        run_gui(video.url, out, cancel=cancel)
        run = run_gui(video.url, out)
        assert run.ok, run.text
        assert tube.names(run.files) == ["whole"]

    def test_control_a_healthy_stream_is_saved_whole(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        run = get(tube.video("Stream", hls("whole", segments=12)).url, out)
        assert run.ok, run.text
        assert tube.names(run.files) == ["whole"]


# ---------------------------------------------------------------------------
# H1: slow connections
# ---------------------------------------------------------------------------


class TestSlowConnection:
    @staticmethod
    def _download(tube: Tube, out: pathlib.Path, bytes_per_second: int) -> GuiRun:
        # The app reads 256 KB at a time, so at this speed yt-dlp would only
        # look at the clock every five seconds. Smaller reads show the same
        # behaviour in less time.
        tube.ydl_params.update(buffersize=8192, noresizebuffer=True)
        # Just over the three seconds yt-dlp waits before calling it throttled.
        video = tube.video("Intro", progressive("first", size=190_000))
        video.media[0].bytes_per_second = bytes_per_second
        return run_gui(video.url, out)

    @known_defect("H1", "a connection below 100 KB/s fails after three seconds")
    def test_a_slow_download_completes(self, tube: Tube, out: pathlib.Path) -> None:
        run = self._download(tube, out, 50_000)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first"]

    def test_control_a_fast_download_completes(self, tube: Tube, out: pathlib.Path) -> None:
        run = self._download(tube, out, 0)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first"]


# ---------------------------------------------------------------------------
# H2, H4, H5: playlists and channels
# ---------------------------------------------------------------------------


class TestPlaylist:
    @known_defect("H2", "one deleted video stops the whole playlist")
    def test_a_deleted_video_does_not_stop_the_rest(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        videos = [
            tube.video("One", progressive("first")),
            tube.video("Two", unavailable=REMOVED),
            tube.video("Three", progressive("third")),
        ]
        run = get(tube.playlist("Course", videos).url, out, playlist=True)
        assert tube.names(run.files) == ["first", "third"]
        assert "unavailable" in run.text.lower()

    def test_control_a_healthy_playlist_is_saved(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"lesson-{n}")) for n in range(3)]
        run = get(tube.playlist("Course", videos).url, out, playlist=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["lesson-0", "lesson-1", "lesson-2"]


class TestChannelLink:
    @staticmethod
    def _url(tube: Tube) -> str:
        videos = [tube.video(f"Clip {n}", progressive(f"clip-{n}")) for n in range(4)]
        return tube.channel("Studio", videos).url

    @known_defect("H4", "every video of the channel is looked up, however many there are")
    def test_it_is_not_searched_unless_asked_to(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        get(self._url(tube), out)
        assert len(tube.extracted) <= 1

    def test_control_the_playlist_option_downloads_it(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        run = get(self._url(tube), out, playlist=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["clip-0", "clip-1", "clip-2", "clip-3"]


@pytest.fixture(scope="module")
def mix_run(tmp_path_factory: pytest.TempPathFactory) -> Iterator[GuiRun]:
    """A Mix downloaded once for both tests below, as 200 videos take a while.

    Fixtures of this scope run before the one that stubs the cookie probe.
    """
    with pytest.MonkeyPatch.context() as patch, local_tube() as tube:
        patch.setattr(download, "get_cookies_browser", lambda: None)
        mix = tube.mix("My Mix", lambda n: tube.video(f"Song {n}", progressive(f"{n}", size=64)))
        yield run_gui(mix.url, tmp_path_factory.mktemp("mix"), playlist=True)


class TestLongList:
    @known_defect("H5", "a playlist ends at 200 videos and is reported as complete")
    def test_a_playlist_of_205_is_downloaded_in_full(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"{n}", size=64)) for n in range(205)]
        run = run_gui(tube.playlist("Course", videos).url, out, playlist=True)
        assert run.ok, run.text
        assert len(run.files) == 205
        assert tube.names(run.files) == sorted(str(n) for n in range(205))

    def test_control_an_endless_mix_stops_at_200(self, mix_run: GuiRun) -> None:
        assert mix_run.ok, mix_run.text
        assert len(mix_run.files) == 200

    @known_defect("H5", "nothing says that the Mix was cut at 200")
    def test_the_user_is_told_that_a_mix_was_cut(self, mix_run: GuiRun) -> None:
        assert "first 200" in mix_run.text


# ---------------------------------------------------------------------------
# H3, H7: what the user is told
# ---------------------------------------------------------------------------


class TestSubtitles:
    @known_defect("H3", "subtitles that cannot be fetched lose the video as well")
    def test_the_video_is_saved_without_them(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video = tube.video("Intro", progressive("first"), subtitles={"en": "english"})
        video.subtitles["en"].status = 429
        run = get(video.url, out, subtitles=True)
        assert tube.names(run.finished) == ["first"]
        # Both words: the command mentions subtitles whatever happens to them.
        assert "subtitle" in run.text.lower()
        assert "429" in run.text

    def test_control_they_are_saved_beside_the_video(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video = tube.video("Intro", progressive("first"), subtitles={"en": "english"})
        run = get(video.url, out, subtitles=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["english", "first"]


class TestStatusLine:
    @known_defect("H7", "the status line counts the failure without giving the reason")
    def test_it_gives_the_reason_for_a_failure(self, tube: Tube, out: pathlib.Path) -> None:
        run = run_gui(tube.video("Secret", unavailable=PRIVATE).url, out)
        assert run.state == "error"
        assert "private" in run.status.lower()

    def test_control_it_names_the_video_that_was_saved(self, tube: Tube, out: pathlib.Path) -> None:
        run = run_gui(tube.video("Intro", progressive("first")).url, out)
        assert run.state == "success"
        assert "Intro" in run.status


# ---------------------------------------------------------------------------
# Cancelling
# ---------------------------------------------------------------------------


class TestCancel:
    def test_while_the_video_is_looked_up(self, tube: Tube, out: pathlib.Path) -> None:
        video, cancel = tube.video("Intro", progressive("first")), Cancel()
        video.page.hold(cancel)
        run = run_gui(video.url, out, cancel=cancel)
        assert "cancel" in run.status.lower()
        assert not run.ok
        assert run.files == {}
        assert video.media[0].path not in tube.requests

    @known_defect("H6", "looking the video up carries on after Cancel")
    def test_no_request_is_made_after_it(self, tube: Tube, out: pathlib.Path) -> None:
        video, cancel = tube.video("Intro", progressive("first")), Cancel()
        video.page.hold(cancel)
        run_gui(video.url, out, cancel=cancel)
        assert tube.requests == [video.page.path]

    def test_in_the_middle_of_a_download(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video, cancel = tube.video("Intro", progressive("first", size=1_000_000)), Cancel()
        video.media[0].hold(cancel, after=600_000)
        run = get(video.url, out, cancel=cancel)
        assert "cancel" in run.text.lower()
        assert not run.ok
        assert run.finished == {}

    def test_retrying_after_it_completes_the_file(self, tube: Tube, out: pathlib.Path) -> None:
        video, cancel = tube.video("Intro", progressive("first", size=1_000_000)), Cancel()
        video.media[0].hold(cancel, after=600_000)
        run_gui(video.url, out, cancel=cancel)
        run = run_gui(video.url, out)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first"]

    def test_the_command_exits_with_130(self, tube: Tube, out: pathlib.Path) -> None:
        video, cancel = tube.video("Intro", progressive("first", size=1_000_000)), Cancel()
        video.media[0].hold(cancel, after=600_000)
        assert run_cli([video.url], out, cancel=cancel).exit_code == 130

    def test_between_two_urls(self, tube: Tube, out: pathlib.Path) -> None:
        first = tube.video("One", progressive("first"))
        second = tube.video("Two", progressive("second"))
        cancel = Cancel()
        run = run_gui([first.url, second.url], out, cancel=cancel, on_history=cancel)
        assert tube.names(run.files) == ["first"]
        assert tube.extracted == [first.id]
        assert not run.ok
        assert "1" in run.status  # what was saved before it is not forgotten

    def test_inside_a_playlist(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [
            tube.video(f"Lesson {n}", progressive(f"lesson-{n}", size=1_000_000)) for n in range(3)
        ]
        cancel = Cancel()
        videos[1].media[0].hold(cancel, after=600_000)
        run = run_gui(tube.playlist("Course", videos).url, out, playlist=True, cancel=cancel)
        assert "cancel" in run.status.lower()
        assert not run.ok
        assert tube.names(run.finished) == ["lesson-0"]
        assert videos[2].id not in tube.extracted
