"""Download one link, and say what became of every video behind it.

The window (gui.py) and the command (download.py) both go through
``download_url()``. It never raises, and it calls a video saved only after
looking at the finished file: that yt-dlp returned without an exception says
nothing about what is on disk.
"""

import contextlib
import gc
import glob
import os
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, NamedTuple, Protocol

import yt_dlp
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.postprocessor.ffmpeg import (
    FFmpegExtractAudioPP,
    FFmpegFixupPostProcessor,
    FFmpegPostProcessor,
)
from yt_dlp.postprocessor.modify_chapters import ModifyChaptersPP
from yt_dlp.postprocessor.sponsorblock import SponsorBlockPP
from yt_dlp.utils import (
    MEDIA_EXTENSIONS,
    DownloadCancelled,
    GeoRestrictedError,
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
    UNAVAILABLE = "unavailable"  # private or deleted, in a list: retrying is no use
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


def _has_content(path: str) -> bool:
    return os.path.isfile(path) and os.path.getsize(path) > 0


def _mp3_beside(path: str) -> str:
    return os.path.splitext(path)[0] + ".mp3"


def _is_converted(source: str) -> bool:
    """True if the MP3 made from *source* is there and complete.

    ffmpeg writes straight to the final name, so a conversion that was cut off
    leaves an MP3 as well. But yt-dlp deletes the source only after a good
    one: as long as any source is left, the MP3 cannot be trusted.
    """
    mp3 = _mp3_beside(source)
    base = os.path.splitext(source)[0]
    extensions = {*MEDIA_EXTENSIONS.audio, *MEDIA_EXTENSIONS.video} - {"mp3"}
    return _has_content(mp3) and not any(os.path.exists(f"{base}.{ext}") for ext in extensions)


def _remove(path: str) -> None:
    """Delete *path* if it is there, giving a virus scanner time to let go."""
    for pause in (0.05, 0.2, 0.5, None):
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if pause is None:
                raise
            time.sleep(pause)


def _remove_pieces(name: str) -> None:
    """Delete what an unfinished segmented download of the file *name* left.

    The .ytdl file goes last: as long as it is there, the .part beside it is
    known not to be the beginning of a plain file.
    """
    part = f"{name}.part"
    for path in (part, *glob.glob(glob.escape(part) + "-Frag*"), f"{name}.ytdl"):
        _remove(path)


# ---------------------------------------------------------------------------
# yt-dlp
# ---------------------------------------------------------------------------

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


class EngineYDL(yt_dlp.YoutubeDL):
    """yt-dlp, reporting on every video instead of on the run as a whole.

    All of it runs inside one ``extract_info()``, because that is where
    yt-dlp's own recovery lives: it starts a video over when its addresses
    have expired. With ``ignoreerrors`` it also carries on after an error, as
    a playlist needs, but without telling anyone. So errors are picked up in
    ``trouble()``, which all of them pass through.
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
        self._only_warn = False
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
        self._drop_pieces()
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
        if self._cancel.is_set():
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

    def urlopen(self, req: Any) -> Any:
        self._stop_if_cancelled()
        return super().urlopen(req)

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

    def trouble(self, message: Any = None, tb: Any = None, is_error: bool = True) -> None:
        if is_error:
            # What fails after a cancel fails because of it, like an ffmpeg
            # that was ended halfway.
            self._stop_if_cancelled()
            if self._only_warn:
                self._warnings.append(_plain(message))
                is_error = False
            else:
                self.add_problem(message, isinstance(sys.exception(), GeoRestrictedError))
        super().trouble(message, tb, is_error)

    def report_warning(self, message: Any, only_once: bool = False) -> None:
        if self._only_warn:
            self._warnings.append(_plain(message))
        super().report_warning(message, only_once)

    # -- one video after the other ------------------------------------------

    def process_ie_result(
        self, ie_result: Any, download: bool = True, extra_info: Any = None
    ) -> Any:
        """Keep track of which video of a list the errors are about."""
        kind = ie_result.get("_type", "video")
        if kind in ("playlist", "multi_video") and self._list_title is None:
            self._list_title = str(ie_result.get("title") or self._link.title)
        if kind not in ("url", "url_transparent"):
            return super().process_ie_result(ie_result, download, extra_info)
        self._settle()
        url = str(ie_result.get("url") or self._link.url)
        listed = "playlist" in (extra_info or {})
        self._target = _Target(str(ie_result.get("title") or url), url, listed)
        result = super().process_ie_result(ie_result, download, extra_info)
        self._settle()
        self._target = self._link
        return result

    def process_info(self, info_dict: Any) -> None:
        """Download one video, then look for the file."""
        self._stop_if_cancelled()
        url = str(info_dict.get("webpage_url") or self._target.url)
        title = str(info_dict.get("title") or url)
        self._target = _Target(title, url, self._target.listed)
        self._warnings.clear()
        self._events.video(title, str(info_dict.get("thumbnail") or ""))
        if self._options.subtitles:
            self._name_missing_subtitles(info_dict)

        info_dict["quality_tag"] = quality_tag(info_dict)
        planned = self.prepare_filename(info_dict) or ""
        if os.path.isfile(planned) and not _has_content(planned):
            _remove(planned)  # yt-dlp would take it for the finished video
        present = _is_converted(planned) if self._to_mp3 else _has_content(planned)
        if present and self._to_mp3:
            # yt-dlp looks for the file it downloads, which is gone once it has
            # been converted, and would do both again.
            self.params["skip_download"] = True  # type: ignore[typeddict-item]
        try:
            super().process_info(info_dict)
        finally:
            self.params.pop("skip_download", None)

        path = _mp3_beside(planned) if self._to_mp3 else str(info_dict.get("filepath") or planned)
        if not self._problems and not _has_content(path):
            self.add_problem("The download ended without a file.")
        if self._problems:
            self._settle()
        else:
            status = ItemStatus.PRESENT if present else ItemStatus.SAVED
            self.items.append(ItemResult(status, title, url, path, warnings=tuple(self._warnings)))
        self._drop_pieces()

    # -- files that cannot be resumed ---------------------------------------

    def dl(self, name: str, info: Any, subtitle: bool = False, test: bool = False) -> Any:
        """Never resume a segmented download, only a plain one.

        yt-dlp notes how far it got before the data is certain to be on disk,
        so a resumed file can lack a segment and still count as complete.
        """
        downloader: Any = get_suitable_downloader(info, self.params)
        in_pieces = subtitle or (downloader is not None and issubclass(downloader, FragmentFD))
        formats = info.get("requested_formats") or [info]
        self._wait_for_youtube(formats)
        names = [fmt["filepath"] for fmt in formats if fmt.get("filepath")] or [name]
        for each in names:
            if in_pieces or os.path.exists(f"{each}.ytdl"):
                _remove_pieces(each)
        if in_pieces:
            self._in_pieces.update(names)
        result: Any = super().dl(name, info, subtitle, test)
        if result[0]:
            self._in_pieces.difference_update(names)
        return result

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

    # -- steps that may fail without losing the video -----------------------

    def process_subtitles(
        self, video_id: str, normal_subtitles: Any, automatic_captions: Any
    ) -> Any:
        """No automatic captions in a language that has real subtitles."""
        real = {_language(key) for key in normal_subtitles or ()}
        automatic = {
            key: tracks
            for key, tracks in (automatic_captions or {}).items()
            if _language(key) not in real
        }
        return super().process_subtitles(video_id, normal_subtitles, automatic)

    def _write_subtitles(self, info_dict: Any, filename: str) -> list[Any]:
        """Subtitles are an extra: without them the video is still worth having."""
        ignore_errors = self.params["ignoreerrors"]
        # True, not "only_download", is what makes yt-dlp go on without them.
        self.params["ignoreerrors"] = True
        self._only_warn = True
        try:
            written: Any = super()._write_subtitles(info_dict, filename)  # type: ignore[misc]
        finally:
            self._only_warn = False
            self.params["ignoreerrors"] = ignore_errors
        return list(written or [])

    def _name_missing_subtitles(self, info_dict: Any) -> None:
        found = {_language(key) for key in info_dict.get("requested_subtitles") or ()}
        for code, name in SUBTITLE_LANGUAGES.items():
            if code not in found:
                self._warnings.append(f"There are no {name} subtitles")

    def run_pp(self, pp: Any, infodict: Any) -> Any:
        path = str(infodict.get("filepath") or "")
        try:
            return super().run_pp(pp, infodict)
        except BaseException as exc:
            if path:
                with contextlib.suppress(OSError):
                    _undo(pp, path)
            if (
                isinstance(pp, (SponsorBlockPP, ModifyChaptersPP))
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


def _undo(pp: Any, path: str) -> None:
    """Delete what the step *pp* left behind when it did not finish *path*."""
    unfinished = prepend_extension(path, "temp")
    _remove(unfinished)
    _remove(f"{unfinished}.concat")
    if isinstance(pp, FFmpegExtractAudioPP):
        _remove(_mp3_beside(path))
    elif isinstance(pp, FFmpegFixupPostProcessor):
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
    versions: dict[Any, Any] = FFmpegPostProcessor._version_cache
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
    return ydl.finish(cancelled)


def _nothing_but(url: str, reason: str) -> UrlReport:
    reason = friendly_error(reason)[:_MAX_MESSAGE_LEN]
    return UrlReport(url, url, (ItemResult(ItemStatus.FAILED, url, url, reason=reason),))
