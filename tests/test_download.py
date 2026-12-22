"""Tests for download.py — links, format presets, option building, the command."""

# pyright: reportPrivateUsage=false
# Tests intentionally exercise module-private helpers (e.g. _has_bundled_ejs,
# _default_remote_components) to lock in behaviour.

import io
import os
import sys
import threading
from typing import Any

import pytest
import yt_dlp
from yt_dlp import cookies as browser_cookies
from yt_dlp.utils import DownloadError

import download
import engine
from engine import DownloadOptions, ItemResult, ItemStatus, UrlReport
from tests.helpers import SIGNED_IN, FakeBrowsers

# Before any fixture puts something else in its place.
REAL_EXTRACT = browser_cookies.extract_cookies_from_browser


class TestIsValidUrl:
    """is_valid_url() accepts YouTube URLs and rejects everything else."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtube.com/watch?v=abc123",
            "https://m.youtube.com/watch?v=abc123",
            "https://music.youtube.com/watch?v=abc123",
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/abc123",
            "https://www.youtube.com/embed/abc123",
            "https://www.youtube.com/live/abc123",
            "https://www.youtube.com/playlist?list=PLabc",
            "https://www.youtube.com/clip/abc123",
            "https://www.youtube.com/@channelname",
            "https://www.youtube.com/@%D9%82%D9%86%D8%A7%D8%A9",
            "https://www.youtube.com/@\u0642\u0646\u0627\u0629/videos",
            "https://www.youtube.com/channel/UCabc",
            "https://www.youtube.com/c/channelname",
            "https://www.youtube.com/user/username",
            "http://www.youtube.com/watch?v=abc",
        ],
    )
    def test_accepts_youtube_urls(self, url: str) -> None:
        assert download.is_valid_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "not a url",
            "ftp://youtube.com/watch?v=abc",
            "https://vimeo.com/12345",
            "https://www.youtube.com/@",
            "https://www.youtube.com/@/videos",
            "https://example.com",
            "javascript:alert(1)",
            "file:///etc/passwd",
        ],
    )
    def test_rejects_non_youtube_urls(self, url: str) -> None:
        assert download.is_valid_url(url) is False


class TestIsPlaylistUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.youtube.com/playlist?list=PLabc",
            "https://www.youtube.com/watch?list=PLabc",
            "https://music.youtube.com/playlist?list=OLAK5uy_abc",
            "https://www.youtube.com/embed/videoseries?list=PLabc",
            "https://www.youtube.com/@handle",
            "https://www.youtube.com/@handle/",
            "https://www.youtube.com/@handle/shorts",
            "https://www.youtube.com/@%D9%82%D9%86%D8%A7%D8%A9",
            "https://www.youtube.com/@\u0642\u0646\u0627\u0629/videos",
            "https://www.youtube.com/@handle/videos?view=0",
            "https://www.youtube.com/channel/UCabc",
            "https://www.youtube.com/c/name/streams",
            "https://www.youtube.com/user/name",
        ],
    )
    def test_playlists_and_channels(self, url: str) -> None:
        assert download.is_playlist_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.youtube.com/watch?v=abc",
            # Opened from a playlist, but it names one video.
            "https://www.youtube.com/watch?v=abc&list=PLabc&index=3",
            "https://www.youtube.com/watch?v=abc&list=RDabc",
            "https://youtu.be/abc?list=PLabc",
            "https://www.youtube.com/shorts/abc",
            "https://www.youtube.com/live/abc",
            "https://www.youtube.com/embed/abc",
            "https://www.youtube.com/clip/abc",
            # These lead to the one video that is live.
            "https://www.youtube.com/@handle/live",
            "https://www.youtube.com/channel/UCabc/live/",
            "https://www.youtube.com/playlist",
        ],
    )
    def test_single_videos(self, url: str) -> None:
        assert download.is_playlist_url(url) is False


class TestIsChannelUrl:
    @pytest.mark.parametrize(
        ("url", "channel"),
        [
            ("https://www.youtube.com/@handle", True),
            ("https://www.youtube.com/channel/UCabc/videos", True),
            ("https://www.youtube.com/c/name", True),
            ("https://www.youtube.com/user/name/", True),
            ("https://www.youtube.com/@handle/live", False),
            ("https://www.youtube.com/playlist?list=PLabc", False),
            ("https://www.youtube.com/watch?v=abc", False),
        ],
    )
    def test_by_the_path(self, url: str, channel: bool) -> None:
        assert download.is_channel_url(url) is channel


class TestIsMixUrl:
    @pytest.mark.parametrize(
        ("url", "mix"),
        [
            ("https://www.youtube.com/watch?v=abc&list=RDabc", True),
            ("https://www.youtube.com/watch?v=abc&list=RDMM&start_radio=1", True),
            ("https://www.youtube.com/playlist?list=RDCLAK5uy_abc", True),
            ("https://www.youtube.com/playlist?list=PLRDabc", False),
            ("https://www.youtube.com/watch?v=RDabc", False),
            ("https://www.youtube.com/@RDhandle", False),
        ],
    )
    def test_by_the_list_id(self, url: str, mix: bool) -> None:
        assert download.is_mix_url(url) is mix


class TestFormatPresets:
    """What the presets are called. What they choose is in TestWhatIsChosen."""

    def test_has_expected_keys(self) -> None:
        expected = {"best", "mp4", "1080p", "720p", "480p", "audio"}
        assert set(download.FORMAT_PRESETS.keys()) == expected

    def test_values_are_strings(self) -> None:
        for v in download.FORMAT_PRESETS.values():
            assert isinstance(v, str)
            assert len(v) > 0


def _picture(
    name: str, codec: str, size: str, *, segmented: bool = False, **fields: Any
) -> dict[str, Any]:
    """One of YouTube's pictures without sound, as yt-dlp describes it."""
    width, height = (int(side) for side in size.split("x"))
    return {
        "format_id": name,
        "url": f"https://media.example/{name}",
        # YouTube's segmented formats are all called mp4, whatever is in them.
        "ext": "mp4" if segmented or not codec.startswith("vp9") else "webm",
        "protocol": "m3u8_native" if segmented else "https",
        "width": width,
        "height": height,
        "fps": 60,
        "vcodec": codec,
        "acodec": "none",
        "dynamic_range": "SDR",
        "quality": {2160: 11, 1080: 9, 720: 8, 480: 7, 360: 6}[min(width, height)],
        "source_preference": -1,
        **({} if segmented else {"language_preference": -1}),
        **fields,
    }


def _sound(name: str, codec: str = "mp4a.40.2", **fields: Any) -> dict[str, Any]:
    return {
        "format_id": name,
        "url": f"https://media.example/{name}",
        "ext": "webm" if codec == "opus" else "m4a",
        "protocol": "https",
        "vcodec": "none",
        "acodec": codec,
        "audio_channels": 2,
        "quality": 3,
        "source_preference": -1,
        "language_preference": -1,
        "tbr": 133 if codec == "opus" else 129,
        **fields,
    }


# Shortened from what YouTube offered in December 2026, sorted as it sorts them.
_SOUNDS = [
    _sound("139", tbr=49, quality=2),
    _sound("140-drc", quality=2.5),
    _sound("140"),
    _sound("251", "opus"),
]
_UP_TO_1080 = [
    _picture("134", "avc1.4D401E", "640x360"),
    _picture("243", "vp9", "640x360"),
    _picture("135", "avc1.4D401F", "854x480"),
    _picture("606", "vp09.00.30.08", "854x480", segmented=True),
    _picture("244", "vp9", "854x480"),
    _picture("298", "avc1.4D4020", "1280x720"),
    _picture("612", "vp09.00.40.08", "1280x720", segmented=True),
    _picture("302", "vp9", "1280x720"),
    _picture("312", "avc1.64002A", "1920x1080", segmented=True),
    _picture("299", "avc1.64002A", "1920x1080"),
    _picture("617", "vp09.00.41.08", "1920x1080", segmented=True),
    _picture("303", "vp9", "1920x1080"),
    _picture("616", "vp09.00.40.08", "1920x1080", segmented=True, source_preference=99),
]
_VP9_4K = [
    _picture("628", "vp09.00.51.08", "3840x2160", segmented=True),
    _picture("315", "vp9", "3840x2160"),
]
_HDR: dict[str, Any] = {"dynamic_range": "HDR10"}


class TestWhatIsChosen:
    """yt-dlp's own selection, with the app's options, on YouTube's formats."""

    @staticmethod
    def _choose(formats: list[dict[str, Any]], **options: Any) -> tuple[str, str]:
        """(the formats that would be downloaded, the ending of the file)"""
        video = {
            "id": "dQw4w9WgXcQ",
            "title": "Intro",
            "extractor": "youtube",
            "extractor_key": "Youtube",
            "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "formats": [dict(fmt) for fmt in formats],  # yt-dlp edits them
            # From the YouTube extractor; yt-dlp puts it after the app's order.
            "_format_sort_fields": (
                *("quality", "res", "fps", "hdr:12", "source"),
                *("vcodec", "channels", "acodec", "lang", "proto"),
            ),
        }
        opts = download.build_ydl_opts(quiet=True, **options)
        with yt_dlp.YoutubeDL(opts) as ydl:  # type: ignore[arg-type]
            chosen: Any = ydl.process_ie_result(video, download=False)  # type: ignore[arg-type]
        return chosen["format_id"], chosen["ext"]

    @pytest.mark.parametrize("direct", [False, True])
    @pytest.mark.parametrize(
        ("preset", "chosen"),
        [
            ("best", ("315+140", "mkv")),
            ("mp4", ("299+140", "mp4")),
            ("1080p", ("299+140", "mp4")),
            ("720p", ("298+140", "mp4")),
            ("480p", ("135+140", "mp4")),
            ("audio", ("140", "m4a")),
        ],
    )
    def test_4k_in_vp9_alone(self, preset: str, chosen: tuple[str, str], direct: bool) -> None:
        # "Best" used to stop at 1080p, because YouTube has no higher H.264.
        formats = [*_SOUNDS, *_UP_TO_1080, *_VP9_4K]
        assert self._choose(formats, format_preset=preset, prefer_direct_formats=direct) == chosen

    @pytest.mark.parametrize("preset", ["best", "mp4"])
    def test_4k_in_av1_is_an_mp4(self, preset: str) -> None:
        av1 = _picture("401", "av01.0.13M.08", "3840x2160")
        formats = [*_SOUNDS, *_UP_TO_1080, *_VP9_4K, av1]
        assert self._choose(formats, format_preset=preset) == ("401+140", "mp4")

    def test_best_mp4_prefers_what_old_players_know(self) -> None:
        # At the same resolution and frame rate, as they cannot show AV1.
        av1 = _picture("399", "av01.0.09M.08", "1920x1080")
        formats = [*_SOUNDS, *_UP_TO_1080, av1]
        assert self._choose(formats, format_preset="mp4") == ("299+140", "mp4")
        assert self._choose(formats, format_preset="best") == ("399+140", "mp4")  # control
        slower = [{**fmt, "fps": 30} if fmt["vcodec"][:3] == "avc" else fmt for fmt in formats]
        assert self._choose(slower, format_preset="mp4") == ("399+140", "mp4")

    @pytest.mark.parametrize(
        ("preset", "chosen"), [("1080p", "299+140"), ("720p", "298+140"), ("480p", "135+140")]
    )
    def test_an_upright_video_is_measured_by_its_shorter_side(
        self, preset: str, chosen: str
    ) -> None:
        # By its height, a Short of 1080x1920 was over every limit, and 480p
        # brought the 480x854 one, but 720p that one as well.
        upright = [{**fmt, "width": fmt["height"], "height": fmt["width"]} for fmt in _UP_TO_1080]
        assert self._choose([*_SOUNDS, *upright], format_preset=preset) == (chosen, "mp4")

    def test_a_resolution_that_only_comes_with_sound(self) -> None:
        # The segmented 1080p of some videos; the separate ones end at 720p.
        whole = _picture("96", "avc1.640028", "1920x1080", segmented=True, acodec="mp4a.40.2")
        formats = [*_SOUNDS, *_UP_TO_1080[:8], whole]
        for direct in (False, True):
            chosen = self._choose(formats, format_preset="best", prefer_direct_formats=direct)
            assert chosen == ("96", "mp4")
        assert self._choose(formats, format_preset="720p") == ("298+140", "mp4")

    def test_but_not_when_the_picture_is_there_without(self) -> None:
        # Its language is known, which must not count for more than its sound.
        whole = _picture(
            *("96", "avc1.640028", "1920x1080"),
            segmented=True,
            acodec="mp4a.40.2",
            language_preference=10,
        )
        assert self._choose([*_SOUNDS, *_UP_TO_1080, whole]) == ("299+140", "mp4")

    @pytest.mark.parametrize("direct", [False, True])
    @pytest.mark.parametrize("preset", ["best", "720p", "audio"])
    def test_the_original_language_comes_first(self, preset: str, direct: bool) -> None:
        dubbed = [
            _sound("140-0", language="ar", audio_channels=6),
            _sound("140-1", language="es", tbr=200),
            # Whatever is wrong with the original: it is what was asked for.
            _sound(
                *("251-2", "opus"),
                language="en",
                language_preference=10,
                protocol="m3u8_native",
                quality=2,
            ),
        ]
        chosen, _ext = self._choose(
            [*dubbed, *_UP_TO_1080], format_preset=preset, prefer_direct_formats=direct
        )
        assert chosen.split("+")[-1] == "251-2"

    def test_direct_does_not_come_before_resolution_or_frame_rate(self) -> None:
        # It used to come before everything, and got the 360p that is direct.
        formats = [
            *_SOUNDS,
            _picture("134", "avc1.4D401E", "640x360"),
            _picture("137", "avc1.640028", "1920x1080", fps=30),
            _picture("312", "avc1.64002A", "1920x1080", segmented=True),
        ]
        assert self._choose(formats, prefer_direct_formats=True) == ("312+140", "mp4")

    def test_hdr_only_when_it_costs_nothing(self) -> None:
        formats = [*_SOUNDS, *_UP_TO_1080, _picture("335", "vp9.2", "1920x1080", **_HDR)]
        assert self._choose(formats) == ("299+140", "mp4")
        formats.append(_picture("699", "av01.0.09M.10", "1920x1080", **_HDR))
        assert self._choose(formats) == ("699+140", "mp4")

    @pytest.mark.parametrize("preset", list(download.FORMAT_PRESETS))
    def test_there_is_always_something(self, preset: str) -> None:
        only = {
            "webm": [_picture("303", "vp9", "1920x1080"), _sound("251", "opus")],
            "higher": [_picture("315", "vp9", "3840x2160"), _sound("140")],
            "one file": [_picture("18", "avc1.42001E", "640x360", acodec="mp4a.40.2")],
        }
        for formats in only.values():
            assert self._choose(formats, format_preset=preset)[0]


class TestResolveFolder:
    @pytest.fixture(autouse=True)
    def _home(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(name, os.path.join("c:", "me"))
        monkeypatch.setenv("YT_TEST_FOLDER", "films")

    @pytest.mark.parametrize(
        ("typed", "folder"),
        [
            ("~", os.path.join("c:", "me")),
            (" ~/videos ", os.path.join("c:", "me") + "/videos"),
            ("$YT_TEST_FOLDER/new", "films/new"),
            ('"d:/my films"', "d:/my films"),  # "Copy as path"
            ("d:/50% off", "d:/50% off"),
            ("%NO_SUCH_VARIABLE%/x", "%NO_SUCH_VARIABLE%/x"),
            ("", ""),
        ],
    )
    def test_what_is_typed(self, typed: str, folder: str) -> None:
        assert download.resolve_folder(typed) == folder

    @pytest.mark.skipif(os.name != "nt", reason="only Windows writes variables like this")
    def test_a_windows_variable(self) -> None:
        assert download.resolve_folder("%YT_TEST_FOLDER%\\new") == "films\\new"

    def test_the_command_expands_it_too(self, fake_engine: "FakeEngine") -> None:
        download.main(["https://youtu.be/abc", "-o", "$YT_TEST_FOLDER"])
        assert fake_engine.options.output_dir == "films"


class TestBuildYdlOpts:
    """build_ydl_opts() returns valid option dicts."""

    def test_returns_dict(self) -> None:
        opts = download.build_ydl_opts(output_dir="/tmp/test")
        assert isinstance(opts, dict)

    def test_output_dir_in_outtmpl(self) -> None:
        opts = download.build_ydl_opts(output_dir="/tmp/test")
        assert "/tmp/test" in opts["outtmpl"]

    def test_format_preset_best(self) -> None:
        opts = download.build_ydl_opts(format_preset="best")
        assert opts["format"] == download.FORMAT_PRESETS["best"]

    def test_format_preset_audio(self) -> None:
        opts = download.build_ydl_opts(format_preset="audio")
        assert opts["format"] == download.FORMAT_PRESETS["audio"]
        # Audio should NOT have merge_output_format
        assert "merge_output_format" not in opts
        # Audio should have FFmpegExtractAudio postprocessor
        pps = opts.get("postprocessors", [])
        assert any(pp["key"] == "FFmpegExtractAudio" for pp in pps)

    def test_subtitles_option(self) -> None:
        opts = download.build_ydl_opts(subtitles=True)
        assert opts["writesubtitles"] is True
        assert opts["writeautomaticsub"] is True
        # Neither the video nor its subtitles are fetched again when they are
        # there: yt-dlp would delete them first.
        assert opts["overwrites"] is False

    def test_no_subtitles_by_default(self) -> None:
        opts = download.build_ydl_opts()
        assert "writesubtitles" not in opts

    def test_sponsorblock_option(self) -> None:
        opts = download.build_ydl_opts(sponsorblock=True)
        pps = opts.get("postprocessors", [])
        assert any(pp["key"] == "SponsorBlock" for pp in pps)

    def test_playlist_option(self) -> None:
        opts = download.build_ydl_opts(playlist=True)
        assert opts["noplaylist"] is False

    def test_a_playlist_is_read_to_its_end(self) -> None:
        opts = download.build_ydl_opts(playlist=True)
        assert "playlistend" not in opts
        assert opts["lazy_playlist"] is True
        # What is known about a finished video is not kept until the end.
        assert opts["extract_flat"] == "discard_in_playlist"

    def test_a_playlist_can_be_limited(self) -> None:
        opts = download.build_ydl_opts(playlist=True, playlist_limit=200)
        assert opts["playlistend"] == 200

    def test_nothing_open_ended_runs_with_playlists_off(self) -> None:
        opts = download.build_ydl_opts(playlist=False)
        assert opts["extract_flat"] == "in_playlist"
        assert opts["playlistend"] == 1

    def test_no_playlist_by_default(self) -> None:
        opts = download.build_ydl_opts()
        assert opts["noplaylist"] is True

    def test_quiet_option(self) -> None:
        opts = download.build_ydl_opts(quiet=True)
        assert opts["quiet"] is True

    def test_fallback_format_for_unknown_preset(self) -> None:
        opts = download.build_ydl_opts(format_preset="nonexistent")
        assert opts["format"] == download.FORMAT_PRESETS["best"]

    def test_resilience_options_present(self) -> None:
        opts = download.build_ydl_opts()
        assert opts["retries"] == 10
        assert opts["fragment_retries"] == 10
        assert opts["socket_timeout"] == 30

    def test_a_missing_segment_is_not_skipped(self) -> None:
        assert download.build_ydl_opts()["skip_unavailable_fragments"] is False

    def test_speed_tuning_options_present(self) -> None:
        opts = download.build_ydl_opts()
        assert opts["buffersize"] == 256 * 1024
        assert opts["http_chunk_size"] == 10 * 1024 * 1024
        assert opts["concurrent_fragment_downloads"] == 8
        # A slow connection is no reason to start over.
        assert "throttledratelimit" not in opts

    def test_merger_args_include_faststart_and_threads(self) -> None:
        opts = download.build_ydl_opts(format_preset="best")
        pp_args = opts.get("postprocessor_args", {})
        merger = pp_args.get("merger", [])
        assert "-movflags" in merger
        assert "+faststart" in merger
        assert "-threads" in merger
        assert "0" in merger

    def test_audio_preset_has_no_merger_args(self) -> None:
        opts = download.build_ydl_opts(format_preset="audio")
        assert "postprocessor_args" not in opts or "merger" not in opts.get(
            "postprocessor_args", {}
        )

    def test_ignore_no_formats_error_not_set(self) -> None:
        """ignore_no_formats_error masks the missing-EJS-solver failure mode and was removed."""
        opts = download.build_ydl_opts()
        assert "ignore_no_formats_error" not in opts

    @pytest.mark.parametrize("preset", sorted(download.FORMAT_PRESETS))
    def test_no_youtube_player_js_variant_pin(self, preset: str) -> None:
        """Pinning player_js_variant=["main"] broke every YouTube download
        (KeyError('main')) once yt-dlp stopped accepting that variant for
        current players; yt-dlp must be left to pick the variant itself."""
        opts = download.build_ydl_opts(format_preset=preset)
        youtube_args = opts.get("extractor_args", {}).get("youtube", {})
        assert "player_js_variant" not in youtube_args

    def test_remote_components_absent_when_ejs_bundled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: True)
        monkeypatch.setattr(download, "_find_deno", lambda: None)
        opts = download.build_ydl_opts()
        assert "remote_components" not in opts

    def test_remote_components_present_when_ejs_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: False)
        monkeypatch.setattr(download, "_find_deno", lambda: None)
        opts = download.build_ydl_opts()
        assert opts["remote_components"] == ["ejs:github"]

    def test_remote_components_includes_npm_when_deno_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: False)
        monkeypatch.setattr(download, "_find_deno", lambda: "/fake/deno")
        opts = download.build_ydl_opts()
        assert opts["remote_components"] == ["ejs:github", "ejs:npm"]


class TestOptionsInTheRealYoutubeDL:
    """yt-dlp itself reads the options, and what it builds from them is checked.

    The tests above look at the dict, where a step with a misspelled argument
    or one left out altogether looks the same as a working one.
    """

    @staticmethod
    def _processors(opts: dict[str, Any]) -> dict[str, list[Any]]:
        """Everything yt-dlp will run on a file, in order, by when it runs."""
        with yt_dlp.YoutubeDL(opts) as ydl:  # type: ignore[arg-type]
            by_phase: dict[str, list[Any]] = ydl._pps  # type: ignore[attr-defined]
            return {phase: steps for phase, steps in by_phase.items() if steps}

    @pytest.mark.parametrize("preset", list(download.FORMAT_PRESETS))
    @pytest.mark.parametrize(
        "flags",
        [
            (),
            ("subtitles",),
            ("sponsorblock",),
            ("playlist",),
            ("prefer_direct_formats",),
            ("subtitles", "sponsorblock", "playlist", "prefer_direct_formats"),
        ],
        ids=lambda flags: "+".join(flags) or "plain",
    )
    def test_steps_run_in_order(self, preset: str, flags: tuple[str, ...]) -> None:
        opts = download.build_ydl_opts(
            format_preset=preset,
            subtitles="subtitles" in flags,
            sponsorblock="sponsorblock" in flags,
            playlist="playlist" in flags,
            prefer_direct_formats="prefer_direct_formats" in flags,
        )
        expected = []
        if "sponsorblock" in flags:
            # Finding the sponsored parts, then cutting them out.
            expected += ["SponsorBlockPP", "ModifyChaptersPP"]
        if preset == "audio":
            # Last: the parts are cut from the original, not from the MP3.
            expected.append("FFmpegExtractAudioPP")
        names = {
            phase: [type(step).__name__ for step in steps]
            for phase, steps in self._processors(opts).items()
        }
        assert names == ({"post_process": expected} if expected else {})

    def test_steps_are_told_what_to_do(self) -> None:
        opts = download.build_ydl_opts(format_preset="audio", sponsorblock=True)
        _find, cut, convert = self._processors(opts)["post_process"]
        assert cut._remove_sponsor_segments == {"sponsor", "selfpromo", "interaction"}
        assert (convert.mapping, convert._preferredquality) == ("mp3", 192.0)

    def test_control_a_misspelled_argument_is_noticed(self) -> None:
        opts = download.build_ydl_opts(format_preset="audio")
        step = opts["postprocessors"][-1]
        step["preferredcodek"] = step.pop("preferredcodec")
        with pytest.raises(TypeError, match="preferredcodek"):
            self._processors(opts)


class TestEjsHelpers:
    """EJS solver detection helpers."""

    def test_has_bundled_ejs_returns_bool(self) -> None:
        assert isinstance(download._has_bundled_ejs(), bool)

    def test_default_remote_components_empty_when_bundled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: True)
        assert download._default_remote_components() == []

    def test_default_remote_components_github_only_without_deno(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: False)
        monkeypatch.setattr(download, "_find_deno", lambda: None)
        assert download._default_remote_components() == ["ejs:github"]

    def test_default_remote_components_includes_npm_with_deno(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: False)
        monkeypatch.setattr(download, "_find_deno", lambda: "/fake/deno")
        assert download._default_remote_components() == ["ejs:github", "ejs:npm"]

    def test_describe_ejs_status_bundled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: True)
        monkeypatch.setattr(download, "_find_deno", lambda: "/fake/deno")
        msg = download.describe_ejs_status()
        assert "bundled" in msg
        assert "deno" in msg

    def test_describe_ejs_status_remote_with_runtime(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: False)
        monkeypatch.setattr(download, "_find_deno", lambda: "/fake/deno")
        msg = download.describe_ejs_status()
        assert "remote" in msg
        assert "ejs:github" in msg

    def test_describe_ejs_status_remote_without_runtime(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: False)
        monkeypatch.setattr(download, "_find_deno", lambda: None)
        msg = download.describe_ejs_status()
        assert "deno" in msg.lower()


class TestMissingTools:
    @pytest.mark.parametrize("ffmpeg", [False, True])
    @pytest.mark.parametrize("deno", [None, "/fake/deno"])
    def test_each_one_is_named_with_how_to_get_it(
        self, monkeypatch: pytest.MonkeyPatch, ffmpeg: bool, deno: str | None
    ) -> None:
        monkeypatch.setattr(download, "has_ffmpeg", lambda: ffmpeg)
        monkeypatch.setattr(download, "_find_deno", lambda: deno)
        missing = download.missing_tools()
        expected = [] if ffmpeg else [("ffmpeg", "winget install Gyan.FFmpeg", "ffmpeg.org")]
        expected += [] if deno else [("Deno", "winget install DenoLand.Deno", "deno.com")]
        assert len(missing) == len(expected)
        for text, (name, winget, site) in zip(missing, expected, strict=True):
            assert text.startswith(f"{name} is missing")
            assert (winget if sys.platform == "win32" else site) in text


class TestGetYdlVersion:
    """get_ydl_version() returns a version string."""

    def test_returns_string(self) -> None:
        ver = download.get_ydl_version()
        assert isinstance(ver, str)
        assert len(ver) > 0
        assert ver != "unknown"


class TestFormatLabels:
    def test_labels_and_presets_agree(self) -> None:
        """The two dicts are the reason a preset used to silently fall back."""
        assert set(download.FORMAT_LABELS) == set(download.FORMAT_PRESETS)

    def test_best_is_first(self) -> None:
        # Insertion order drives the GUI dropdown order.
        assert next(iter(download.FORMAT_LABELS)) == "best"


class TestClassifyStreamType:
    @pytest.mark.parametrize(
        ("info", "expected"),
        [
            ({"vcodec": "avc1", "acodec": "none"}, "video"),
            ({"vcodec": "none", "acodec": "mp4a"}, "audio"),
            ({"vcodec": "vp9", "acodec": "opus"}, "combined"),
            ({"vcodec": "none", "acodec": "none"}, "media"),
            ({}, "media"),
        ],
    )
    def test_classification(self, info: dict[str, str], expected: str) -> None:
        assert download.classify_stream_type(info) == expected


class TestHasFfmpeg:
    def test_returns_bool(self) -> None:
        download.has_ffmpeg.cache_clear()
        try:
            assert isinstance(download.has_ffmpeg(), bool)
        finally:
            # Do not leave this machine's real ffmpeg result cached for
            # whatever test runs next.
            download.has_ffmpeg.cache_clear()

    def test_false_when_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        download.has_ffmpeg.cache_clear()
        monkeypatch.setattr(download.shutil, "which", lambda _n: None)
        monkeypatch.delenv("LOCALAPPDATA", raising=False)  # nor in WinGet's folder there
        assert download.has_ffmpeg() is False
        download.has_ffmpeg.cache_clear()

    def test_true_when_present(self, monkeypatch: pytest.MonkeyPatch) -> None:
        download.has_ffmpeg.cache_clear()
        monkeypatch.setattr(download.shutil, "which", lambda _n: "/usr/bin/ffmpeg")
        assert download.has_ffmpeg() is True
        download.has_ffmpeg.cache_clear()


class TestReadSignIn:
    """Which browser the YouTube sign-in comes from, and what is taken along."""

    @pytest.fixture(autouse=True)
    def _with_deno(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(download, "_find_deno", lambda: "/fake/deno")

    @staticmethod
    def _cookies(jar: Any) -> list[str]:
        return sorted(f"{cookie.domain} {cookie.name}" for cookie in jar or ())

    def test_only_the_cookies_of_youtube_are_taken(self, browsers: FakeBrowsers) -> None:
        elsewhere = (
            ".google.com SID",
            "mail.google.com COMPASS",
            ".bank.example session",
            ".notyoutube.com LOGIN_INFO",
            "youtube.com.evil.example LOGIN_INFO",
        )
        browsers.cookies = {"firefox": (*SIGNED_IN, *elsewhere, "www.youtube.com ST-1")}
        found = download.read_sign_in()
        assert self._cookies(found.cookies) == [*SIGNED_IN, "www.youtube.com ST-1"]
        assert found.notice(refused=False) == ""

    def test_firefox_comes_first_and_the_rest_stay_closed(self, browsers: FakeBrowsers) -> None:
        browsers.cookies = {"chrome": SIGNED_IN, "firefox": SIGNED_IN}
        assert download.read_sign_in().cookies is not None
        assert browsers.opened == ["firefox"]

    @pytest.mark.parametrize(
        "firefox",
        [
            FileNotFoundError("could not find firefox cookies database"),
            PermissionError(13, "in use"),
            DownloadError("Could not copy Chrome cookie database"),
            (),
            (".example.org LOGIN_INFO", ".example.org SAPISID"),
            # Everyone who has opened YouTube has these; they are no sign-in.
            (".youtube.com VISITOR_INFO1_LIVE", ".youtube.com PREF"),
            # What is left after signing out (see _has_auth_cookies in yt-dlp).
            (".youtube.com __Secure-3PAPISID",),
        ],
    )
    def test_a_browser_that_is_not_signed_in_is_passed_over(
        self, browsers: FakeBrowsers, firefox: Any
    ) -> None:
        browsers.cookies = {"firefox": firefox, "edge": SIGNED_IN}
        found = download.read_sign_in()
        assert self._cookies(found.cookies) == list(SIGNED_IN)
        assert found.browser == "Edge"
        assert browsers.opened == ["firefox", "chrome", "edge"]

    def test_without_any_there_is_a_warning(
        self, browsers: FakeBrowsers, capfd: pytest.CaptureFixture[str]
    ) -> None:
        found = download.read_sign_in()
        assert found.cookies is None
        assert found.browser == ""
        for refused in (False, True):
            notice = found.notice(refused)
            assert "sign in to YouTube in Firefox, close Firefox, then retry" in notice
            assert "Check" not in notice
        assert browsers.opened == list(download._BROWSERS)
        assert capfd.readouterr() == ("", "")

    def test_the_answer_is_not_kept(self, browsers: FakeBrowsers) -> None:
        assert download.read_sign_in().cookies is None
        browsers.cookies = {"firefox": SIGNED_IN}
        assert download.read_sign_in().cookies is not None
        browsers.cookies = {}
        assert download.read_sign_in().cookies is None

    def test_a_missing_javascript_runtime_is_mentioned(
        self, browsers: FakeBrowsers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(download, "_find_deno", lambda: None)
        browsers.cookies = {"firefox": SIGNED_IN}
        found = download.read_sign_in()
        assert found.cookies is not None
        assert "Deno" in found.notice(refused=False)

    def test_one_that_youtube_does_not_accept_is_named(self, browsers: FakeBrowsers) -> None:
        browsers.cookies = {"brave": SIGNED_IN}
        notice = download.read_sign_in().notice(refused=True)
        assert "the sign-in from Brave" in notice
        assert "close Brave" in notice

    def test_a_cancel_ends_the_search(self, browsers: FakeBrowsers) -> None:
        cancel = threading.Event()
        browsers.on_open = lambda name: cancel.set() if name == "chrome" else None
        browsers.cookies = {"edge": SIGNED_IN}
        assert download.read_sign_in(cancel).cookies is None
        assert browsers.opened == ["firefox", "chrome"]

    def test_yt_dlp_itself_is_quiet_about_a_missing_browser(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capfd: pytest.CaptureFixture[str]
    ) -> None:
        """The real function, in a home folder with no browser in it."""
        monkeypatch.setattr(browser_cookies, "extract_cookies_from_browser", REAL_EXTRACT)
        for name in ("APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE", "XDG_CONFIG_HOME"):
            monkeypatch.setenv(name, str(tmp_path))
        assert download.read_sign_in().cookies is None
        assert capfd.readouterr() == ("", "")


class TestTerminalEvents:
    def test_downloading_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        download._TerminalEvents().progress(
            {
                "status": "downloading",
                "_percent_str": " 42%",
                "_speed_str": "1MiB/s",
                "_eta_str": "00:10",
            }
        )
        out = capsys.readouterr().out
        assert "42%" in out
        assert "1MiB/s" in out
        assert "00:10" in out

    def test_finished_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        download._TerminalEvents().progress({"status": "finished"})
        assert "processing" in capsys.readouterr().out

    def test_other_status_prints_nothing(self, capsys: pytest.CaptureFixture[str]) -> None:
        download._TerminalEvents().progress({"status": "error"})
        assert capsys.readouterr().out == ""

    def test_title_and_steps(self, capsys: pytest.CaptureFixture[str]) -> None:
        events = download._TerminalEvents()
        events.video("Intro", "https://i.ytimg.com/x.jpg")
        events.postprocessing("Merger")
        out = capsys.readouterr().out
        assert "Intro" in out
        assert "Merger" in out


class TestBuildArgParser:
    def test_url_is_optional(self) -> None:
        assert download.build_arg_parser().parse_args([]).url is None

    def test_parses_all_flags(self) -> None:
        args = download.build_arg_parser().parse_args(
            [
                "https://youtu.be/x",
                "-o",
                "out",
                "-f",
                "720p",
                "--subtitles",
                "--sponsorblock",
                "--playlist",
                "--prefer-direct",
                "--use-cookies",
            ]
        )
        assert args.url == "https://youtu.be/x"
        assert args.output_dir == "out"
        assert args.format_preset == "720p"
        assert args.subtitles
        assert args.sponsorblock
        assert args.playlist
        assert args.prefer_direct_formats
        assert args.use_cookies

    def test_defaults_are_off(self) -> None:
        args = download.build_arg_parser().parse_args(["u"])
        assert args.format_preset == "best"
        assert not args.subtitles
        assert not args.sponsorblock
        assert not args.playlist
        assert not args.prefer_direct_formats
        assert not args.use_cookies

    def test_rejects_unknown_preset(self) -> None:
        with pytest.raises(SystemExit):
            download.build_arg_parser().parse_args(["u", "-f", "4k"])


class TestPrompt:
    def test_returns_default_when_not_a_tty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Piped invocation must not die on input()."""
        monkeypatch.setattr(download.sys, "stdin", io.StringIO(""))
        assert download._prompt("q: ", "fallback") == "fallback"

    def test_returns_default_on_eof(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        monkeypatch.setattr(download.sys, "stdin", _Tty(""))
        monkeypatch.setattr("builtins.input", lambda _p: (_ for _ in ()).throw(EOFError()))
        assert download._prompt("q: ", "fallback") == "fallback"

    def test_uses_input_on_tty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        monkeypatch.setattr(download.sys, "stdin", _Tty(""))
        monkeypatch.setattr("builtins.input", lambda _p: "  typed  ")
        assert download._prompt("q: ", "fallback") == "typed"


class FakeEngine:
    """Stands in for engine.download_url: reports what it is told to."""

    def __init__(self) -> None:
        self.url = ""
        self.options = DownloadOptions("")
        self.items: tuple[ItemResult, ...] = (ItemResult(ItemStatus.SAVED, "Intro", "u"),)
        self.cancelled = False

    def __call__(
        self, url: str, options: DownloadOptions, _events: object, _cancel: threading.Event
    ) -> UrlReport:
        self.url, self.options = url, options
        return UrlReport(url, "Course", self.items, self.cancelled)


@pytest.fixture
def fake_engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    fake = FakeEngine()
    monkeypatch.setattr(engine, "download_url", fake)
    monkeypatch.setattr(download, "has_ffmpeg", lambda: True)
    return fake


class TestMain:
    def test_exits_1_on_empty_url(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(download, "_prompt", lambda *_a: "")
        with pytest.raises(SystemExit) as exc:
            download.main([])
        assert exc.value.code == 1
        assert "No URL provided" in capsys.readouterr().out

    def test_exits_1_on_non_youtube_url(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            download.main(["https://example.com/video"])
        assert exc.value.code == 1
        assert "doesn't look like a YouTube URL" in capsys.readouterr().out

    def test_exits_1_on_a_playlist_without_the_option(
        self, fake_engine: FakeEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            download.main(["https://www.youtube.com/@studio"])
        assert exc.value.code == 1
        assert "--playlist" in capsys.readouterr().out
        assert fake_engine.url == ""
        download.main(["https://www.youtube.com/@studio", "--playlist"])
        assert fake_engine.options.playlist

    def test_exits_1_when_ffmpeg_missing(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Previously this failed only after downloading both streams."""
        monkeypatch.setattr(download, "has_ffmpeg", lambda: False)
        with pytest.raises(SystemExit) as exc:
            download.main(["https://youtu.be/abc"])
        assert exc.value.code == 1
        assert "ffmpeg was not found" in capsys.readouterr().out

    def test_happy_path_forwards_every_flag(self, fake_engine: FakeEngine) -> None:
        download.main(
            [
                *("https://youtu.be/abc", "-o", "out", "-f", "720p"),
                *("--subtitles", "--sponsorblock", "--playlist", "--prefer-direct"),
                "--use-cookies",
            ]
        )
        assert fake_engine.url == "https://youtu.be/abc"
        assert fake_engine.options == DownloadOptions("out", "720p", True, True, True, True, True)

    def test_does_not_prompt_when_piped(
        self, monkeypatch: pytest.MonkeyPatch, fake_engine: FakeEngine
    ) -> None:
        """Regression: main() used to call input() even with a URL in argv,
        so piped invocation died with an uncaught EOFError."""
        monkeypatch.setattr(download.sys, "stdin", io.StringIO(""))
        monkeypatch.setattr("builtins.input", lambda _p: pytest.fail("input() called"))
        download.main(["https://youtu.be/abc"])
        assert fake_engine.options.output_dir == "downloads"

    @pytest.mark.parametrize(
        ("statuses", "cancelled", "exit_code"),
        [
            ([ItemStatus.SAVED], False, 0),
            ([ItemStatus.PRESENT], False, 0),
            ([ItemStatus.FAILED], False, 1),
            ([ItemStatus.SAVED, ItemStatus.FAILED], False, 1),
            # A deleted video is nobody's mistake, and the rest was saved.
            ([ItemStatus.SAVED, ItemStatus.UNAVAILABLE], False, 0),
            ([ItemStatus.SAVED], True, 130),
            ([ItemStatus.FAILED], True, 130),
        ],
    )
    def test_exit_code(
        self,
        fake_engine: FakeEngine,
        statuses: list[ItemStatus],
        cancelled: bool,
        exit_code: int,
    ) -> None:
        fake_engine.items = tuple(ItemResult(status, "Intro", "u") for status in statuses)
        fake_engine.cancelled = cancelled
        if exit_code == 0:
            download.main(["https://youtu.be/abc", "-o", "d"])  # must not raise
            return
        with pytest.raises(SystemExit) as exc:
            download.main(["https://youtu.be/abc", "-o", "d"])
        assert exc.value.code == exit_code

    def test_prints_the_reason(
        self, fake_engine: FakeEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake_engine.items = (ItemResult(ItemStatus.FAILED, "Intro", "u", reason="Connection lost"),)
        with pytest.raises(SystemExit):
            download.main(["https://youtu.be/abc", "-o", "d"])
        assert capsys.readouterr().out.count("Connection lost") == 1

    def test_names_every_video_that_is_missing(
        self, fake_engine: FakeEngine, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake_engine.items = (
            ItemResult(ItemStatus.SAVED, "One", "u"),
            ItemResult(ItemStatus.UNAVAILABLE, "Two", "u", reason="Private video"),
            ItemResult(ItemStatus.FAILED, "Three", "u", reason="Connection lost"),
        )
        with pytest.raises(SystemExit):
            download.main(["https://youtu.be/abc", "-o", "d"])
        out = capsys.readouterr().out
        assert "unavailable: Two: Private video" in out
        assert "failed: Three: Connection lost" in out

    def test_ctrl_c_before_the_download_exits_with_130(
        self, monkeypatch: pytest.MonkeyPatch, fake_engine: FakeEngine
    ) -> None:
        def interrupted(*_args: str) -> str:
            raise KeyboardInterrupt

        monkeypatch.setattr(download, "_prompt", interrupted)
        with pytest.raises(SystemExit) as exc:
            download.main(["https://youtu.be/abc"])
        assert exc.value.code == 130


class TestStdoutEncoding:
    """A non-ASCII video title must not kill a redirected CLI run."""

    def test_unencodable_title_does_not_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Emulate Windows redirecting stdout to a pipe: locale encoding, strict.
        buf = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
        monkeypatch.setattr(download.sys, "stdout", buf)
        download._make_stdout_lenient()
        print("Title    : \u4f60\u597d caf\u00e9 \U0001f600")  # must not raise
        buf.flush()

    def test_survives_a_stream_without_reconfigure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(download.sys, "stdout", io.StringIO())
        download._make_stdout_lenient()  # StringIO has no .reconfigure


class TestPromptRobustness:
    """_prompt must never raise, whatever state stdin is in."""

    def test_closed_stdin_returns_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A closed file object is still truthy, so a bare falsy check does not
        # cover it and isatty() raises ValueError.
        stream = io.StringIO()
        stream.close()
        monkeypatch.setattr(download.sys, "stdin", stream)
        assert download._prompt("q: ", "fallback") == "fallback"

    def test_none_stdin_returns_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(download.sys, "stdin", None)
        assert download._prompt("q: ", "fallback") == "fallback"

    def test_isatty_raising_oserror_returns_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _Hostile(io.StringIO):
            def isatty(self) -> bool:
                raise OSError("detached")

        monkeypatch.setattr(download.sys, "stdin", _Hostile())
        assert download._prompt("q: ", "fallback") == "fallback"

    def test_main_survives_closed_stdin(
        self, monkeypatch: pytest.MonkeyPatch, fake_engine: FakeEngine
    ) -> None:
        """Regression: an embedding host that closed stdin got a traceback."""
        stream = io.StringIO()
        stream.close()
        monkeypatch.setattr(download.sys, "stdin", stream)
        download.main(["https://youtu.be/abc"])  # must not raise
        assert fake_engine.options.output_dir == "downloads"


class TestTheOptionsOpenNoBrowser:
    """The self-test after an update builds them too (updater.py)."""

    def test_whatever_is_asked_for(self) -> None:
        opts = download.build_ydl_opts(playlist=True, subtitles=True, sponsorblock=True)
        assert "cookiesfrombrowser" not in opts
        assert "cookiefile" not in opts

    def test_control_a_test_that_opens_one_is_caught(self, cookie_stores: list[str]) -> None:
        # Not by the refusal alone: the app takes that for a missing browser.
        assert download.read_sign_in().cookies is None
        assert cookie_stores == list(download._BROWSERS)
        cookie_stores.clear()


class TestBundledEjsDetection:
    def test_detects_an_importable_package(self, monkeypatch: pytest.MonkeyPatch) -> None:
        download._has_bundled_ejs.cache_clear()
        monkeypatch.setattr(download.importlib.util, "find_spec", lambda _n: object())
        try:
            assert download._has_bundled_ejs() is True
        finally:
            download._has_bundled_ejs.cache_clear()

    def test_detects_a_missing_package(self, monkeypatch: pytest.MonkeyPatch) -> None:
        download._has_bundled_ejs.cache_clear()
        monkeypatch.setattr(download.importlib.util, "find_spec", lambda _n: None)
        try:
            assert download._has_bundled_ejs() is False
        finally:
            download._has_bundled_ejs.cache_clear()


class TestMergeOutputFormat:
    def test_video_presets_merge_to_mp4(self) -> None:
        # Or MKV, which yt-dlp takes for codecs that an MP4 cannot hold.
        for preset in ("best", "mp4", "1080p", "720p", "480p"):
            opts = download.build_ydl_opts(format_preset=preset)
            assert opts["merge_output_format"] == "mp4/mkv", preset

    def test_audio_preset_does_not_merge_video(self) -> None:
        assert "merge_output_format" not in download.build_ydl_opts(format_preset="audio")


class TestStdoutLenientCoversStderr:
    def test_reconfigures_both_streams(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[str] = []

        class _Stream:
            def __init__(self, name: str) -> None:
                self._name = name

            def reconfigure(self, **kwargs: object) -> None:
                seen.append(f"{self._name}:{kwargs['errors']}")

        monkeypatch.setattr(download.sys, "stdout", _Stream("stdout"))
        monkeypatch.setattr(download.sys, "stderr", _Stream("stderr"))
        download._make_stdout_lenient()
        assert seen == ["stdout:replace", "stderr:replace"]


class TestQuietImpliesNoProgress:
    """quiet alone does not stop yt-dlp printing its progress bar."""

    def test_quiet_sets_noprogress(self) -> None:
        opts = download.build_ydl_opts(quiet=True)
        assert opts["quiet"] is True
        assert opts["noprogress"] is True

    def test_not_quiet_leaves_progress_on(self) -> None:
        opts = download.build_ydl_opts(quiet=False)
        assert "quiet" not in opts
        assert "noprogress" not in opts

    def test_yt_dlp_actually_honours_it(self) -> None:
        """Guard against the yt-dlp default flipping back under us."""
        import yt_dlp

        ydl = yt_dlp.YoutubeDL(download.build_ydl_opts(quiet=True))  # type: ignore[arg-type]
        assert ydl.params.get("noprogress") is True
