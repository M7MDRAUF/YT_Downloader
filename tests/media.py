"""A local stand-in for YouTube, so tests can drive the real yt-dlp offline.

``local_tube()`` serves media from 127.0.0.1 and replaces yt-dlp's two YouTube
extractors in every ``YoutubeDL`` built while it is open, wherever that is and
whatever subclass it is. It answers for SponsorBlock too. Format selection,
downloading, fragments, playlists and post-processing are all yt-dlp's own
code. The ``tube`` fixture wraps it::

    intro = tube.video("Intro", progressive("first", height=1080))
    gone = tube.video("Gone", unavailable=REMOVED)
    course = tube.playlist("Course", [intro, gone])

Content goes by name: the bytes of ``progressive("first")`` are derived from
"first", and ``tube.names(files)`` says which content each file holds, so an
assertion compares names while the check underneath compares every byte.

Faults and timing are set on a ``Route``, one per thing a video serves::

    video.media[0].bytes_per_second = 50_000
    video.segments[3].status = 403           # every time it is asked for
    video.page.hold(cancel)                  # runs cancel, then answers
    video.media[0].hold(cancel, after=5000)  # the same, 5000 bytes in

Anything that means the test itself is wrong (a connection to anywhere but
this machine, a request for something never registered, a hold that raises) is
a ``HarnessError`` once the test ends, which is not an ``AssertionError``: a
broken test must not look like a defect in the app.
"""

import contextlib
import functools
import hashlib
import itertools
import json
import os
import pathlib
import random
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from unittest import mock
from urllib.parse import urlsplit

import pytest
import yt_dlp
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.postprocessor.sponsorblock import SponsorBlockPP
from yt_dlp.utils import ExtractorError, parse_qs

# What YouTube answers for videos nobody can download, as yt-dlp reports it.
PRIVATE = "Private video. Sign in if you've been granted access to this video"
REMOVED = "Video unavailable. This video has been removed by the uploader"
# And for those it wants to know the viewer of, with yt-dlp's own advice.
_LOGIN_ADVICE = (
    ". Use --cookies-from-browser or --cookies for the authentication. "
    "See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  "
    "for how to manually pass cookies"
)
BOT_CHECK = f"Sign in to confirm you\u2019re not a bot{_LOGIN_ADVICE}"
AGE_CHECK = (
    f"Sign in to confirm your age. This video may be inappropriate for some users{_LOGIN_ADVICE}"
)

_HOST = "127.0.0.1"
_DEFAULT_SIZE = 4096
# An endless Mix has to end somewhere if the code under test never stops.
_RUNAWAY = 1000


class HarnessError(Exception):
    """The test is broken, as opposed to the code under test."""


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------


@dataclass
class Route:
    """One thing the server serves, and how it misbehaves."""

    path: str
    body: bytes
    content_type: str = "application/octet-stream"
    status: int = 200  # anything else is answered, without a body, every time
    bytes_per_second: int = 0  # 0: as fast as it goes
    make: Callable[[], bytes] | None = None  # a body that changes, for this one
    dropped: bool = False  # the connection ends without an answer
    _hold: tuple[int, Callable[[], object]] | None = None

    def hold(self, action: Callable[[], object], *, after: int = 0) -> None:
        """Stop the next response *after* that many bytes, run *action*, go on.

        The response waits for as long as *action* takes, so an action that
        waits for an event holds it until the test sets that event.
        """
        self._hold = (after, action)

    def take_hold(self) -> tuple[int, Callable[[], object]] | None:
        hold, self._hold = self._hold, None
        return hold


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64  # yt-dlp opens 8 fragment connections at once

    def __init__(self, problems: list[str]) -> None:
        super().__init__((_HOST, 0), _Handler)
        self.problems = problems
        self.routes: dict[str, Route] = {}
        self.log: list[str] = []

    def server_bind(self) -> None:
        # HTTPServer's own version looks the host name up, which can take
        # seconds on macOS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = _HOST, self.server_address[1]

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        # A cancelled download drops its connection, which is no mistake.
        if not isinstance(error, ConnectionError):
            self.problems.append(f"the media server failed: {error!r}")


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (stdlib signature)
        pass

    def do_GET(self) -> None:
        server = cast("_Server", self.server)
        path = urlsplit(self.path).path
        server.log.append(path)
        route = server.routes.get(path)
        if route is None:
            server.problems.append(f"nothing was registered at {path}")
            self._send_headers(404, 0)
            return

        hold_at, action = route.take_hold() or (0, None)
        if action is not None and hold_at == 0:
            action()
            action = None
        if route.dropped:
            self.close_connection = True
            return
        if route.status != 200:
            self._send_headers(route.status, 0)
            return

        body = route.make() if route.make else route.body
        size = len(body)
        status, start, end = 200, 0, size
        extra: dict[str, str] = {}
        wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if wanted:
            start = int(wanted[1])
            if start >= size:
                self._send_headers(416, 0, {"Content-Range": f"bytes */{size}"})
                return
            status, end = 206, min(int(wanted[2] or size) + 1, size)
            extra["Content-Range"] = f"bytes {start}-{end - 1}/{size}"

        self._send_headers(status, end - start, extra, route.content_type)
        if action is not None:
            middle = min(max(hold_at, start), end)
            self._send(body[start:middle], route.bytes_per_second)
            action()
            start = middle
        self._send(body[start:end], route.bytes_per_second)

    def _send_headers(
        self,
        status: int,
        length: int,
        extra: Mapping[str, str] | None = None,
        content_type: str = "text/plain",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def _send(self, data: bytes, bytes_per_second: int) -> None:
        if not bytes_per_second:
            self.wfile.write(data)
            return
        step = max(1, bytes_per_second // 20)
        began = time.monotonic()
        for offset in range(0, len(data), step):
            self.wfile.write(data[offset : offset + step])
            due = began + (offset + step) / bytes_per_second
            time.sleep(max(0.0, due - time.monotonic()))


# ---------------------------------------------------------------------------
# The catalogue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Stream:
    """One format of a video. Build it with the functions below."""

    name: str
    parts: tuple[bytes, ...]  # HLS segments, or the whole file as one part
    ext: str
    fields: Mapping[str, Any]  # what the extractor reports about the format
    segmented: bool = False


def _bytes_named(name: str, size: int) -> bytes:
    return random.Random(name).randbytes(size)


def _picture(height: int) -> dict[str, Any]:
    return {"height": height, "width": height * 16 // 9, "vcodec": "avc1.4d401f"}


_SOUND = {"acodec": "mp4a.40.2"}


def progressive(
    name: str,
    *,
    height: int = 360,
    size: int = _DEFAULT_SIZE,
    ext: str = "mp4",
    codec: str = "avc1.4d401f",
) -> Stream:
    """Picture and sound in one file, which needs no ffmpeg."""
    fields = {**_picture(height), **_SOUND, "vcodec": codec}
    return Stream(name, (_bytes_named(name, size),), ext, fields)


def video_only(name: str, body: bytes, *, height: int = 360) -> Stream:
    """The picture half of a DASH pair. ffmpeg merges it, so *body* must be real."""
    return Stream(name, (body,), "mp4", {**_picture(height), "acodec": "none"})


def audio_only(name: str, body: bytes) -> Stream:
    """The sound half, and what the MP3 preset converts. *body* must be real too."""
    return Stream(name, (body,), "m4a", {"vcodec": "none", **_SOUND})


def hls(name: str, *, segments: int, segment_size: int = _DEFAULT_SIZE) -> Stream:
    """A segmented stream, as YouTube serves live recordings.

    The extension is "ts" so that yt-dlp does not run its MP4 repair on it:
    that needs ffmpeg and real media.
    """
    parts = tuple(_bytes_named(f"{name}/{n}", segment_size) for n in range(segments))
    return Stream(name, parts, "ts", {**_picture(360), **_SOUND}, segmented=True)


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def real_sound(folder: pathlib.Path, pitch: int, seconds: int = 1) -> bytes:
    """Sound that ffmpeg can convert, different for each *pitch*."""
    return _made_by_ffmpeg(
        folder / f"{pitch}.m4a", f"sine=frequency={pitch}:sample_rate=8000:duration={seconds}"
    )


def real_picture(folder: pathlib.Path, seconds: int = 1) -> bytes:
    return _made_by_ffmpeg(
        folder / "picture.mp4", f"color=size=64x36:rate=5:duration={seconds}", "-g", "5"
    )


def real_vp9(folder: pathlib.Path) -> bytes:
    return _made_by_ffmpeg(
        folder / "picture.webm", "color=size=64x36:rate=5:duration=1", "-c:v", "libvpx-vp9"
    )


_LIVE_SEGMENTS = 80  # of a second each
_LIVE_SPEED = 20  # of them in a second


@functools.lru_cache
def _live_parts(content: str) -> tuple[list[str], tuple[bytes, ...]]:
    """(what a playlist begins with, the segments) of "h264", "aac" or "h264+aac"."""
    made_as = {
        "h264": ("testsrc=size=160x90:rate=10", "-c:v libx264 -preset ultrafast -g 10"),
        "vp9": (
            "testsrc=size=160x90:rate=10",
            "-c:v libvpx-vp9 -deadline realtime -cpu-used 8 -g 10",
        ),
        "aac": ("sine=frequency=440", "-c:a aac"),
    }
    # YouTube has VP9 in fragmented MP4 and everything else in MPEG-TS.
    fragmented = "vp9" in content
    with tempfile.TemporaryDirectory() as folder:
        command = ["ffmpeg", "-loglevel", "error"]
        for codec in content.split("+"):
            command += ["-f", "lavfi", "-i", f"{made_as[codec][0]}:duration={_LIVE_SEGMENTS}"]
        for codec in content.split("+"):
            command += made_as[codec][1].split()
        command += ["-hls_time", "1", "-hls_list_size", "0"]
        kind = ["-hls_segment_type", "fmp4"] if fragmented else []
        subprocess.run([*command, *kind, "index.m3u8"], cwd=folder, check=True, timeout=60)
        lines = pathlib.Path(folder, "index.m3u8").read_text().splitlines()
        names = [line for line in lines if not line.startswith("#")][:_LIVE_SEGMENTS]
        parts = [pathlib.Path(folder, name).read_bytes() for name in names]
        head = ["#EXTM3U", "#EXT-X-VERSION:7"]
        if fragmented:
            head.append('#EXT-X-MAP:URI="init.mp4"')
            parts.append(pathlib.Path(folder, "init.mp4").read_bytes())
    return head, tuple(parts)


def probe(video: pathlib.Path) -> tuple[float, list[str]]:
    """(seconds, codecs) of a file that has to play.

    So its name has to say what it is: some players go by that. And there has to
    be sound. ffmpeg plays an AAC without its setup data, which others do not.
    """
    entries = "format=duration,format_name:stream=codec_name,extradata_size"
    command = ["ffprobe", "-v", "error", "-show_entries", entries, "-of", "json", str(video)]
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    found = json.loads(result.stdout)
    kind = {".mkv": "matroska"}.get(video.suffix, video.suffix[1:])
    assert kind in found["format"]["format_name"].split(","), f"{video.name}: {found}"
    for stream in found["streams"]:
        assert stream["codec_name"] != "aac" or stream.get("extradata_size"), found
    command = ["ffmpeg", "-i", str(video), "-map", "0:a", "-af", "volumedetect", "-f", "null", "-"]
    result = subprocess.run(command, check=True, capture_output=True, text=True, errors="replace")
    volume = re.search(r"mean_volume: (\S+) dB", result.stderr)
    assert volume, result.stderr
    assert float(volume[1]) > -40, result.stderr
    codecs = sorted(stream["codec_name"] for stream in found["streams"])
    return float(found["format"]["duration"]), codecs


def _made_by_ffmpeg(target: pathlib.Path, source: str, *args: str) -> bytes:
    command = ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source, *args]
    subprocess.run([*command, str(target)], check=True, timeout=30)
    return target.read_bytes()


@dataclass
class Video:
    id: str
    title: str
    unavailable: str
    sign_in: str  # what YouTube says to someone who is not signed in
    page: Route  # extraction asks for the page first
    player: Route  # and then for the player data
    formats: list[dict[str, Any]] = field(default_factory=list)
    media: list[Route] = field(default_factory=list)  # one per stream, in order
    segments: list[Route] = field(default_factory=list)  # of its HLS stream
    subtitles: dict[str, Route] = field(default_factory=dict)  # by language
    automatic: dict[str, Route] = field(default_factory=dict)  # captions made by YouTube
    page_incomplete: bool = False  # what is around the video, which yt-dlp can do without
    is_live: bool = False
    live_since: dict[str, float] = field(default_factory=dict)  # clear it to begin again
    live_routes: list[Route] = field(default_factory=list)

    def drop(self) -> None:
        """Lose the connection to a live stream, for good."""
        for route in self.live_routes:
            route.dropped = True

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.id}"


@dataclass
class Listing:
    """A playlist, a channel or a Mix. Its entries are only made when asked for."""

    id: str
    title: str
    url: str
    videos: Callable[[], Iterator[Video]]
    breaks_off_after: int | None = None  # videos; what comes next arrives incomplete


class Tube:
    """The catalogue: what exists, and what was asked for."""

    def __init__(self, server: _Server) -> None:
        self._server = server
        self._names: dict[bytes, str] = {}
        self.problems = server.problems
        self.videos: dict[str, Video] = {}
        self.listings: dict[str, Listing] = {}
        self.extracted: list[str] = []  # the id of every video resolved, in order
        self.cookies: list[set[str]] = []  # which ones yt-dlp had for each, by domain
        self.ydl_params: dict[str, Any] = {}  # laid over whatever the app passes

    @property
    def requests(self) -> list[str]:
        """The path of every request so far, in order."""
        return list(self._server.log)

    def names(self, files: Mapping[str, bytes]) -> list[str]:
        """The name of the content each file holds, sorted."""
        return sorted(
            self._names.get(data, f"unknown content, {len(data)} bytes") for data in files.values()
        )

    def video(
        self,
        title: str,
        *streams: Stream,
        subtitles: Mapping[str, str] | None = None,
        automatic: Mapping[str, str] | None = None,
        unavailable: str = "",
        sign_in: str = "",
    ) -> Video:
        """Publish a video. *subtitles* maps a language to the name of its content.

        So does *automatic*, where YouTube lists its translations too: "ar-en"
        is the Arabic one of the English subtitles.
        """
        video_id = f"video{len(self.videos):06d}"  # 11 characters, like the real ones
        video = Video(
            video_id,
            title,
            unavailable,
            sign_in,
            page=self._serve(f"/{video_id}/page", b"<html></html>", "text/html"),
            player=self._serve(f"/{video_id}/player", b"{}", "application/json"),
        )
        for number, stream in enumerate(streams):
            self._publish_stream(video, number, stream)
        for tracks, wanted in ((video.subtitles, subtitles), (video.automatic, automatic)):
            for language, name in (wanted or {}).items():
                body = f"1\n00:00:00,000 --> 00:00:01,000\n{name}\n".encode()
                self._names[body] = name
                tracks[language] = self._serve(f"/{video_id}/{language}.srt", body)
        self.videos[video_id] = video
        return video

    def live(self, title: str, codec: str = "h264", *, apart: bool = True, pause: int = 1) -> Video:
        """A live stream that nobody ends. ``segments[n].hold()`` waits for its
        n-th second. A test in which nobody stops it is told so in the end.

        YouTube has the picture and the sound *apart*, and yt-dlp does not know
        the codec of the sound then. ffmpeg waits *pause* seconds before it asks
        for more, which with YouTube is five.
        """
        video = self.video(title)
        video.is_live = True
        picture = {**_picture(360), "vcodec": "vp09.00.40.08" if codec == "vp9" else "avc1.4d401f"}
        if apart:
            self._publish_live(video, "230", codec, pause, {**picture, "acodec": "none"})
            self._publish_live(video, "234", "aac", pause, {"vcodec": "none"})
        else:
            self._publish_live(video, "93", f"{codec}+aac", pause, {**picture, **_SOUND})
        return video

    def _publish_live(
        self, video: Video, format_id: str, content: str, pause: int, fields: Mapping[str, Any]
    ) -> None:
        head, parts = _live_parts(content)
        base = f"/{video.id}/live/{format_id}"
        # The sound, if that is apart: every preset has it.
        video.segments = [
            self._serve(f"{base}/{n}.ts", part, "video/mp2t")
            for n, part in enumerate(parts[:_LIVE_SEGMENTS])
        ]
        for part in parts[_LIVE_SEGMENTS:]:
            self._serve(f"{base}/init.mp4", part, "video/mp4")

        def manifest() -> bytes:
            # Each begins when it is first asked for, and keeps all it had. ffmpeg
            # opens the sound after the picture, and on a slow computer the second
            # that a test waits for would have gone by.
            now = time.monotonic()
            end = 3 + int((now - video.live_since.setdefault(format_id, now)) * _LIVE_SPEED)
            lines = [*head, f"#EXT-X-TARGETDURATION:{pause}", "#EXT-X-MEDIA-SEQUENCE:0"]
            for n in range(min(end, _LIVE_SEGMENTS)):
                lines += [f"#EXTINF:{pause}.0,", f"{n}.ts"]
            if end > 2 * _LIVE_SEGMENTS:
                self.problems.append("nobody stopped the live stream")
                lines.append("#EXT-X-ENDLIST")
            return "\n".join([*lines, ""]).encode()

        route = self._serve(f"{base}/index.m3u8", b"", "application/vnd.apple.mpegurl")
        route.make = manifest
        video.media.append(route)
        video.live_routes += [route, *video.segments]
        video.formats.append(
            {
                "format_id": format_id,
                "url": self.address(route),
                "ext": "mp4",
                "protocol": "m3u8_native",
                "quality": -1,
                **fields,
            }
        )

    def playlist(self, title: str, videos: Sequence[Video]) -> Listing:
        list_id = f"PL{len(self.listings):032d}"
        url = f"https://www.youtube.com/playlist?list={list_id}"
        return self._list(Listing(list_id, title, url, lambda: iter(videos)))

    def channel(self, handle: str, videos: Sequence[Video]) -> Listing:
        url = f"https://www.youtube.com/@{handle}"
        return self._list(Listing(f"@{handle}", f"{handle} - Videos", url, lambda: iter(videos)))

    def mix(self, title: str, make: Callable[[int], Video]) -> Listing:
        """An endless list. ``make(n)`` publishes its n-th video."""
        made = [make(0)]

        def endless() -> Iterator[Video]:
            for number in itertools.count():
                if number == _RUNAWAY:
                    self.problems.append(f"{number} entries of an endless Mix were read")
                    return
                if number == len(made):
                    made.append(make(number))
                yield made[number]

        list_id = f"RD{made[0].id}"
        return self._list(Listing(list_id, title, f"{made[0].url}&list={list_id}", endless))

    def sponsors(self, video: Video, *segments: tuple[float, float]) -> Route:
        """What SponsorBlock knows about *video*: the seconds to cut out."""
        digest = hashlib.sha256(video.id.encode()).hexdigest()
        found = [
            {
                "segment": list(segment),
                "category": "sponsor",
                "actionType": "skip",
                "videoDuration": 0,
                "description": "",
            }
            for segment in segments
        ]
        answer = json.dumps([{"videoID": video.id, "segments": found}]).encode()
        return self._serve(f"/api/skipSegments/{digest[:4]}", answer, "application/json")

    @property
    def base(self) -> str:
        return f"http://{_HOST}:{self._server.server_port}"

    def address(self, route: Route) -> str:
        return self.base + route.path

    def _list(self, listing: Listing) -> Listing:
        self.listings[listing.id] = listing
        return listing

    def _serve(self, path: str, body: bytes, content_type: str = "text/plain") -> Route:
        route = self._server.routes[path] = Route(path, body, content_type)
        return route

    def _publish_stream(self, video: Video, number: int, stream: Stream) -> None:
        self._names[b"".join(stream.parts)] = stream.name
        base = f"/{video.id}/{number}"
        protocol = "http"
        if stream.segmented:
            protocol = "m3u8_native"
            video.segments = [
                self._serve(f"{base}/{n}.ts", part, "video/mp2t")
                for n, part in enumerate(stream.parts)
            ]
            lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:1", "#EXT-X-PLAYLIST-TYPE:VOD"]
            for n in range(len(stream.parts)):
                lines += ["#EXTINF:1.0,", f"{n}.ts"]
            manifest = "\n".join([*lines, "#EXT-X-ENDLIST", ""]).encode()
            route = self._serve(f"{base}/index.m3u8", manifest, "application/vnd.apple.mpegurl")
        else:
            route = self._serve(f"{base}/media.{stream.ext}", stream.parts[0])
        video.media.append(route)
        video.formats.append(
            {
                "format_id": str(number),
                "url": self.address(route),
                "ext": stream.ext,
                "protocol": protocol,
                **stream.fields,
            }
        )


# ---------------------------------------------------------------------------
# The extractors. yt-dlp finds an extractor by its class name, so these two
# have to be called exactly what the real ones are called.
# ---------------------------------------------------------------------------


class YoutubeIE(InfoExtractor):
    IE_NAME = "youtube"
    _VALID_URL = (
        r"https?://(?:(?:www\.)?youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/)|youtu\.be/)"
        r"(?P<id>[\w-]{11})"
    )
    tube: Tube

    @classmethod
    def suitable(cls, url: str) -> Any:
        return not parse_qs(url).get("list") and super().suitable(url)

    def _real_extract(self, url: str) -> Any:
        video_id = self._match_id(url)
        self.tube.extracted.append(video_id)
        video = self.tube.videos.get(video_id)
        if video is None:
            self.tube.problems.append(f"no video was published as {video_id}")
            raise ExtractorError("No such video", expected=True)
        self._download_webpage(self.tube.address(video.page), video_id)
        self._download_webpage(self.tube.address(video.player), video_id, "Downloading player")
        ydl: Any = self._downloader  # type: ignore[attr-defined]
        self.tube.cookies.append({cookie.domain for cookie in ydl.cookiejar})
        if video.unavailable:
            raise ExtractorError(video.unavailable, expected=True, video_id=video_id)
        if video.page_incomplete:
            _warn_of_incomplete_data(self)
        if video.sign_in and "LOGIN_INFO" not in self._get_cookies("https://www.youtube.com"):
            raise ExtractorError(video.sign_in, expected=True, video_id=video_id)
        return {
            "id": video_id,
            "title": video.title,
            "duration": None if video.is_live else 61,
            "is_live": video.is_live,
            # yt-dlp edits what it is given, and a video can be extracted twice.
            "formats": [dict(fmt) for fmt in video.formats],
            "subtitles": self._tracks(video.subtitles),
            "automatic_captions": self._tracks(video.automatic),
        }

    def _tracks(self, routes: Mapping[str, Route]) -> dict[str, list[dict[str, Any]]]:
        # YouTube asks for impersonation, which needs a package few people have.
        # yt-dlp then warns, and does without.
        return {
            language: [{"url": self.tube.address(route), "ext": "srt", "impersonate": True}]
            for language, route in routes.items()
        }


def _warn_of_incomplete_data(extractor: Any) -> None:
    """What yt-dlp does with an answer that is incomplete however often it asks."""
    for retry in extractor.RetryManager(fatal=False):
        retry.error = ExtractorError("Incomplete data received", expected=True)


class YoutubeTabIE(InfoExtractor):
    IE_NAME = "youtube:tab"
    _VALID_URL = r"https?://(?:www\.)?youtube\.com/(?P<id>@[\w.-]+|(?:playlist|watch)\?\S+)"
    tube: Tube

    @classmethod
    def suitable(cls, url: str) -> Any:
        return not YoutubeIE.suitable(url) and super().suitable(url)

    def _real_extract(self, url: str) -> Any:
        query = parse_qs(url)
        list_id = query.get("list", [self._match_id(url)])[0]
        video_id = query.get("v", [""])[0]
        # As in the real extractor, "noplaylist" only matters to a link that
        # names a video too. A playlist or channel link is expanded regardless.
        if video_id and not self._yes_playlist(list_id, video_id):
            return self._entry(self.tube.videos[video_id])
        listing = self.tube.listings[list_id]
        entries: Any = self._entries(listing)
        return self.playlist_result(entries, list_id, listing.title)

    def _entries(self, listing: Listing) -> Iterator[dict[str, Any]]:
        for number, video in enumerate(listing.videos()):
            if number == listing.breaks_off_after:
                _warn_of_incomplete_data(self)
                return  # as if this had been the end
            yield self._entry(video)

    @staticmethod
    def _entry(video: Video) -> dict[str, Any]:
        return {
            "_type": "url",
            "ie_key": "Youtube",
            "url": video.url,
            "id": video.id,
            "title": video.title,
        }


# ---------------------------------------------------------------------------
# Putting it in place
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _extractors_replaced(tube: Tube) -> Iterator[None]:
    real_init = yt_dlp.YoutubeDL.__init__

    def init(self: Any, params: Any = None, auto_init: Any = True) -> None:
        options: Any = {**(params or {}), **tube.ydl_params}
        real_init(self, options, auto_init)
        for extractor in (YoutubeIE(), YoutubeTabIE()):
            extractor.tube = tube
            self.add_info_extractor(extractor)

    with (
        mock.patch.object(yt_dlp.YoutubeDL, "__init__", init),
        # (categories, address of the service)
        mock.patch.object(SponsorBlockPP.__init__, "__defaults__", (None, tube.base)),
    ):
        yield


@contextlib.contextmanager
def _loopback_only(problems: list[str]) -> Iterator[None]:
    """Refuse every connection that would leave this machine, and report it."""
    real_lookup, real_connect = socket.getaddrinfo, socket.socket.connect

    def check(host: Any) -> None:
        if host not in (_HOST, "localhost", "::1"):
            problems.append(f"a connection to {host!r} was attempted")
            raise OSError(f"tests may not connect to {host!r}")

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        check(host)
        return real_lookup(host, *args, **kwargs)

    def connect(self: socket.socket, address: Any) -> None:
        if isinstance(address, tuple):  # a plain string is a Unix socket
            check(address[0])
        real_connect(self, address)

    with (
        mock.patch.object(socket, "getaddrinfo", getaddrinfo),
        mock.patch.object(socket.socket, "connect", connect),
        # A developer's proxy would otherwise be asked to fetch from 127.0.0.1.
        mock.patch.dict(os.environ, {"no_proxy": _HOST, "NO_PROXY": _HOST}),
    ):
        yield


@contextlib.contextmanager
def local_tube() -> Iterator[Tube]:
    """Run the stand-in, and complain at the end if the test misused it."""
    problems: list[str] = []
    with _Server(problems) as server:
        serving = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        serving.start()
        tube = Tube(server)
        try:
            with _loopback_only(problems), _extractors_replaced(tube):
                yield tube
        finally:
            server.shutdown()
            serving.join()
    if problems:
        raise HarnessError("; ".join(dict.fromkeys(problems)))
