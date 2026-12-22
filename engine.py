"""Download one link, and say what became of every video behind it.

The window (gui.py) and the command (download.py) both go through
``download_url()``. It never raises, and it calls a video saved only after
looking at the finished file: that yt-dlp returned without an exception says
nothing about what is on disk.
"""

import contextlib
import gc
import glob
import hashlib
import io
import itertools
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, NamedTuple, Protocol

import yt_dlp
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.downloader import external, get_suitable_downloader
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.postprocessor.ffmpeg import (
    FFmpegExtractAudioPP,
    FFmpegFixupPostProcessor,
    FFmpegPostProcessor,
)
from yt_dlp.postprocessor.modify_chapters import ModifyChaptersPP
from yt_dlp.postprocessor.sponsorblock import SponsorBlockPP
from yt_dlp.utils import (
    DownloadCancelled,
    GeoRestrictedError,
    ReExtractInfo,
    prepend_extension,
)

from download import (
    HOW_TO_SIGN_IN,
    MIX_LIMIT,
    SIGN_IN_OPTION,
    SUBTITLE_LANGUAGES,
    SignIn,
    build_ydl_opts,
    is_mix_url,
    read_sign_in,
)


class ItemStatus(StrEnum):
    SAVED = "saved"  # downloaded now, and the whole file is there
    PRESENT = "present"  # it was there before this attempt
    UNAVAILABLE = "unavailable"  # private, deleted or live, in a list: retrying is no use
    FAILED = "failed"  # it did not work, and may on a retry


@dataclass(frozen=True)
class ItemResult:
    status: ItemStatus
    title: str
    url: str  # of the video itself, not of the list it is in
    path: str = ""  # the finished file, for SAVED and PRESENT
    reason: str = ""  # for people to read, for FAILED and UNAVAILABLE
    warnings: tuple[str, ...] = ()
    wants_sign_in: bool = False  # it failed because YouTube asks who is watching


@dataclass(frozen=True)
class UrlReport:
    url: str
    title: str
    items: tuple[ItemResult, ...]
    cancelled: bool = False
    notice: str = ""  # such as "YouTube Mix: only the first 200 videos"


@dataclass(frozen=True)
class DownloadOptions:
    output_dir: str
    format_preset: str = "best"
    subtitles: bool = False
    sponsorblock: bool = False
    playlist: bool = False
    prefer_direct_formats: bool = False
    use_cookies: bool = False


class Events(Protocol):
    """What a front end hears while a link downloads.

    On the thread that called ``download_url()``, except that yt-dlp fetches
    the pieces of a segmented video on threads of its own.
    """

    def video(self, title: str, thumbnail: str) -> None: ...
    def progress(self, data: dict[str, Any]) -> None: ...
    def postprocessing(self, name: str) -> None: ...
    def recording(self, going_on: bool) -> None:
        """A live stream is being recorded, or that has ended.

        A cancel ends it too. What ffmpeg is started for from then on turns the
        recording into what the user asked for, and is not to be ended with it.
        """


# ---------------------------------------------------------------------------
# What to tell the user
# ---------------------------------------------------------------------------

# yt-dlp puts ANSI colour codes into its messages and progress strings.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# yt-dlp appends "please report this issue on https://github.com/yt-dlp/..."
# plus template/update advice; it is noise for users, so drop it.
_REPORT_BOILERPLATE_RE = re.compile(
    r"[;,.]?\s*please report this issue\b.*", re.IGNORECASE | re.DOTALL
)
_ERROR_PREFIX_RE = re.compile(r"^\s*ERROR:\s*(?:\[download\] Got error:\s*)?", re.IGNORECASE)
_MAX_REASON_LEN = 140
_MAX_MESSAGE_LEN = 300

# YouTube says "Video unavailable" for this one too, so it is looked for first.
_RATE_LIMITED_RE = re.compile(r"HTTP Error 429|Too Many Requests|rate-limited", re.IGNORECASE)
# The answers that stay the same however often one asks.
_UNAVAILABLE_RE = re.compile(
    r"private video|video is private|members[- ]only|channel's members"
    r"|video (?:is )?(?:unavailable|not available|no longer available)|has been removed"
    r"|(?:in|from) your (?:country|region|location)",
    re.IGNORECASE,
)

# yt-dlp adds its login advice to whatever YouTube says about signing in. It
# does so for a private video too, where being signed in is rarely enough.
_SIGN_IN_RE = re.compile(
    r"sign in to confirm|not a bot|confirm your age|age-restricted|--cookies-from-browser",
    re.IGNORECASE,
)
# That advice is about options which only yt-dlp's own command has.
_LOGIN_ADVICE_RE = re.compile(r"\s*Use --(?:cookies|username)\b.*", re.DOTALL)
_MEMBERS_RE = re.compile(
    r"private video|video is private|members[- ]only|channel's members", re.IGNORECASE
)
_TURN_ON = f'{HOW_TO_SIGN_IN}, turn on "{SIGN_IN_OPTION}" (--use-cookies), then retry.'


# (hint, pattern) pairs checked in order; specific causes before the generic
# "yt-dlp is broken" class, since that class also matches report boilerplate.
_FRIENDLY_ERRORS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("YouTube is rate-limiting requests. Wait a few minutes, then retry.", _RATE_LIMITED_RE),
    (
        "This video isn't accessible (private, unavailable, or members-only).",
        _UNAVAILABLE_RE,
    ),
    (
        "YouTube changed something and yt-dlp can't handle it yet. Restart the app "
        "to fetch the latest yt-dlp update; if it persists, try again later.",
        re.compile(
            r"an extractor error has occurred|please report this issue"
            r"|the page needs to be reloaded|n challenge solving failed|no video formats found",
            re.IGNORECASE,
        ),
    ),
)


def strip_ansi(text: str) -> str:
    """*text* without the colour codes, which only a terminal can show."""
    return _ANSI_RE.sub("", text)


def _wants_sign_in(msg: str) -> bool:
    return bool(_SIGN_IN_RE.search(msg)) and not _UNAVAILABLE_RE.search(msg)


def _hint(msg: str, use_cookies: bool) -> str | None:
    if _wants_sign_in(msg):
        # With the option on, SignIn.notice() says what to do.
        return "YouTube wants you to sign in for this video." + (
            "" if use_cookies else f" To do that, {_TURN_ON}"
        )
    if _MEMBERS_RE.search(msg) and not use_cookies:
        return (
            "This video isn't accessible (private or members-only). "
            f"If your YouTube account can open it, {_TURN_ON}"
        )
    return next((hint for hint, pattern in _FRIENDLY_ERRORS if pattern.search(msg)), None)


def friendly_error(msg: str, use_cookies: bool = False) -> str:
    """Prefix known yt-dlp failure classes with an actionable hint.

    Unknown messages are returned unchanged. For known classes the result is
    ``"<hint> (Reason: <raw reason>)"`` with yt-dlp's bug-report boilerplate,
    its login advice and leading ``ERROR:`` removed from the reason.
    """
    hint = _hint(msg, use_cookies)
    if hint is None:
        return msg
    for noise in (_REPORT_BOILERPLATE_RE, _LOGIN_ADVICE_RE, _ERROR_PREFIX_RE):
        msg = noise.sub("", msg)
    reason = msg.strip()
    if len(reason) > _MAX_REASON_LEN:
        reason = reason[: _MAX_REASON_LEN - 3].rstrip() + "..."
    return f"{hint} (Reason: {reason})" if reason else hint


def _plain(message: object) -> str:
    """One of yt-dlp's messages as one line of text."""
    return _ERROR_PREFIX_RE.sub("", " ".join(strip_ansi(str(message or "")).split()))


_COUNT_LABELS = {
    ItemStatus.SAVED: "saved",
    ItemStatus.PRESENT: "already there",
    ItemStatus.UNAVAILABLE: "unavailable",
    ItemStatus.FAILED: "failed",
}


def summarise(reports: Sequence[UrlReport]) -> str:
    """What came of *reports*, for the status line: "Saved 37 \u00b7 failed 1".

    A single video gets a sentence with its title, or with the reason it
    failed. Anything else worth knowing follows on lines of its own.
    """
    items = [item for report in reports for item in report.items]
    cancelled = any(report.cancelled for report in reports)
    lines: list[str] = []
    if len(items) == len(reports) == 1 and not cancelled:
        lines.append(_sentence(items[0]))
    else:
        counts = Counter(item.status for item in items)
        text = " \u00b7 ".join(
            f"{label} {counts[status]}" for status, label in _COUNT_LABELS.items() if counts[status]
        )
        if cancelled:
            lines.append(f"Cancelled \u2014 {text}" if text else "Download cancelled.")
        else:
            lines.append(text[:1].upper() + text[1:])
        reasons = {item.reason for item in items if item.status is ItemStatus.FAILED}
        if len(reasons) == 1:
            lines += reasons
        if any(item.reason == _LIVE_IN_A_LIST for item in items):
            lines.append(_LIVE_IN_A_LIST)
    # Once: two links can have the same thing to say.
    lines += dict.fromkeys(line for report in reports for line in report.notice.splitlines())
    warnings = Counter(warning for item in items for warning in item.warnings)
    for warning, videos in warnings.most_common(_MAX_WARNINGS):
        lines.append(f"{warning} ({videos} videos)" if videos > 1 else warning)
    return "\n".join(lines)


_MAX_WARNINGS = 3  # different ones: the status line has to stay readable


def _sentence(item: ItemResult) -> str:
    if item.status is ItemStatus.SAVED:
        return f"Download complete \u2014 {item.title}"
    if item.status is ItemStatus.PRESENT:
        return f"Already there \u2014 {item.title}"
    return item.reason


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def quality_tag(info: Mapping[str, Any]) -> str:
    """The resolution for the file name, as YouTube would call it: "1080p".

    By the smaller side, or an upright 1080x1920 would be called 1920p. Empty
    without a picture, or when its size is unknown.
    """
    height = info.get("height")
    if info.get("vcodec") == "none" or not height:
        return ""
    return f"{min(height, info.get('width') or height)}p"


def _name_the_sound(formats: Iterable[dict[str, Any]]) -> None:
    """Say that the sound of YouTube's HLS streams is AAC, which yt-dlp leaves open.

    With a codec it does not know it makes an MKV, and H.264 with AAC is an MP4.
    """
    for fmt in formats:
        if fmt.get("vcodec") == "none" and fmt.get("ext") == "mp4" and not fmt.get("acodec"):
            fmt["acodec"] = "mp4a"


def _is_h264(info: Mapping[str, Any]) -> bool:
    return str(info.get("vcodec")).startswith(("avc", "h264"))


def _has_content(path: str) -> bool:
    return os.path.isfile(path) and os.path.getsize(path) > 0


def _patiently(action: Callable[[], None]) -> None:
    """Do *action* on a file, giving whoever has it open time to let go of it.

    That can be a virus scanner, or a cancelled download of our own (see
    ``_drop_pieces``) while another thread is collecting garbage: collect()
    then does nothing.
    """
    for pause in (0.05, 0.2, 0.5):
        try:
            action()
            return
        except FileNotFoundError:
            raise
        except OSError:
            time.sleep(pause)
            gc.collect()
    action()


def _remove(path: str) -> None:
    """Delete *path*, if it is there."""
    with contextlib.suppress(FileNotFoundError):
        _patiently(lambda: os.remove(path))


def _is_taken(path: str) -> bool:
    """True if anything is called like *path*, whatever comes after its name."""
    return bool(glob.glob(glob.escape(os.path.splitext(path)[0]) + ".*"))


def _remove_pieces(name: str) -> None:
    """Delete what an unfinished segmented download of the file *name* left.

    The .ytdl file goes last: as long as it is there, the .part beside it is
    known not to be the beginning of a plain file.
    """
    part = f"{name}.part"
    for path in (part, *glob.glob(glob.escape(part) + "-Frag*"), f"{name}.ytdl"):
        _remove(path)


def _claim(path: str) -> Callable[[], None] | None:
    """Keep other copies of the app off the video that ends up at *path*.

    There is one window, but the command can run beside it, and both would
    write to the same unfinished files. Returns what gives the video free
    again, or None if another copy has it.

    One byte of a file in the temporary folder stands for each video. So
    nothing is left beside it, and the claim of a copy that crashed ends with
    it. Where that file cannot be used, a download without a claim is better
    than none.
    """
    name = os.path.normcase(os.path.abspath(path))
    digest = hashlib.sha256(name.encode("utf-8", "surrogatepass")).digest()
    offset = int.from_bytes(digest[:4], "big") >> 1  # msvcrt takes 31 bits
    try:
        file = os.path.join(tempfile.gettempdir(), "yt-downloader-claims.lock")
        handle = os.open(file, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return lambda: None

    def release() -> None:
        with contextlib.suppress(OSError):
            _lock_byte(handle, offset, False)
        os.close(handle)

    try:
        _lock_byte(handle, offset, True)
    except (BlockingIOError, PermissionError):  # what lockf and locking() say of a taken byte
        os.close(handle)
        return None
    except OSError:  # say, a folder on a network that has no locks
        pass
    return release


def _lock_byte(handle: int, offset: int, lock: bool) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(handle, offset, os.SEEK_SET)
        msvcrt.locking(handle, msvcrt.LK_NBLCK if lock else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        flags = fcntl.LOCK_EX | fcntl.LOCK_NB if lock else fcntl.LOCK_UN
        fcntl.lockf(handle, flags, 1, offset)


# ---------------------------------------------------------------------------
# yt-dlp
# ---------------------------------------------------------------------------

# After the last attempt; those before it end in "Retrying".
_BROKE_OFF_RE = re.compile(r"Incomplete data received.*Giving up", re.IGNORECASE | re.DOTALL)
_SPONSOR_STEPS = (SponsorBlockPP, ModifyChaptersPP)
_CLAIMED = "Another copy of the app is already downloading this video."
_LIST_BROKE_OFF = (
    "YouTube stopped listing early, so videos may be missing. Retry to get the rest. "
    "If this keeps happening, YouTube is not listing the rest."
)
_LIST_WITH_PLAYLISTS_OFF = (
    'This link leads to a playlist or channel. Turn on "Download Playlist" (--playlist) '
    "to download its videos."
)


class _Target(NamedTuple):
    """What an error is about."""

    title: str
    url: str
    listed: bool = False  # one of the videos of a playlist


class _Problem(NamedTuple):
    message: str
    unavailable: bool


# A live stream is recorded into an MP4 made of fragments, each complete in
# itself: what was recorded can be played however the recording ended. yt-dlp's
# own choice, MPEG-TS, holds no VP9, and a plain MP4 is lost without its end.
# The header waits for the first fragment (delay_moov): what a player needs to
# know about AAC only comes with the sound itself.
_FRAGMENTED = ["-movflags", "+frag_keyframe+empty_moov+delay_moov+default_base_moof"]
_FRAGMENTED += ["-flush_packets", "1"]
# A fragment begins with a whole picture. Sound alone would stay in memory.
_EVERY_2_SECONDS = ["-frag_duration", "2000000"]
_ADTS_TO_MP4 = ["-bsf:a", "aac_adtstoasc"]
# That ffmpeg gets. It does not listen while it waits for the next segment, which
# with YouTube is up to 5. A closing window waits for 10.
_STOP_SECONDS = 7.0
_STOPPED = "The recording was stopped here."
_STREAM_ENDED = "The recording ends here: the stream was over, or the connection to it was lost."
_LIVE_IN_A_LIST = "Live streams are left out of a list. To record one, paste its own link."


def _ask_to_stop(process: Any) -> None:
    """Have ffmpeg finish its file. Windows does not play it without its end."""
    with contextlib.suppress(OSError, ValueError, AttributeError):  # it has ended by itself
        os.write(process.stdin.fileno(), b"q")


def _end(process: Any) -> None:
    """Kill ffmpeg, and what it started: the one that Chocolatey and Scoop put on
    PATH only starts the real one, which would go on recording."""
    if sys.platform == "win32":
        taskkill = os.path.join(
            os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe"
        )
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [taskkill, "/T", "/F", "/PID", str(process.pid)],
                capture_output=True,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
    process.kill()


def _has_fragment(path: str) -> bool:
    try:
        with open(path, "rb") as file:
            return b"moof" in file.read(1 << 16)
    except OSError:
        return False


def _has_end(path: str) -> bool:
    """Whether ffmpeg finished the recording: its last box says how long the index is."""
    try:
        with open(path, "rb") as file:
            file.seek(-16, os.SEEK_END)
            return file.read(8)[4:] == b"mfro"
    except OSError:
        return True  # nothing that could be mended


# What EngineYDL replaces in yt-dlp. A method that yt-dlp renames would never be
# called again, without any error, so self_test() looks for each of them.
_REPLACED = (
    "dl",
    "process_ie_result",
    "process_info",
    "process_subtitles",
    "report_warning",
    "run_pp",
    "trouble",
    "urlopen",
)


class EngineYDL(yt_dlp.YoutubeDL):
    """yt-dlp, reporting on every video instead of on the run as a whole.

    All of it runs inside one ``extract_info()``, because only there can yt-dlp
    look a video up again in the middle of it, which ``dl()`` asks for when an
    address has expired. With ``ignoreerrors`` it also carries on after an
    error, as a playlist needs, but without telling anyone. So errors are
    picked up in ``trouble()``, which all of them pass through.

    The methods of yt-dlp replaced here (``_REPLACED``) pass on arguments they
    do not know: the app updates yt-dlp by itself.
    """

    def __init__(
        self,
        url: str,
        options: DownloadOptions,
        events: Events,
        cancel: threading.Event,
        cookies: YoutubeDLCookieJar | None = None,
    ) -> None:
        if cookies is not None:
            # A cached property: this takes the place of reading them.
            self.cookiejar = cookies
        # First, because yt-dlp's own __init__ can already report something.
        self.items: list[ItemResult] = []
        self._options = options
        self._events = events
        self._cancel = cancel
        self._link = self._target = _Target(url, url)
        self._list_title: str | None = None  # None: not a list
        self._problems: list[_Problem] = []  # with the current target
        self._warnings: list[str] = []  # about the current video
        self._present = False  # the current video was there before
        self._new_subtitles = False  # were saved for it
        self._live = False  # it is being broadcast
        self._recorded = False  # it was, and the recording has ended
        self._release: Callable[[], None] | None = None  # the claim on it
        self._broke_off = False  # the list, before its end
        self._looked_up_again: set[str] = set()  # videos whose address had expired
        self._begun: dict[str, Any] = {}  # by file name, what that address led to
        self._in_pieces: set[str] = set()  # files that cannot be resumed
        self._to_mp3 = options.format_preset == "audio"
        self._limit = MIX_LIMIT if options.playlist and is_mix_url(url) else None
        super().__init__(
            build_ydl_opts(  # type: ignore[arg-type]
                options.output_dir,
                progress_hooks=[self._on_progress],
                postprocessor_hooks=[self._on_postprocessing],
                quiet=True,
                format_preset=options.format_preset,
                subtitles=options.subtitles,
                sponsorblock=options.sponsorblock,
                playlist=options.playlist,
                prefer_direct_formats=options.prefer_direct_formats,
                playlist_limit=self._limit,
            )
        )

    def finish(self, cancelled: bool) -> UrlReport:
        """The report, once ``extract_info()`` is over, however it ended."""
        cancelled = cancelled or (self._cancel.is_set() and not self.items)
        if cancelled:
            self._problems.clear()
            _forget_missing_ffmpeg()
        self._settle()
        self._let_go()
        if self._broke_off and not cancelled:
            self._target = _Target(self._list_title or self._link.title, self._link.url)
            self.add_problem(_LIST_BROKE_OFF)
            self._settle()
        if not self.items and not cancelled:
            self.add_problem(
                "There are no videos at this link."
                if self._options.playlist or self._list_title is None
                else _LIST_WITH_PLAYLISTS_OFF
            )
            self._settle()
        notice = ""
        if self._limit is not None and len(self.items) >= self._limit:
            notice = f"YouTube Mix: only the first {self._limit} videos"
        title = self._list_title or (self.items[0].title if self.items else self._link.title)
        return UrlReport(self._link.url, title, tuple(self.items), cancelled, notice)

    def add_problem(self, message: object, unavailable: bool = False) -> None:
        text = _plain(message)
        if _UNAVAILABLE_RE.search(text) and not _RATE_LIMITED_RE.search(text):
            unavailable = True
        self._problems.append(_Problem(text or "Unexpected error occurred", unavailable))

    def _settle(self) -> None:
        """Make the problems with the current target its result, if it has any."""
        if not self._problems:
            return
        problem = self._problems[0]  # the others follow from it
        gone = problem.unavailable and self._target.listed
        self.items.append(
            ItemResult(
                ItemStatus.UNAVAILABLE if gone else ItemStatus.FAILED,
                self._target.title,
                self._target.url,
                reason=friendly_error(problem.message, self._options.use_cookies)[
                    :_MAX_MESSAGE_LEN
                ],
                wants_sign_in=_wants_sign_in(problem.message),
            )
        )
        self._problems.clear()

    # -- cancelling ---------------------------------------------------------

    def _stop_if_cancelled(self) -> None:
        # DownloadCancelled, because yt-dlp lets only that through everywhere.
        # It takes a DownloadError for a segment it can skip.
        # Cancel is also how a recording ends, which is then seen through.
        if self._cancel.is_set() and not self._recorded:
            raise DownloadCancelled("Cancelled by user")

    def _wait_for_youtube(self, formats: Sequence[Any]) -> None:
        """Wait until YouTube lets the video be fetched, some seconds after its page.

        yt-dlp does this too, but it sleeps through a cancel. After this it has
        nothing left to wait for.
        """
        start = max(fmt.get("available_at") or 0 for fmt in formats)
        while (left := start - time.time()) > 0:
            self._stop_if_cancelled()
            time.sleep(min(left, 0.1))

    def urlopen(self, req: Any, *args: Any, **kwargs: Any) -> Any:
        self._stop_if_cancelled()
        return super().urlopen(req, *args, **kwargs)

    def _on_progress(self, data: dict[str, Any]) -> None:
        # Not once the file is complete: then it is better kept than lost.
        if data.get("status") == "downloading":
            self._stop_if_cancelled()
        self._events.progress(data)

    def _on_postprocessing(self, data: dict[str, Any]) -> None:
        name = str(data.get("postprocessor") or "ffmpeg")
        # Not after a step, which would lose what it made, and not before
        # MoveFiles, which only checks that the file is in its place.
        if data.get("status") == "started" and name != "MoveFiles":
            self._stop_if_cancelled()
            self._events.postprocessing(name)

    # -- errors -------------------------------------------------------------

    def trouble(
        self,
        message: Any = None,
        tb: Any = None,
        is_error: bool = True,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        if is_error:
            # What fails after a cancel fails because of it, like an ffmpeg
            # that was ended halfway.
            self._stop_if_cancelled()
            self.add_problem(message, isinstance(sys.exception(), GeoRestrictedError))
        super().trouble(message, tb, is_error, *args, **kwargs)

    def report_warning(self, message: Any, *args: Any, **kwargs: Any) -> None:
        # The only sign that a page of the list did not come: yt-dlp gives up on
        # it and takes the list for finished. Before the list has begun, or from
        # one of its videos, it is about something that yt-dlp can do without.
        reading_list = self._list_title is not None and not self._target.listed
        if reading_list and _BROKE_OFF_RE.search(str(message)):
            self._broke_off = True
        super().report_warning(message, *args, **kwargs)

    # -- one video after the other ------------------------------------------

    def process_ie_result(
        self,
        ie_result: Any,
        download: bool = True,
        extra_info: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Keep track of which video of a list the errors are about."""
        kind = ie_result.get("_type", "video")
        if kind in ("playlist", "multi_video") and self._list_title is None:
            self._list_title = str(ie_result.get("title") or self._link.title)
        if kind not in ("url", "url_transparent"):
            _name_the_sound(ie_result.get("formats") or ())
            return super().process_ie_result(ie_result, download, extra_info, *args, **kwargs)
        self._settle()
        url = str(ie_result.get("url") or self._link.url)
        listed = "playlist" in (extra_info or {})
        self._target = _Target(str(ie_result.get("title") or url), url, listed)
        result = super().process_ie_result(ie_result, download, extra_info, *args, **kwargs)
        self._settle()
        self._target = self._link
        return result

    def process_info(self, info_dict: Any, *args: Any, **kwargs: Any) -> None:
        """Download one video, then look for the file."""
        self._stop_if_cancelled()
        url = str(info_dict.get("webpage_url") or self._target.url)
        title = str(info_dict.get("title") or url)
        self._target = _Target(title, url, self._target.listed)
        if info_dict.get("is_live") and self._target.listed:
            # It would go on until the disk is full, and nothing after it be saved.
            self.add_problem(_LIVE_IN_A_LIST, unavailable=True)
            self._settle()
            return
        self._warnings.clear()
        self._new_subtitles = False
        self._events.video(title, str(info_dict.get("thumbnail") or ""))
        if self._options.subtitles:
            self._name_missing_subtitles(info_dict)

        self._live, self._recorded = bool(info_dict.get("is_live")), False
        if self._live:
            info_dict["ext"] = "mp4"  # what _record() makes, whatever yt-dlp would merge into
        planned, final = self._name_files(info_dict)
        self._let_go()  # of the video before this one
        self._release = _claim(final)
        if self._release is None:
            self.add_problem(_CLAIMED)
            self._settle()
            return
        self._present = _has_content(final)
        if os.path.isfile(planned) and not _has_content(planned):
            _remove(planned)  # yt-dlp would take it for the finished video
        params: Any = self.params
        extra: dict[str, Any] = {}
        if self._present and self._to_mp3:
            # yt-dlp looks for the file it downloads, which is gone once it has
            # been converted, and would do both again.
            extra["skip_download"] = True
        elif self._live:
            extra["hls_use_mpegts"] = False
            sound = str(info_dict.get("acodec") or "aac").split(".")[0]
            extra["external_downloader_args"] = {
                "ffmpeg_o": [
                    *_FRAGMENTED,
                    *(_EVERY_2_SECONDS if info_dict.get("vcodec") == "none" else []),
                    *(_ADTS_TO_MP4 if sound in ("aac", "mp4a") else []),
                ]
            }
        params.update(extra)
        try:
            super().process_info(info_dict, *args, **kwargs)
        finally:
            for name in extra:
                del params[name]

        made = str(info_dict.get("filepath") or planned)
        if self._to_mp3 and self._recorded and not made.endswith(".mp3"):
            # It could not be converted, and is worth keeping as it is.
            sound_only = info_dict.get("vcodec") == "none"
            final = os.path.splitext(final)[0] + (".m4a" if sound_only else ".mp4")
        if self._to_mp3 and not (self._present or self._problems) and _has_content(made):
            _patiently(lambda: os.replace(made, final))
        if not self._problems and not _has_content(final):
            self.add_problem("The download ended without a file.")
        if self._problems:
            self._settle()
        else:
            if self._present and self._options.sponsorblock:
                # It may never have been cut: a cancel at that step keeps the video.
                self._warnings.append(
                    "Sponsor segments are only cut out of new downloads"
                    + (", so the new subtitles may not match" if self._new_subtitles else "")
                    + ". To have a video cut that is already there, delete its file first."
                )
            status = ItemStatus.PRESENT if self._present else ItemStatus.SAVED
            self.items.append(ItemResult(status, title, url, final, warnings=tuple(self._warnings)))
        self._let_go()
        self._recorded = False  # from here on a cancel is one again

    def _name_files(self, info_dict: Any) -> tuple[str, str]:
        """(what yt-dlp downloads to, what is left in the end)

        A recording never gets the name of another file: it is not the whole
        video, and the next one is not the same.
        """
        tag = "" if self._to_mp3 else quality_tag(info_dict)
        if self._live:
            tag = f"{tag} live".strip()
        elif self._options.format_preset == "mp4" and _is_h264(info_dict):
            # Or it would be taken for the AV1 that "best" saved.
            tag = f"{tag} H264".strip()
        for number in itertools.count(1):
            info_dict["quality_tag"] = tag if number == 1 else f"{tag} ({number})"
            planned = final = self.prepare_filename(info_dict) or ""
            if self._to_mp3:
                # The name the subtitles go by. ffmpeg writes to the one it is
                # given from the start, so an MP3 gets this one only when it is
                # complete.
                base = self.prepare_filename(info_dict, "subtitle") or ""
                final = os.path.splitext(base)[0] + ".mp3"
            if not (self._live and _is_taken(final)):
                break
        return planned, final

    def _let_go(self) -> None:
        """Finish with the files of the current video, however it went."""
        self._drop_pieces()
        if self._release is not None:
            self._release()
            self._release = None

    # -- fetching a file ----------------------------------------------------

    def dl(self, name: str, info: Any, subtitle: bool = False, *args: Any, **kwargs: Any) -> Any:
        """Fetch one file, and tell an error that costs the video from the rest.

        A segmented download is never resumed, only a plain one. yt-dlp notes
        how far it got before the data is certain to be on disk, so a resumed
        file can lack a segment and still count as complete.
        """
        formats = info.get("requested_formats") or [info]
        self._wait_for_youtube(formats)
        names = [fmt["filepath"] for fmt in formats if fmt.get("filepath")] or [name]
        downloader: Any = get_suitable_downloader(info, self.params)
        in_pieces = subtitle or (downloader is not None and issubclass(downloader, FragmentFD))
        if in_pieces and self._live and issubclass(downloader, external.FFmpegFD):
            return self._record(name, info, *args, **kwargs)
        this = [(fmt.get("format_id"), fmt.get("filesize")) for fmt in formats]
        for each in names:
            if in_pieces or os.path.exists(f"{each}.ytdl"):
                _remove_pieces(each)
            elif self._begun.pop(each, this) != this:
                # Looked up again, it is another file, with the same name.
                _remove(f"{each}.part")
        if in_pieces:
            self._in_pieces.update(names)

        before = len(self._problems)
        try:
            result: Any = super().dl(name, info, subtitle, *args, **kwargs)
        except DownloadCancelled:
            raise
        except Exception as exc:
            if subtitle:
                self.add_problem(exc)
                result = (False, True)
            elif self._may_have_expired(exc):
                self._begun = dict.fromkeys(names, this)
                raise ReExtractInfo("The address of the video has expired", expected=True) from exc
            else:
                raise

        reported = [problem.message for problem in self._problems[before:]]
        if subtitle:
            # An extra: without them the video is still worth having.
            del self._problems[before:]
            if result[0]:
                self._new_subtitles = True
            else:
                self._warn_of_subtitles(name, reported)
        elif result[0] and all(map(os.path.isfile, names)):
            # Say, a segment that a virus scanner kept from being deleted.
            del self._problems[before:]
            self._warnings += reported
        if result[0] and not reported:
            self._in_pieces.difference_update(names)
        return result

    def _record(self, name: str, info: Any, *args: Any, **kwargs: Any) -> Any:
        """Record a live stream until it ends or the user ends it, and keep it."""
        engine, part = self, f"{name}.part"
        killed: list[str] = []

        class Recorder(external.Popen):  # type: ignore[name-defined, misc]
            """The ffmpeg that records. yt-dlp waits for its end, however long."""

            def terminate(self) -> None:
                _ask_to_stop(self)  # as wait() does, for a window that ends everything

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:
                    return int(super().wait(timeout))
                patience = None
                while True:
                    try:
                        if engine._cancel.is_set() and patience is None:
                            _ask_to_stop(self)
                            patience = time.monotonic() + _STOP_SECONDS
                        elif patience is not None and time.monotonic() > patience:
                            _end(self)  # it hangs on a connection, say
                            killed.append(name)
                        code = int(super().wait(0.2))
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    except KeyboardInterrupt:  # Ctrl+C, which ends the command otherwise
                        engine._cancel.set()
                if killed:  # Windows takes a moment to close what it had open
                    with contextlib.suppress(OSError):
                        _patiently(lambda: os.rename(part, part))
                if not _has_fragment(part):
                    return code or 1
                if not engine._recorded:
                    engine._recorded = True
                    # Not by patience: the window may have ended it before this saw the cancel.
                    stopped = engine._cancel.is_set()
                    engine._warnings.append(_STOPPED if stopped else _STREAM_ENDED)
                    engine._events.recording(False)
                return 0

        module: Any = external
        popen = module.Popen
        module.Popen = Recorder
        self._events.recording(True)
        try:
            result: Any = super().dl(name, info, False, *args, **kwargs)
        finally:
            module.Popen = popen
            if not self._recorded:
                self._in_pieces.add(name)  # nothing in it to keep
        if self._recorded and not _has_end(name):
            self._mend(name)
        return result

    def _mend(self, path: str) -> None:
        """Give a recording the end that ffmpeg did not write: it was killed, or lost
        the connection, after which ffmpeg 9 just stops.

        Other players do without, but not the one of Windows.
        """
        mended = prepend_extension(path, "temp")
        self._events.postprocessing("VideoRemuxer")  # what yt-dlp calls such a step
        try:
            ffmpeg = FFmpegPostProcessor(self)
            ffmpeg.run_ffmpeg(path, mended, list(ffmpeg.stream_copy_opts(ext="mp4")))
            _patiently(lambda: os.replace(mended, path))
        except (Exception, KeyboardInterrupt):  # then it stays as it is
            with contextlib.suppress(OSError):
                _remove(mended)

    def _may_have_expired(self, exc: Exception) -> bool:
        """YouTube's addresses are good for some hours, and then answer 403.

        So can a video that is refused for good: it is looked up again once.
        yt-dlp then resumes the file, as it does when the user tries again.
        """
        if not isinstance(exc, HTTPError) or exc.status != 403:
            return False
        first = self._target.url not in self._looked_up_again
        self._looked_up_again.add(self._target.url)
        return first

    def _drop_pieces(self) -> None:
        if not self._in_pieces:
            return
        # The frames of a cancelled download refer to each other, and until
        # they are collected they hold its file open.
        gc.collect()
        for name in self._in_pieces:
            with contextlib.suppress(OSError):  # dl() tries again
                _remove_pieces(name)
        self._in_pieces.clear()

    # -- extras: subtitles and SponsorBlock ---------------------------------

    def process_subtitles(
        self,
        video_id: str,
        normal_subtitles: Any,
        automatic_captions: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Choose one source for each language.

        Real subtitles, or else the automatic captions, or else a translation
        by YouTube of the real ones in another language. That is listed as
        "ar-en", Arabic from English, and is given the plain code here. So is a
        real track the uploader gave a name, listed as "en-j3PyPqV-e1s", if
        there is no other: the options ask for languages and regions only.
        """
        subtitles = dict(normal_subtitles or {})
        real = list(subtitles)
        spoken = {_language(track) for track in real}
        captions = dict(automatic_captions or {})
        wanted = self.params.get("subtitleslangs") or ()
        for code in spoken.intersection(SUBTITLE_LANGUAGES):
            tracks = [track for track in real if _language(track) == code]
            if not any(re.fullmatch(lang, key, re.I) for lang in wanted for key in tracks):
                subtitles[code] = subtitles[tracks[0]]
        automatic = {key: value for key, value in captions.items() if _language(key) not in spoken}
        # From English if possible, as most translations are made from it.
        sources = sorted(real, key=lambda track: _language(track) != "en")
        for code in SUBTITLE_LANGUAGES:
            translated = [f"{code}-{track}" for track in sources if f"{code}-{track}" in captions]
            if code not in spoken and translated:
                automatic.setdefault(code, captions[translated[0]])
        return super().process_subtitles(video_id, subtitles, automatic, *args, **kwargs)

    def _warn_of_subtitles(self, name: str, reported: list[str]) -> None:
        code = _language(name.split(".")[-2])  # "Title [id].en-US.srt"
        why = f" ({reported[0]})" if reported else ""
        language = SUBTITLE_LANGUAGES.get(code, code)
        self._warnings.append(f"The {language} subtitles could not be downloaded{why}")

    def _name_missing_subtitles(self, info_dict: Any) -> None:
        found = {_language(key) for key in info_dict.get("requested_subtitles") or ()}
        for code, name in SUBTITLE_LANGUAGES.items():
            if code not in found:
                self._warnings.append(f"There are no {name} subtitles")

    def run_pp(self, pp: Any, infodict: Any, *args: Any, **kwargs: Any) -> Any:
        if (self._present or self._live) and isinstance(pp, _SPONSOR_STEPS):
            # The file may be cut already, or be just as the user wants it. And
            # nobody has marked anything in what is only being broadcast.
            return infodict
        path = str(infodict.get("filepath") or "")
        try:
            return super().run_pp(pp, infodict, *args, **kwargs)
        except BaseException as exc:
            if path:
                with contextlib.suppress(OSError):
                    _undo(pp, path, self._recorded)
            if self._recorded:  # which nobody can download again
                self._warnings.append("It could not be converted, and is kept as it was recorded.")
                return infodict
            if (
                isinstance(pp, _SPONSOR_STEPS)
                and isinstance(exc, Exception)
                and not isinstance(exc, DownloadCancelled)
            ):
                self._stop_if_cancelled()
                self._warnings.append(f"The sponsor segments were not removed: {_plain(exc)}")
                return infodict
            raise


def _language(key: str) -> str:
    """The language of a subtitle track: "en" for "en-US"."""
    return key.split("-")[0].lower()


def _undo(pp: Any, path: str, keep: bool) -> None:
    """Delete what the step *pp* left behind when it did not finish *path*."""
    unfinished = prepend_extension(path, "temp")
    _remove(unfinished)
    _remove(f"{unfinished}.concat")
    if isinstance(pp, FFmpegExtractAudioPP):
        base, ext = os.path.splitext(path)
        if ext != ".mp3":  # or it is the source itself
            _remove(f"{base}.mp3")
    elif isinstance(pp, FFmpegFixupPostProcessor) and not keep:
        # yt-dlp repairs only what it has just downloaded. If the file stayed,
        # a retry would find it and leave it as it is.
        _remove(path)
    elif isinstance(pp, ModifyChaptersPP):
        # It moves the original aside before it puts the shorter one in place.
        original = prepend_extension(path, "uncut")
        if os.path.exists(path):
            _remove(original)
        elif os.path.exists(original):
            os.replace(original, path)


def _forget_missing_ffmpeg() -> None:
    """Let yt-dlp look for ffmpeg again after a cancel.

    Cancelling ends whatever ffmpeg is doing. If that was telling yt-dlp its
    version, yt-dlp has noted that there is none, for as long as the app runs.
    """
    versions: dict[Any, Any] = getattr(FFmpegPostProcessor, "_version_cache", {})
    for path in [path for path, version in versions.items() if path and not version]:
        del versions[path]


def download_url(
    url: str,
    options: DownloadOptions,
    events: Events,
    cancel: threading.Event,
    sign_in: SignIn | None = None,
) -> UrlReport:
    """Download everything behind *url* that *options* ask for. Never raises.

    Setting *cancel* ends it at the next request, block of data or step. What
    was finished until then is in the report.

    *sign_in* is for a caller with several links, who reads it once for all of
    them. Without the option it is not used, and no browser is looked at.
    """
    if not options.use_cookies:
        return _download(url, options, events, cancel, None)
    if sign_in is None:
        sign_in = read_sign_in(cancel)
    report = _download(url, options, events, cancel, sign_in.cookies)
    if report.cancelled:
        return report
    notice = sign_in.notice(refused=any(item.wants_sign_in for item in report.items))
    return replace(report, notice=f"{report.notice}\n{notice}".strip())


def _download(
    url: str,
    options: DownloadOptions,
    events: Events,
    cancel: threading.Event,
    cookies: YoutubeDLCookieJar | None,
) -> UrlReport:
    if cancel.is_set():
        return UrlReport(url, url, (), cancelled=True)
    try:
        os.makedirs(options.output_dir, exist_ok=True)
    except OSError as exc:
        return _nothing_but(url, f"Cannot create folder '{options.output_dir}': {exc}")

    ydl: EngineYDL | None = None
    cancelled = False
    try:
        with EngineYDL(url, options, events, cancel, cookies) as ydl:
            ydl.extract_info(url)
    except (DownloadCancelled, KeyboardInterrupt):
        cancelled = True
    except Exception as exc:
        if ydl is None:
            return _nothing_but(url, _plain(exc) or type(exc).__name__)
        ydl.add_problem(exc)
    # Only out here, with the exception gone, can its files be closed.
    if ydl is None:
        return UrlReport(url, url, (), cancelled=True)
    try:
        return ydl.finish(cancelled)
    except Exception as exc:
        failed = _nothing_but(url, _plain(exc) or type(exc).__name__)
        return UrlReport(url, url, (*ydl.items, *failed.items), cancelled)


def _nothing_but(url: str, reason: str) -> UrlReport:
    reason = friendly_error(reason)[:_MAX_MESSAGE_LEN]
    return UrlReport(url, url, (ItemResult(ItemStatus.FAILED, url, url, reason=reason),))


# ---------------------------------------------------------------------------
# After an update of yt-dlp
# ---------------------------------------------------------------------------


class _Nobody:
    """Events for nobody to hear."""

    def video(self, title: str, thumbnail: str) -> None:
        del title, thumbnail

    def progress(self, data: dict[str, Any]) -> None:
        del data

    def postprocessing(self, name: str) -> None:
        del name

    def recording(self, going_on: bool) -> None:
        del going_on


@contextlib.contextmanager
def _serving(body: bytes) -> Iterator[str]:
    """Serve *body* as /video.mp4, and nothing else, to this machine only."""
    import socketserver
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            found = self.path == "/video.mp4"
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body) if found else 0))
            self.end_headers()
            self.wfile.write(body if found else b"")

        def log_message(self, *args: Any) -> None:
            del args

    # Not HTTPServer, which looks up the machine's name and can wait for that.
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()


def self_test() -> None:
    """Raise RuntimeError unless this yt-dlp does what is asked of it above.

    updater.py runs it in a new interpreter after every update, and undoes an
    update that fails. It downloads a small file from this machine to itself,
    which goes through nearly all of it, and then one that is not there, whose
    error has to arrive. Nothing leaves the machine. Where not even plain
    Python can do that (a firewall, a full disk) yt-dlp is not to blame, and
    the test is left out.
    """
    # The sign-in is put in the place of "cookiejar", which is no method.
    used = (*_REPLACED, "cookiejar")
    gone = [name for name in used if not hasattr(yt_dlp.YoutubeDL, name)]
    gone += [name for name in ("FFmpegFD", "Popen") if not hasattr(external, name)]
    if gone:
        raise RuntimeError(f"yt-dlp no longer has {', '.join(gone)}")

    # For yt-dlp: a proxy could not reach this machine. The process that runs
    # this does nothing else.
    os.environ["no_proxy"] = "127.0.0.1"
    for pause in (0.5, 2, None):
        try:
            _try_downloads()
            return
        except OSError as exc:
            print(f"download not checked: {exc!r}", file=sys.stderr)
            return
        except RuntimeError:
            # Undoing an update is worth being sure: a virus scanner can hold
            # the file for longer than yt-dlp tries to rename it.
            if pause is None:
                raise
            time.sleep(pause)


def _try_downloads() -> None:
    """One attempt of self_test(). OSError: this machine is not up to it."""
    import urllib.request

    body = bytes(range(256)) * 64
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    said = io.StringIO()  # yt-dlp's own words, only of use in a failure
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder,
        _serving(body) as address,
    ):
        with direct.open(f"{address}/video.mp4", timeout=10) as answer:
            pathlib.Path(folder, "without yt-dlp").write_bytes(answer.read())
        options, never = DownloadOptions(folder), threading.Event()
        with contextlib.redirect_stderr(said):
            saved, missing = (
                download_url(f"{address}/{name}.mp4", options, _Nobody(), never).items[0]
                for name in ("video", "missing")
            )
        content = pathlib.Path(saved.path).read_bytes() if saved.path else b""
    if saved.status is not ItemStatus.SAVED or content != body:
        raise RuntimeError(f"A download failed: {saved}\n{said.getvalue()}")
    if missing.status is not ItemStatus.FAILED or "404" not in missing.reason:
        raise RuntimeError(f"The error 404 did not arrive: {missing}\n{said.getvalue()}")
