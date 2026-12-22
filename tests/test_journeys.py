"""Whole downloads, from pressing Download to the files on disk.

yt-dlp here is the real one; only YouTube is not (``tests/media.py``). The
tests say what a user would see and never how the app does it
(``tests/journeys.py``), so they hold across a refactor.

Each test of something that once went wrong has a control beside it: the same
journey without the trigger.
"""

import io
import pathlib
import shutil
import socket
import subprocess
import sys
import threading
import time
import wave
from collections.abc import Iterator

import pytest

from tests.helpers import SIGNED_IN, FakeBrowsers
from tests.journeys import (
    FRONT_ENDS,
    Cancel,
    FrontEnd,
    GuiRun,
    Run,
    open_window,
    run_cli,
    run_gui,
)
from tests.media import (
    AGE_CHECK,
    BOT_CHECK,
    PRIVATE,
    REMOVED,
    HarnessError,
    Tube,
    audio_only,
    hls,
    local_tube,
    needs_ffmpeg,
    probe,
    progressive,
    real_picture,
    real_sound,
    video_only,
)


@pytest.fixture
def out(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "videos"


@pytest.fixture(params=sorted(FRONT_ENDS))
def get(request: pytest.FixtureRequest) -> FrontEnd:
    """The window and the command, for what both must do alike."""
    return FRONT_ENDS[request.param]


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
            video_only("picture", real_picture(tmp_path)),
            audio_only("sound", real_sound(tmp_path, 440)),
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
    def test_both_are_saved_as_mp4(self, tube: Tube, out: pathlib.Path, get: FrontEnd) -> None:
        for name in ("first", "second"):
            run = get(tube.video("Intro", progressive(name)).url, out)
            assert run.ok, run.text
        assert tube.names(run.files) == ["first", "second"]

    @needs_ffmpeg
    def test_both_are_saved_as_mp3(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path, get: FrontEnd
    ) -> None:
        for pitch in (440, 880):
            video = tube.video("Intro", audio_only(str(pitch), real_sound(tmp_path, pitch)))
            run = get(video.url, out, format_preset="audio")
            assert run.ok, run.text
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

    def test_both_are_saved(self, tube: Tube, out: pathlib.Path, get: FrontEnd) -> None:
        url = self._url(tube)
        for preset in ("1080p", "720p"):
            run = get(url, out, format_preset=preset)
            assert run.ok, run.text
        assert tube.names(run.files) == ["large", "small"]

    def test_control_one_quality_twice_is_one_file(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        url = self._url(tube)
        for _ in range(2):
            run = get(url, out, format_preset="720p")
            assert run.ok, run.text
        assert tube.names(run.files) == ["small"]


class TestBestMp4:
    """H.264, for players that show nothing else, beside a "Best" in AV1."""

    @pytest.mark.parametrize("order", [("best", "mp4"), ("mp4", "best")])
    def test_both_are_saved_whichever_comes_first(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd, order: tuple[str, str]
    ) -> None:
        streams = (
            progressive("av1", height=1080, codec="av01.0.08M.08"),
            progressive("h264", height=1080),
        )
        video = tube.video("Intro", *streams)
        for preset in order:
            run = get(video.url, out, format_preset=preset)
            assert run.ok, run.text
            assert "already there" not in run.text.lower()
        assert tube.names(run.files) == ["av1", "h264"]
        assert sorted(run.files) == [
            f"Intro [{video.id}] 1080p H264.mp4",
            f"Intro [{video.id}] 1080p.mp4",
        ]

    def test_twice_is_one_file(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("h264"))
        run_gui(video.url, out, format_preset="mp4")
        run = run_gui(video.url, out, format_preset="mp4")
        assert run.status == "Already there \u2014 Intro"
        assert len(run.files) == 1


@needs_ffmpeg
class TestLiveStream:
    """Cancel is the only way to end a recording, so it must not lose it."""

    @staticmethod
    def _plays(out: pathlib.Path, run: Run, ending: str = " 360p live.mp4") -> None:
        (name,) = run.files
        assert name.endswith(ending)
        seconds, codecs = probe(out / name)
        assert seconds >= 5
        assert codecs == (["mp3"] if name.endswith(".mp3") else ["aac", "h264"])
        # In fragments Windows only plays it with the index that ffmpeg writes last.
        # ffmpeg 9 does not when the connection is lost: then it is made a plain MP4.
        assert b"moof" not in run.files[name] or b"mfra" in run.files[name]

    @pytest.mark.parametrize("preset", ["best", "mp4", "480p"])
    def test_stopping_it_keeps_it(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd, preset: str
    ) -> None:
        video, cancel = tube.live("Show"), Cancel()
        video.segments[9].hold(cancel)
        run = get(video.url, out, format_preset=preset, cancel=cancel)
        assert run.ok, run.text
        assert "Download complete" in run.text
        assert "The recording was stopped here" in run.text
        self._plays(out, run)

    def test_a_lost_connection_keeps_it(self, tube: Tube, out: pathlib.Path, get: FrontEnd) -> None:
        video = tube.live("Show")
        video.segments[9].hold(video.drop)
        run = get(video.url, out)
        assert run.ok, run.text
        assert "the connection to it was lost" in run.text
        self._plays(out, run)

    def test_as_an_mp3(self, tube: Tube, out: pathlib.Path, get: FrontEnd) -> None:
        # Making it one takes ffmpeg again, after the user has stopped it.
        video, cancel = tube.live("Show"), Cancel()
        video.segments[9].hold(cancel)
        run = get(video.url, out, format_preset="audio", cancel=cancel)
        assert run.ok, run.text
        self._plays(out, run, " live.mp3")

    def test_a_second_recording_has_its_own_name(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video = tube.live("Show")
        for _ in range(2):  # within the minute that yt-dlp puts into the title
            video.live_since.clear()
            cancel = Cancel()
            video.segments[9].hold(cancel)
            before = _contents(out)
            run = get(video.url, out, cancel=cancel)
            assert run.ok, run.text
            assert before.items() <= run.files.items()
        assert len(run.files) == 2

    @pytest.mark.parametrize("apart", [True, False])
    def test_vp9_can_be_shown_too(self, tube: Tube, out: pathlib.Path, apart: bool) -> None:
        # yt-dlp would put it into MPEG-TS, which no player recognises it in.
        video, cancel = tube.live("Show", codec="vp9", apart=apart), Cancel()
        video.segments[9].hold(cancel)
        run = run_gui(video.url, out, cancel=cancel)
        (name,) = run.files
        assert probe(out / name)[1] == ["aac", "vp9"]

    def test_the_window_says_what_it_is_doing(self, tube: Tube, out: pathlib.Path) -> None:
        video, cancel = tube.live("Show"), Cancel()
        said: list[str] = []
        video.segments[9].hold(cancel)
        run_gui(video.url, out, cancel=cancel, on_status=said.append)
        while_recording = said[said.index("Fetching info\u2026") + 1]
        assert "Recording a live stream" in while_recording
        assert "Cancel" in while_recording

    def test_what_comes_after_it_is_cancelled(self, tube: Tube, out: pathlib.Path) -> None:
        video, cancel = tube.live("Show"), Cancel()
        other = tube.video("Intro", progressive("first"))
        video.segments[9].hold(cancel)
        run = run_gui([video.url, other.url], out, cancel=cancel)
        assert run.status.startswith("Cancelled \u2014 saved 1")
        assert run.urls_left == [other.url]
        assert tube.extracted == [video.id]

    def test_cancelling_before_there_is_anything_leaves_nothing(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video, cancel = tube.live("Show"), Cancel()

        def cancel_without_an_answer() -> None:
            video.drop()
            cancel()

        video.media[0].hold(cancel_without_an_answer)
        run = get(video.url, out, cancel=cancel)
        assert not run.ok
        assert "Download cancelled." in run.text
        assert run.files == {}

    def test_in_a_playlist_it_is_left_out(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        lessons = [tube.video(name, progressive(name)) for name in ("first", "last")]
        videos = [lessons[0], tube.live("Show"), lessons[1]]
        run = get(tube.playlist("Course", videos).url, out, playlist=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first", "last"]
        assert "live streams are left out of a list" in run.text.lower()

    def test_retry_failed_does_not_start_it(self, tube: Tube, out: pathlib.Path) -> None:
        lesson = tube.video("Lesson", progressive("lesson"))
        lesson.media[0].status = 404
        listing = tube.playlist("Course", [lesson, tube.live("Show")])
        with open_window(listing.url, out, playlist=True) as window:
            assert window.download().can_retry
            lesson.media[0].status = 200
            tube.extracted.clear()
            run = window.retry()
        assert run.ok, run.text
        assert tube.extracted == [lesson.id]


def _contents(folder: pathlib.Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.glob("*")}


class TestSegmentedStream:
    """HLS, where yt-dlp skips a segment it cannot get and carries on."""

    def test_a_refused_segment_is_a_failure(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video = tube.video("Stream", hls("whole", segments=12))
        video.segments[5].status = 403
        run = get(video.url, out)
        assert tube.names(run.finished) == []
        assert not run.ok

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

    def test_it_is_not_searched_unless_asked_to(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        get(self._url(tube), out)
        assert len(tube.extracted) <= 1

    def test_the_window_asks_and_no_leaves_the_link(self, tube: Tube, out: pathlib.Path) -> None:
        url = self._url(tube)
        other = tube.video("Intro", progressive("first"))
        run = run_gui([url, other.url], out, answer=False)
        assert len(run.questions) == 1
        assert url in run.questions[0]
        assert other.url not in run.questions[0]
        assert tube.names(run.files) == ["first"]
        assert run.urls_left == [url]

    def test_no_to_the_only_link_downloads_nothing(self, tube: Tube, out: pathlib.Path) -> None:
        url = self._url(tube)
        run = run_gui(url, out, answer=False)
        assert run.state == "idle"
        assert run.history == []
        assert run.urls_left == [url]
        assert tube.requests == []

    def test_the_window_asks_and_yes_downloads_it(self, tube: Tube, out: pathlib.Path) -> None:
        run = run_gui(self._url(tube), out, answer=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["clip-0", "clip-1", "clip-2", "clip-3"]
        assert run.urls_left == []

    def test_the_window_does_not_ask_twice(self, tube: Tube, out: pathlib.Path) -> None:
        # When it failed and is run again.
        url = self._url(tube)
        listings, tube.listings = tube.listings, {}
        with open_window(url, out, answer=True) as window:
            assert window.download().can_retry
            tube.listings = listings
            run = window.retry()
        assert run.ok, run.text
        assert run.questions == []

    @pytest.mark.parametrize("answer", [False, True])
    def test_a_channel_is_a_question_with_the_option_on_too(
        self, tube: Tube, out: pathlib.Path, answer: bool
    ) -> None:
        # It may be on from last time, and a channel has thousands of videos.
        channel = self._url(tube)
        lesson = tube.video("Lesson", progressive("lesson"))
        course = tube.playlist("Course", [lesson])
        run = run_gui([channel, course.url], out, playlist=True, answer=answer)
        assert len(run.questions) == 1
        assert channel in run.questions[0]
        assert course.url not in run.questions[0]
        assert len(run.files) == (5 if answer else 1)
        assert run.urls_left == ([] if answer else [channel])

    def test_a_playlist_is_none_with_the_option_on(self, tube: Tube, out: pathlib.Path) -> None:
        course = tube.playlist("Course", [tube.video("Lesson", progressive("lesson"))])
        run = run_gui(course.url, out, playlist=True)
        assert run.questions == []
        assert run.ok, run.text

    def test_the_command_names_the_option(self, tube: Tube, out: pathlib.Path) -> None:
        run = run_cli([self._url(tube)], out)
        assert run.exit_code == 1
        assert "--playlist" in run.text
        assert tube.requests == []

    def test_a_video_opened_from_a_playlist_is_no_question(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"lesson-{n}")) for n in range(2)]
        listing = tube.playlist("Course", videos)
        run = run_gui(f"{videos[1].url}&list={listing.id}", out)
        assert run.questions == []
        assert tube.names(run.files) == ["lesson-1"]

    def test_control_the_playlist_option_downloads_it(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        run = get(self._url(tube), out, playlist=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["clip-0", "clip-1", "clip-2", "clip-3"]


@pytest.fixture(scope="module")
def mix_run(tmp_path_factory: pytest.TempPathFactory) -> Iterator[GuiRun]:
    """A Mix downloaded once for both tests below, as 200 videos take a while."""
    with local_tube() as tube:
        mix = tube.mix("My Mix", lambda n: tube.video(f"Song {n}", progressive(f"{n}", size=64)))
        yield run_gui(mix.url, tmp_path_factory.mktemp("mix"), playlist=True)


class TestLongList:
    def test_a_playlist_of_205_is_downloaded_in_full(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"{n}", size=64)) for n in range(205)]
        run = run_gui(tube.playlist("Course", videos).url, out, playlist=True)
        assert run.ok, run.text
        assert len(run.files) == 205
        assert tube.names(run.files) == sorted(str(n) for n in range(205))

    def test_control_an_endless_mix_stops_at_200(self, mix_run: GuiRun) -> None:
        assert mix_run.ok, mix_run.text
        assert len(mix_run.files) == 200

    def test_the_user_is_told_that_a_mix_was_cut(self, mix_run: GuiRun) -> None:
        assert "first 200" in mix_run.text


# ---------------------------------------------------------------------------
# H3, H7: what the user is told
# ---------------------------------------------------------------------------


class TestSubtitles:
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

    def test_a_retry_gets_them_for_a_video_that_is_there(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        video = tube.video("Intro", progressive("first"), subtitles={"en": "english"})
        video.subtitles["en"].status = 429
        run_gui(video.url, out, subtitles=True)
        video.subtitles["en"].status = 200
        run = run_gui(video.url, out, subtitles=True)
        assert tube.names(run.files) == ["english", "first"]
        assert tube.requests.count(video.media[0].path) == 1

    def test_the_ones_that_are_there_are_not_lost(self, tube: Tube, out: pathlib.Path) -> None:
        # yt-dlp deletes them before it asks for new ones.
        video = tube.video("Intro", progressive("first"), subtitles={"en": "english"})
        run_gui(video.url, out, subtitles=True)
        video.subtitles["en"].status = 429
        run = run_gui(video.url, out, subtitles=True)
        assert tube.names(run.files) == ["english", "first"]

    def test_regional_ones_are_saved_too(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        languages = {"en-US": "american", "en-GB": "british", "ar-EG": "egyptian", "fr": "french"}
        video = tube.video("Intro", progressive("first"), subtitles=languages)
        run = get(video.url, out, subtitles=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["american", "british", "egyptian", "first"]
        assert "no english" not in run.text.lower()

    def test_a_language_there_is_none_in_is_named(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video = tube.video("Intro", progressive("first"), subtitles={"en-US": "american"})
        run = get(video.url, out, subtitles=True)
        assert run.ok, run.text
        assert "There are no Arabic subtitles" in run.text

    def test_control_they_are_saved_beside_the_video(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        video = tube.video("Intro", progressive("first"), subtitles={"en": "english"})
        run = get(video.url, out, subtitles=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["english", "first"]


class TestSponsorBlock:
    def test_the_video_is_saved_when_it_is_down(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"))
        tube.sponsors(video, (10, 20)).status = 500
        run = run_gui(video.url, out, sponsorblock=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first"]
        assert "sponsor segments were not removed" in run.status

    def test_the_video_is_saved_when_its_answer_is_no_json(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        video = tube.video("Intro", progressive("first"))
        tube.sponsors(video).body = b"<html>down for maintenance</html>"
        run = run_gui(video.url, out, sponsorblock=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first"]
        assert "sponsor segments were not removed" in run.status

    def test_the_video_is_saved_when_it_cannot_be_cut(self, tube: Tube, out: pathlib.Path) -> None:
        # Random bytes are no video to ffprobe.
        video = tube.video("Intro", progressive("first"))
        tube.sponsors(video, (10, 20))
        run = run_gui(video.url, out, sponsorblock=True)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first"]
        assert "sponsor segments were not removed" in run.status

    @needs_ffmpeg
    def test_control_the_segment_is_cut_out(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        video = tube.video(
            "Intro",
            video_only("picture", real_picture(tmp_path, seconds=8)),
            audio_only("sound", real_sound(tmp_path, 440, seconds=8)),
        )
        tube.sponsors(video, (2, 6))
        run = run_gui(video.url, out, sponsorblock=True)
        assert run.ok, run.text
        assert "not removed" not in run.status
        assert len(run.files) == 1
        assert _seconds(out / next(iter(run.files))) == pytest.approx(4, abs=1)

    @needs_ffmpeg
    def test_a_video_that_was_there_is_left_alone(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path
    ) -> None:
        video = tube.video(
            "Intro",
            video_only("picture", real_picture(tmp_path, seconds=8)),
            audio_only("sound", real_sound(tmp_path, 440, seconds=8)),
        )
        tube.sponsors(video, (2, 6))
        whole = run_gui(video.url, out).files
        run = run_gui(video.url, out, sponsorblock=True)
        assert run.ok, run.text
        assert run.files == whole
        assert "new downloads" in run.status


def _seconds(video: pathlib.Path) -> float:
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    command = [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"]
    result = subprocess.run([*command, str(video)], check=True, capture_output=True, text=True)
    return float(result.stdout)


class TestStatusLine:
    def test_it_gives_the_reason_for_a_failure(self, tube: Tube, out: pathlib.Path) -> None:
        run = run_gui(tube.video("Secret", unavailable=PRIVATE).url, out)
        assert run.state == "error"
        assert "private" in run.status.lower()

    def test_it_counts_the_rest(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [
            tube.video("One", progressive("first")),
            tube.video("Two", unavailable=REMOVED),
            tube.video("Three", progressive("third")),
        ]
        videos[2].media[0].status = 403
        run = run_gui(tube.playlist("Course", videos).url, out, playlist=True)
        assert run.status.startswith("Saved 1 \u00b7 unavailable 1 \u00b7 failed 1")
        assert run.state == "error"

    def test_a_deleted_video_alone_is_no_failure(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [
            tube.video("One", progressive("first")),
            tube.video("Two", unavailable=REMOVED),
        ]
        url = tube.playlist("Course", videos).url
        run = run_gui(url, out, playlist=True)
        assert run.ok, run.text
        assert run.status == "Saved 1 \u00b7 unavailable 1"
        assert (run.urls_left, run.can_retry) == ([], False)
        assert run_cli([url, "--playlist"], out).exit_code == 0

    def test_it_tells_what_was_there_already(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"))
        run_gui(video.url, out)
        run = run_gui(video.url, out)
        assert run.ok, run.text
        assert run.status == "Already there \u2014 Intro"

    def test_a_folder_that_cannot_be_made(self, tube: Tube, tmp_path: pathlib.Path) -> None:
        in_the_way = tmp_path / "file"
        in_the_way.touch()
        urls = [tube.video(name, progressive(name)).url for name in ("One", "Two")]
        with open_window(urls, in_the_way / "videos") as window:
            run = window.download()
            assert run.state == "error"
            assert "Failed 2" in run.status
            assert "Cannot create folder" in run.status
            window.set_folder(tmp_path / "elsewhere")
            assert window.retry().ok

    def test_control_it_names_the_video_that_was_saved(self, tube: Tube, out: pathlib.Path) -> None:
        run = run_gui(tube.video("Intro", progressive("first")).url, out)
        assert run.state == "success"
        assert "Intro" in run.status


class TestRetryFailed:
    def test_it_runs_only_what_failed(self, tube: Tube, out: pathlib.Path) -> None:
        good = tube.video("One", progressive("first"))
        bad = tube.video("Two", progressive("second"))
        bad.media[0].status = 403
        with open_window([good.url, bad.url], out) as window:
            run = window.download()
            assert run.state == "error"
            assert run.can_retry
            assert run.urls_left == [bad.url]
            bad.media[0].status = 200
            run = window.retry()
        assert run.ok, run.text
        assert not run.can_retry
        assert run.urls_left == []
        assert tube.names(run.files) == ["first", "second"]
        # The 403 makes the app look the video up twice the first time.
        assert tube.extracted == [good.id, bad.id, bad.id, bad.id]

    def test_of_a_playlist_it_runs_the_videos_that_failed(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"lesson-{n}")) for n in range(4)]
        for broken in (videos[1], videos[3]):
            broken.media[0].status = 403
        listing = tube.playlist("Course", videos)
        with open_window(listing.url, out, playlist=True) as window:
            assert window.download().urls_left == [listing.url]
            videos[1].media[0].status = 200
            run = window.retry()
            # One is still missing, so the playlist is not done.
            assert run.urls_left == [listing.url]
            assert run.can_retry
            videos[3].media[0].status = 200
            run = window.retry()
        assert run.ok, run.text
        assert run.urls_left == []
        assert len(run.files) == 4
        assert not {videos[0].id, videos[2].id} & set(tube.extracted[6:])

    def test_a_playlist_that_was_cancelled_stays_to_be_finished(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"lesson-{n}")) for n in range(3)]
        videos[0].media[0].status = 403
        listing, cancel = tube.playlist("Course", videos), Cancel()
        videos[1].page.hold(cancel)
        with open_window(listing.url, out, playlist=True) as window:
            assert window.download(cancel=cancel).can_retry
            videos[0].media[0].status = 200
            run = window.retry()
        assert tube.names(run.files) == ["lesson-0"]
        assert run.urls_left == [listing.url]

    def test_a_retry_that_was_cancelled_can_be_repeated(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"lesson-{n}")) for n in range(3)]
        for broken in videos[:2]:
            broken.media[0].status = 403
        with open_window(tube.playlist("Course", videos).url, out, playlist=True) as window:
            window.download()
            for broken in videos[:2]:
                broken.media[0].status = 200
            cancel = Cancel()
            videos[0].page.hold(cancel)
            assert window.retry(cancel=cancel).can_retry
            run = window.retry()
        assert run.ok, run.text
        assert run.urls_left == []
        assert len(run.files) == 3

    def test_a_playlist_that_could_not_be_read_is_run_as_one(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"lesson-{n}")) for n in range(2)]
        listing = tube.playlist("Course", videos)
        with open_window(listing.url, out, playlist=True) as window:
            with monkeypatch.context() as patch:
                patch.setattr(tube, "listings", {})
                assert window.download().can_retry
            assert len(window.retry().files) == 2

    def test_a_link_that_leads_to_another_stays_a_playlist(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # yt-dlp turns this into youtube.com/watch?v=...&list=..., and that is
        # the address the failure is about.
        videos = [tube.video(f"Lesson {n}", progressive(f"lesson-{n}")) for n in range(3)]
        listing = tube.playlist("Course", videos)
        link = f"https://youtu.be/{videos[0].id}?list={listing.id}"
        with open_window(link, out, playlist=True) as window:
            with monkeypatch.context() as patch:
                patch.setattr(tube, "listings", {})
                assert window.download().can_retry
            run = window.retry()
        assert run.ok, run.text
        assert len(run.files) == 3
        assert run.urls_left == []

    def test_a_playlist_that_breaks_off_is_not_complete(
        self, tube: Tube, out: pathlib.Path
    ) -> None:
        videos = [tube.video(f"Lesson {n}", progressive(f"lesson-{n}")) for n in range(4)]
        listing = tube.playlist("Course", videos)
        listing.breaks_off_after = 2
        with open_window(listing.url, out, playlist=True) as window:
            run = window.download()
            assert run.state == "error"
            assert "stopped listing" in run.status
            assert run.urls_left == [listing.url]
            listing.breaks_off_after = None
            run = window.retry()
        assert run.ok, run.text
        assert run.status == "Saved 2 \u00b7 already there 2"
        assert run.urls_left == []


# On Windows, Chrome and the browsers made from it let no other program read theirs.
_WHERE_TO_SIGN_IN = (
    "sign in to YouTube in Firefox, close it"
    if sys.platform == "win32"
    else "sign in to YouTube in your browser, close it"
)


class TestSignIn:
    """Videos that YouTube shows only to someone it knows."""

    @pytest.fixture(autouse=True)
    def _signed_in(self, browsers: FakeBrowsers, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("download._find_deno", lambda: "/fake/deno")
        browsers.cookies = {"firefox": SIGNED_IN}

    def test_the_window_asks_once_and_yes_retries_what_failed(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        videos = [
            tube.video("One", progressive("first")),
            tube.video("Two", progressive("second"), sign_in=AGE_CHECK),
            tube.video("Three", progressive("third"), sign_in=BOT_CHECK),
        ]
        with open_window([video.url for video in videos], out, answer=True) as window:
            run = window.download()
            assert run.ok, run.text
            assert len(run.questions) == 1
            assert "ban" in run.questions[0]
            assert _WHERE_TO_SIGN_IN in run.questions[0]
            assert run.urls_left == []
            assert tube.names(run.files) == ["first", "second", "third"]
            # Only what had failed was tried again, with one look at the browser.
            assert tube.extracted == [video.id for video in (*videos, *videos[1:])]
            assert browsers.opened == ["firefox"]
            assert window.settings()["use_cookies"] is True

    def test_no_leaves_everything_as_it_is(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        video = tube.video("Intro", progressive("first"), sign_in=AGE_CHECK)
        with open_window(video.url, out, answer=False) as window:
            run = window.download()
            assert len(run.questions) == 1
            assert run.state == "error"
            assert "sign in" in run.status
            assert run.can_retry
            assert run.urls_left == [video.url]
            assert browsers.opened == []
            assert window.settings()["use_cookies"] is False

    def test_there_is_no_question_when_it_would_not_help(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        private = tube.video("Secret", unavailable=PRIVATE)
        assert run_gui(private.url, out, answer=True).questions == []
        browsers.cookies = {}
        adult = tube.video("Intro", progressive("first"), sign_in=AGE_CHECK)
        run = run_gui(adult.url, out, answer=True, use_cookies=True)
        assert run.questions == []
        assert run.state == "error"
        assert "No YouTube sign-in was found" in run.status
        assert "sign in to YouTube in Firefox, close Firefox, then retry" in run.status
        assert "Check" not in run.status  # there is nothing to check

    def test_a_search_that_finds_nothing_is_not_repeated(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        browsers.cookies = {}
        videos = [tube.video(f"Clip {n}", progressive(f"clip-{n}")) for n in range(2)]
        with open_window(videos[0].url, out, use_cookies=True) as window:
            run = window.download()
            assert run.ok, run.text
            assert "is off again" in run.status
            assert window.settings()["use_cookies"] is False
            browsers.opened.clear()
            window.type(videos[1].url)
            assert window.download().ok
            assert browsers.opened == []

    def test_a_cancelled_search_leaves_the_option_on(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        browsers.cookies, cancel = {}, Cancel()
        browsers.on_open = lambda name: cancel() if name == "chrome" else None
        video = tube.video("Intro", progressive("first"))
        with open_window(video.url, out, use_cookies=True) as window:
            run = window.download(cancel=cancel)
            assert run.status == "Download cancelled."
            assert browsers.opened == ["firefox", "chrome"]  # and no further
            assert window.settings()["use_cookies"] is True
        assert tube.requests == []

    def test_a_sign_in_that_is_not_enough_is_named(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd, browsers: FakeBrowsers
    ) -> None:
        browsers.cookies = {"edge": SIGNED_IN}
        refused = tube.video("Intro", unavailable=AGE_CHECK)
        run = get(refused.url, out, use_cookies=True)
        assert not run.ok
        assert "the sign-in from Edge" in run.text

    def test_nor_after_a_cancel(self, tube: Tube, out: pathlib.Path) -> None:
        adult = tube.video("One", progressive("first"), sign_in=AGE_CHECK)
        other, cancel = tube.video("Two", progressive("second")), Cancel()
        other.page.hold(cancel)
        run = run_gui([adult.url, other.url], out, answer=True, cancel=cancel)
        assert run.questions == []

    def test_one_look_at_the_browser_for_a_whole_queue(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        videos = [
            tube.video(f"Clip {n}", progressive(f"clip-{n}"), sign_in=BOT_CHECK) for n in range(3)
        ]
        with open_window([video.url for video in videos], out, use_cookies=True) as window:
            run = window.download()
            assert run.ok, run.text
            assert browsers.opened == ["firefox"]
            # The next batch looks again: the user may have signed out.
            window.type(videos[0].url)
            window.download()
            assert browsers.opened == ["firefox", "firefox"]

    def test_a_sign_in_that_cannot_be_read_stops_nothing(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd, browsers: FakeBrowsers
    ) -> None:
        browsers.cookies = {"firefox": PermissionError(13, "in use")}
        run = get(tube.video("Intro", progressive("first")).url, out, use_cookies=True)
        assert run.ok, run.text
        assert "Firefox" in run.text

    def test_the_hint_says_where_to_sign_in_first(
        self, tube: Tube, out: pathlib.Path, get: FrontEnd
    ) -> None:
        run = get(tube.video("Intro", sign_in=AGE_CHECK).url, out)
        assert f"{_WHERE_TO_SIGN_IN}, turn on" in run.text.replace("Sign in", "sign in")

    def test_the_command_names_its_option(
        self, tube: Tube, out: pathlib.Path, browsers: FakeBrowsers
    ) -> None:
        video = tube.video("Intro", progressive("first"), sign_in=BOT_CHECK)
        run = run_cli([video.url], out)
        assert run.exit_code == 1
        assert "--use-cookies" in run.text
        assert browsers.opened == []
        assert run_cli([video.url, "--use-cookies"], out).ok


class TestSaveFolder:
    def test_a_variable_in_it_is_expanded(
        self, tube: Tube, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("YT_TEST_FOLDER", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        typed = pathlib.Path("$YT_TEST_FOLDER", "videos")
        with open_window(tube.video("Intro", progressive("first")).url, typed) as window:
            run = window.download()
            assert run.ok, run.text
            assert run.history[0]["path"] == str(tmp_path / "videos")
            assert [path.name for path in tmp_path.iterdir()] == ["videos"]
            # And that is what the button opens, whatever is typed meanwhile.
            window.set_folder(tmp_path / "elsewhere")
            assert window.folder_opened() == str(tmp_path / "videos")


class TestUrlBox:
    def test_what_is_typed_during_a_download_stays(self, tube: Tube, out: pathlib.Path) -> None:
        first = tube.video("One", progressive("first"))
        later = tube.video("Two", progressive("second"))
        with open_window(first.url, out) as window:
            run = window.download(on_history=lambda: window.type(later.url))
            assert run.ok, run.text
            assert run.urls_left == [later.url]

    def test_after_a_cancel_only_the_rest_is_left(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [tube.video(f"Clip {n}", progressive(f"clip-{n}")) for n in range(3)]
        cancel = Cancel()
        videos[1].page.hold(cancel)
        run = run_gui([video.url for video in videos], out, cancel=cancel)
        assert run.urls_left == [videos[1].url, videos[2].url]
        assert not run.can_retry  # Download does the same

    @pytest.mark.parametrize(
        "text",
        [
            "\u0634\u0627\u0647\u062f {}",
            "({})",
            "\u200f{}",
            "\u0634\u0627\u0647\u062f:\n{}\u060c",
            "look: {}!",
        ],
    )
    def test_words_around_a_link_do_not_matter(
        self, tube: Tube, out: pathlib.Path, text: str
    ) -> None:
        video = tube.video("Intro", progressive("first"))
        run = run_gui(text.format(video.url), out)
        assert run.ok, run.text
        assert tube.names(run.files) == ["first"]
        assert video.url not in "\n".join(run.urls_left)

    @pytest.mark.parametrize(
        "other", ["https://vimeo.com/123", "www.example.com/x", "youtube.com/watch?v=x"]
    )
    def test_a_link_to_somewhere_else_is_named(
        self, tube: Tube, out: pathlib.Path, other: str
    ) -> None:
        video = tube.video("Intro", progressive("first"))
        with open_window([f"look {video.url}", other], out) as window:
            assert window.refused_by_download() == [other]
        assert tube.requests == []

    def test_words_alone_are_named(self, tube: Tube, out: pathlib.Path) -> None:
        with open_window("funny cats", out) as window:
            assert window.refused_by_download() == ["funny", "cats"]

    def test_two_links_on_one_line(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [tube.video(f"Clip {n}", progressive(f"clip-{n}")) for n in range(3)]
        videos[1].media[0].status = 403
        one, two, three = (video.url for video in videos)
        run = run_gui([f"{one} {two}{three}", one], out)
        assert tube.names(run.files) == ["clip-0", "clip-2"]
        # One is typed twice and looked up once. Two is, after its 403.
        assert tube.extracted == [videos[n].id for n in (0, 1, 1, 2)]
        assert run.urls_left == [two]


class TestHistory:
    def test_it_keeps_the_link(self, tube: Tube, out: pathlib.Path) -> None:
        videos = [
            tube.video("One", progressive("first")),
            tube.video("Two", unavailable=REMOVED),
        ]
        listing = tube.playlist("Course", videos)
        history = run_gui([videos[0].url, listing.url], out, playlist=True).history
        assert [(entry["status"], entry["url"]) for entry in history] == [
            ("success", videos[0].url),
            # The video that is missing, with its reason, and then the list.
            ("error", videos[1].url),
            ("success", listing.url),
        ]
        assert history[0]["title"] == "One"
        assert "removed by the uploader" in history[1]["title"]
        assert history[2]["title"] == "Course: Already there 1 \u00b7 unavailable 1"


class TestTheWordCancelled:
    """It used to end the queue when it stood in an error message."""

    def test_in_an_error_it_does_not_stop_the_queue(self, tube: Tube, out: pathlib.Path) -> None:
        bad = tube.video("One", unavailable="This event was Cancelled by the organiser")
        good = tube.video("Two", progressive("second"))
        run = run_gui([bad.url, good.url], out)
        assert tube.names(run.files) == ["second"]
        assert run.state == "error"
        assert run.status.startswith("Saved 1 \u00b7 failed 1")

    def test_nor_is_such_an_error_a_cancel(self, tube: Tube, out: pathlib.Path) -> None:
        bad = tube.video("One", unavailable="This event was Cancelled by the organiser")
        run = run_gui(bad.url, out)
        assert run.state == "error"
        assert "by the organiser" in run.status


class TestTheCommand:
    def test_a_failure_is_exit_code_1_and_no_traceback(self, tube: Tube, out: pathlib.Path) -> None:
        video = tube.video("Intro", progressive("first"))
        video.media[0].status = 403
        run = run_cli([video.url], out)
        assert run.exit_code == 1
        assert "403" in run.text
        assert "Traceback" not in run.text

    def test_nor_for_an_error_yt_dlp_did_not_expect(
        self, tube: Tube, out: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def crash(*_args: object) -> None:
            raise RuntimeError("yt-dlp has a bug")

        monkeypatch.setattr("tests.media.YoutubeIE._real_extract", crash)
        run = run_cli([tube.video("Intro", progressive("first")).url], out)
        assert run.exit_code == 1
        assert "yt-dlp has a bug" in run.text
        assert "Traceback" not in run.text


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

    @needs_ffmpeg
    @pytest.mark.parametrize("step", ["Merger", "ExtractAudio"])
    def test_as_ffmpeg_starts(
        self, tube: Tube, tmp_path: pathlib.Path, out: pathlib.Path, step: str
    ) -> None:
        video = tube.video(
            "Intro",
            video_only("picture", real_picture(tmp_path)),
            audio_only("sound", real_sound(tmp_path, 440)),
        )
        preset, cancel = "best" if step == "Merger" else "audio", Cancel()
        run = run_gui(
            video.url,
            out,
            format_preset=preset,
            cancel=cancel,
            on_status=lambda text: cancel() if f"Post-processing: {step}" in text else None,
        )
        assert run.status == "Download cancelled."
        assert run.state == "idle"
        assert not any(name.endswith((".mp3", "360p.mp4", ".temp.mp4")) for name in run.files)
        run = run_gui(video.url, out, format_preset=preset)
        assert run.ok, run.text
        assert len(run.files) == 1

    @needs_ffmpeg
    def test_while_ffmpeg_works(self, tube: Tube, out: pathlib.Path) -> None:
        # Half an hour of silence, which takes ffmpeg some seconds.
        sound = io.BytesIO()
        with wave.open(sound, "wb") as file:
            file.setnchannels(1)
            file.setsampwidth(2)
            file.setframerate(8000)
            file.writeframes(bytes(2 * 8000 * 1800))
        video = tube.video("Song", audio_only("sound", sound.getvalue()))
        cancel = Cancel()
        waiting: list[threading.Thread] = []

        def cancel_once_it_writes() -> None:
            deadline = time.monotonic() + 20
            while not any(path.stat().st_size for path in out.glob("*.mp3")):
                if time.monotonic() > deadline:
                    return  # the run then complains that nobody cancelled
                time.sleep(0.01)
            cancel()

        def on_status(text: str) -> None:
            if "ExtractAudio" in text and not waiting:
                waiting.append(threading.Thread(target=cancel_once_it_writes))
                waiting[0].start()

        run = run_gui(video.url, out, format_preset="audio", cancel=cancel, on_status=on_status)
        waiting[0].join()
        assert run.status == "Download cancelled."
        assert not any(name.endswith(".mp3") for name in run.files)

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
