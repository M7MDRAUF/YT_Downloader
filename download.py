"""Links, options and tools for yt-dlp, and the ``yt-downloader`` command.

What happens to a download once it has started is engine.py's business.
"""

import argparse
import contextlib
import functools
import importlib.util
import os
import re
import shutil
import sys
import sysconfig
import threading
from collections.abc import Mapping
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlsplit

import yt_dlp
from yt_dlp import cookies as browser_cookies
from yt_dlp.cookies import YoutubeDLCookieJar

# ---------------------------------------------------------------------------
# Constants — single source of truth for ydl options
# ---------------------------------------------------------------------------

# Firefox first: on Windows it is the only one that can be read (see _USABLE).
_BROWSERS: tuple[str, ...] = (
    "firefox",
    "chrome",
    "edge",
    "brave",
    "opera",
    "chromium",
    "vivaldi",
)

_YT_URL_RE = re.compile(
    r"^https?://"
    r"("
    r"(www\.|m\.|music\.)?youtube\.com/"
    # A handle can be in any script, and then arrives as %D9%82... from a browser.
    r"(watch\?|shorts/|embed/|live/|playlist\?|clip/|v/|@[^/?#\s]+|channel/|c/|user/)"
    r"|youtu\.be/"
    r")",
)

_DEFAULT_BUFFER_SIZE = 256 * 1024
_DEFAULT_HTTP_CHUNK_SIZE = 10 * 1024 * 1024
_DEFAULT_CONCURRENT_FRAGMENT_DOWNLOADS = 8

# A YouTube Mix never ends, so somebody has to stop.
MIX_LIMIT = 200


def _tool_in(folder: str | None, name: str) -> str | None:
    """The executable *name* directly in *folder*, if it is there."""
    if folder is None:
        return None
    path = os.path.join(folder, name + (sysconfig.get_config_var("EXE") or ""))
    return path if os.path.isfile(path) else None


def _winget_links() -> str | None:
    """WinGet's shim folder: not on PATH in every terminal (e.g. VS Code
    background shells)."""
    local = os.environ.get("LOCALAPPDATA")
    return os.path.join(local, "Microsoft", "WinGet", "Links") if local else None


@functools.lru_cache(maxsize=1)
def _find_deno() -> str | None:
    """Find the deno binary: in this environment's scripts folder (where pip
    puts the ``deno`` wheel's, the version yt-dlp asked for), on PATH, or in
    WinGet's folder. yt-dlp looks in this order too, so that an old Deno on
    PATH does not hide the environment's own."""
    return (
        _tool_in(sysconfig.get_path("scripts"), "deno")
        or shutil.which("deno")
        or _tool_in(_winget_links(), "deno")
    )


@functools.lru_cache(maxsize=1)
def _has_bundled_ejs() -> bool:
    """Return True if the ``yt-dlp-ejs`` companion package is importable.

    yt-dlp delegates YouTube JavaScript challenge solving to scripts shipped in
    the ``yt_dlp_ejs`` package (installed via the ``yt-dlp[default]`` extra).
    When it is missing, yt-dlp can still fetch the scripts at runtime via
    ``remote_components`` — see :func:`_default_remote_components`.
    """
    return importlib.util.find_spec("yt_dlp_ejs") is not None


def _default_remote_components() -> list[str]:
    """Return the list of remote-component sources to enable as a fallback.

    - When ``yt-dlp-ejs`` is bundled locally, no remote fetch is needed.
    - Otherwise prefer ``ejs:github`` (works with any runtime, including the
      ones yt-dlp may add later); also enable ``ejs:npm`` when ``deno`` is
      available, since the npm path requires a runtime that supports on-the-fly
      npm package resolution (deno or bun).
    """
    if _has_bundled_ejs():
        return []
    components = ["ejs:github"]
    if _find_deno():
        components.append("ejs:npm")
    return components


def _to_get(name: str, package: str, site: str) -> str:
    """How to install a tool that is missing."""
    winget = f'with "winget install {package}" or ' if sys.platform == "win32" else ""
    return f"Install {name} {winget}from {site}, then start the app again."


_GET_DENO = _to_get("Deno", "DenoLand.Deno", "https://deno.com")
_GET_FFMPEG = _to_get("ffmpeg", "Gyan.FFmpeg", "https://ffmpeg.org")


def missing_tools() -> list[str]:
    """What downloads need and this computer lacks, for the user to read."""
    missing = []
    if not has_ffmpeg():
        missing.append(f"ffmpeg is missing, which every download needs. {_GET_FFMPEG}")
    if not _find_deno():
        missing.append(
            "Deno is missing, which yt-dlp needs to run YouTube's JavaScript: downloads may "
            f"fail or be of low quality. {_GET_DENO}"
        )
    return missing


def describe_ejs_status() -> str:
    """Return a single human-readable line describing the EJS solver setup.

    Used by the CLI startup banner and the GUI status bar so users can tell
    at a glance whether YouTube downloads are likely to succeed.
    """
    if _has_bundled_ejs():
        solver = "bundled (yt-dlp-ejs)"
    else:
        solver = f"remote ({', '.join(_default_remote_components())})"
    if _find_deno():
        return f"EJS solver: {solver} | JS runtime: deno"
    # Bundled or not, the solver is JavaScript: without a runtime it cannot run.
    return f"EJS solver: {solver} | JS runtime: none — YouTube downloads may fail. {_GET_DENO}"


# ---------------------------------------------------------------------------
# Public helpers — importable by gui.py
# ---------------------------------------------------------------------------


def is_valid_url(url: str) -> bool:
    """Return True if *url* looks like a YouTube video link."""
    return bool(_YT_URL_RE.match(url))


def is_playlist_url(url: str) -> bool:
    """Return True if *url* leads to a playlist or channel, not to one video.

    False for a link to a video that also names the playlist it was opened
    from: unless playlists were asked for, yt-dlp takes only the video.
    """
    parts = urlsplit(url)
    if parts.path.rstrip("/") in ("/watch", "/playlist", "/embed/videoseries"):
        query = parse_qs(parts.query)
        return "list" in query and "v" not in query
    return is_channel_url(url)


def is_channel_url(url: str) -> bool:
    """Return True if *url* leads to all videos of a channel."""
    path = urlsplit(url).path.rstrip("/")
    # Its /live page leads to the one video that is live there.
    return path.startswith(("/@", "/channel/", "/c/", "/user/")) and not path.endswith("/live")


def is_mix_url(url: str) -> bool:
    """Return True if *url* names a YouTube Mix, a list made up as it is read."""
    lists = parse_qs(urlsplit(url).query).get("list", [""])
    return lists[0].startswith("RD")


# ---------------------------------------------------------------------------
# The browser's YouTube sign-in
# ---------------------------------------------------------------------------

# What the option is called, in the window and on the command line.
SIGN_IN_OPTION = "Use my browser's YouTube sign-in"

# On Windows, Chrome and the browsers made from it lock their cookies in a way
# that no other program can undo, so there only Firefox is of any use.
_USABLE = "Firefox" if sys.platform == "win32" else "your browser"
# Close it, because a running Firefox keeps the newest cookies in a file beside
# the one that yt-dlp reads.
HOW_TO_SIGN_IN = f"sign in to YouTube in {_USABLE}, close {_USABLE}"

_NO_SIGN_IN = (
    "No YouTube sign-in was found in your browsers, so this went on without one. If you need "
    "it, sign in to YouTube in Firefox, close Firefox, then retry."
)
_NO_RUNTIME = f"Downloads with a sign-in need Deno, which is missing. {_GET_DENO}"


class SignIn(NamedTuple):
    """The YouTube sign-in of a browser, for one batch of downloads."""

    cookies: YoutubeDLCookieJar | None
    browser: str = ""  # which one it is from

    def notice(self, refused: bool) -> str:
        """What the user has to know about it, if anything. *refused*: YouTube
        asked for a sign-in in spite of it."""
        if self.cookies is None:
            return _NO_SIGN_IN
        if refused:
            return (
                f"YouTube did not accept the sign-in from {self.browser}. Check there that you "
                f"are signed in and that the video plays, close {self.browser}, then retry."
            )
        # With an account, yt-dlp asks YouTube only for formats whose addresses
        # take JavaScript to work out.
        return "" if _find_deno() else _NO_RUNTIME


def read_sign_in(cancel: threading.Event | None = None) -> SignIn:
    """Read the sign-in of the first browser that is signed in to YouTube.

    Never raises: without a sign-in most videos can still be downloaded. It
    can take seconds, so call it once per batch and not from the main thread.
    *cancel* ends it after the browser it is at. Nothing is kept for the next
    batch, by which time the user may have signed in, or out.
    """
    for browser in _BROWSERS:
        if cancel is not None and cancel.is_set():
            break
        cookies = _youtube_cookies(browser)
        if cookies is not None:
            return SignIn(cookies, browser.capitalize())
    return SignIn(None)


def _youtube_cookies(browser: str) -> YoutubeDLCookieJar | None:
    """The youtube.com cookies in *browser*, if it is signed in there.

    No others leave this function. Those are all that yt-dlp's YouTube
    extractor reads (``_youtube_cookies`` in its _base.py), and a browser holds
    the sign-ins to everything else too.
    """
    try:
        # Not through YoutubeDL, which prints an error for every browser that
        # is not installed. By default this says nothing.
        everything = browser_cookies.extract_cookies_from_browser(browser)
    except Exception:  # not installed, locked, encrypted, unknown to this yt-dlp
        return None
    jar = YoutubeDLCookieJar()
    for cookie in everything:
        if f".{cookie.domain}".endswith(".youtube.com"):
            jar.set_cookie(cookie)
    return jar if _is_signed_in(jar) else None


def _is_signed_in(jar: YoutubeDLCookieJar) -> bool:
    """What yt-dlp asks too (``_has_auth_cookies``). Everyone who has ever
    opened YouTube has some cookies of it."""
    names = {cookie.name for cookie in jar.get_cookies_for_url("https://www.youtube.com")}
    return "LOGIN_INFO" in names and not names.isdisjoint(
        {"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"}
    )


# ---------------------------------------------------------------------------
# Format presets — maps user-friendly names to yt-dlp format strings
# ---------------------------------------------------------------------------

# The first picture and the first sound in the order of _format_sort(), or one
# format with both. The star: the top resolution may only exist with sound.
_FIRST = "bv*+ba/b"
# By codec as well: YouTube's segmented VP9 is called mp4 too, and few players
# that need an MP4 can show it. The question mark lets an unknown codec pass.
_MP4 = "[ext=mp4][vcodec!^=?vp]"

FORMAT_PRESETS: dict[str, str] = {
    "best": _FIRST,
    "mp4": f"bv*{_MP4}+ba[ext=m4a]/b{_MP4}/{_FIRST}",
    "1080p": _FIRST,
    "720p": _FIRST,
    "480p": _FIRST,
    "audio": "ba/b",
}

_RESOLUTIONS = {"1080p": 1080, "720p": 720, "480p": 480}


def _format_sort(format_preset: str, prefer_direct: bool) -> list[str]:
    """What makes one format better than another, most important first.

    yt-dlp adds its own criteria after these, among them HDR and the codec. A
    resolution is the shorter side of the picture, or an upright 1080x1920 would
    not count as 1080p. When there is nothing at or below the one asked for, the
    next above it is taken.
    """
    limit = _RESOLUTIONS.get(format_preset)
    return [
        f"res:{limit}" if limit else "res",
        "fps",
        # Who asks for an MP4 has a player that wants one, and old ones cannot
        # show AV1. yt-dlp then takes H.264 first, and the others after it.
        *(["vcodec:h264"] if format_preset == "mp4" else []),
        "+hasaud",  # sound that comes with the picture is of lower quality
        "lang",  # the original before a dubbed one, and before any codec
        *(["proto"] if prefer_direct else []),
        "quality",
        "proto",  # a plain download can be resumed, a segmented one cannot
        "ext",  # MP4 and M4A, which make an MP4 together
    ]


# Display names for the presets above.  Kept here rather than in gui.py so the
# keys have a single source of truth — see test_labels_and_presets_agree.
# Insertion order drives the order of the GUI's quality dropdown.
FORMAT_LABELS: dict[str, str] = {
    "best": "Best Quality",
    "mp4": "Best MP4",
    "1080p": "1080p",
    "720p": "720p",
    "480p": "480p",
    "audio": "Audio Only (MP3)",
}


def _bundled_bin() -> str | None:
    """The Windows app's own ``bin`` folder, beside ``app`` (windows/build_exe.py).

    Only that build has bootstrap.py next to this module. A checkout in the
    home folder must not take ``~/bin`` for it.
    """
    app = os.path.dirname(os.path.abspath(__file__))
    if not os.path.isfile(os.path.join(app, "bootstrap.py")):
        return None
    return os.path.join(os.path.dirname(app), "bin")


def find_ffmpeg() -> str | None:
    """Find ffmpeg and ffprobe: the folder with both, ``""`` for PATH, or None.

    PATH is not narrowed down to a folder because the two may be in different
    ones; yt-dlp, given no location, runs each by name. Nor does ffprobe have
    to be there: without it yt-dlp reads codecs with ffmpeg, and only cutting
    out sponsor segments fails.
    """
    if _has_ffmpeg_tools(bundled := _bundled_bin()):
        return bundled
    if shutil.which("ffmpeg"):
        return ""
    if _has_ffmpeg_tools(winget := _winget_links()):
        return winget
    return None


def _has_ffmpeg_tools(folder: str | None) -> bool:
    return all(_tool_in(folder, name) for name in ("ffmpeg", "ffprobe"))


@functools.lru_cache(maxsize=1)
def has_ffmpeg() -> bool:
    """Return True if ffmpeg was found (see :func:`find_ffmpeg`).

    Every non-trivial path needs it: DASH video+audio merging, the +faststart
    remux, SponsorBlock chapter removal, and MP3 extraction.  Checking up front
    turns a failure that used to happen *after* a full download into an
    immediate, actionable message.
    """
    return find_ffmpeg() is not None


def classify_stream_type(info: Mapping[str, Any]) -> str:
    """Classify a yt-dlp info dict as video / audio / combined / media.

    yt-dlp reports absent codecs as the literal string ``"none"``, not ``None``.
    Used to tell the two halves of a DASH video+audio pair apart in progress
    reporting.
    """
    has_video = str(info.get("vcodec", "none")) != "none"
    has_audio = str(info.get("acodec", "none")) != "none"
    if has_video and has_audio:
        return "combined"
    if has_video:
        return "video"
    if has_audio:
        return "audio"
    return "media"


def resolve_folder(text: str) -> str:
    """The folder that *text* means, which may be typed with ``~`` or a variable
    such as ``%USERPROFILE%``, or pasted in quotes from "Copy as path".

    Call it once and use the result everywhere: yt-dlp expands these too, so
    the folder that was made and the one it saved to could differ.
    """
    return os.path.expandvars(os.path.expanduser(text.strip().strip('"')))


# The ID, because two videos can have one title, and the resolution, because one
# video can be wanted in two. engine.py sets quality_tag; it is empty for audio.
# 200 bytes leave a title of 100 Arabic letters whole, and the name with
# yt-dlp's own additions below the 255 bytes that Linux allows.
_FILE_NAME = "%(title).200B [%(id)s]%(quality_tag& {}|)s.%(ext)s"
# What an MP3 is made from, and from there on the MP3 until it is finished. Not
# just "Title [id].m4a": yt-dlp's own name for it, so that file can be the
# user's. With the format, so that one is not resumed with the rest of another.
_MP3_SOURCE_NAME = _FILE_NAME.replace(".%(ext)s", ".source-%(format_id)s.%(ext)s")

# The languages to get subtitles in, by the code YouTube uses.
SUBTITLE_LANGUAGES = {"en": "English", "ar": "Arabic"}
# Matches "en-US" and "ar-001" too, but not "en-fr": that is how YouTube lists
# its own translation from French, and there is one of those for every track.
# yt-dlp ignores case unless told not to.
_REGION = "(-(?-i:[A-Z]{2}|[0-9]{3}))?"


def build_ydl_opts(
    output_dir: str = "downloads",
    progress_hooks: list[Any] | None = None,
    postprocessor_hooks: list[Any] | None = None,
    quiet: bool = False,
    format_preset: str = "best",
    subtitles: bool = False,
    sponsorblock: bool = False,
    playlist: bool = False,
    prefer_direct_formats: bool = False,
    playlist_limit: int | None = None,
) -> dict[str, Any]:
    """Build the canonical yt-dlp option dict.

    This is the **single source of truth** — both the CLI and GUI must
    use this instead of hand-rolling their own option dicts.
    """
    fmt = FORMAT_PRESETS.get(format_preset, FORMAT_PRESETS["best"])
    is_audio = format_preset == "audio"
    deno_path = _find_deno()
    remote_components = _default_remote_components()

    folder = output_dir.replace("%", "%%")  # which is only a percent sign there

    opts: dict[str, Any] = {
        "format": fmt,
        "outtmpl": os.path.join(folder, _FILE_NAME),
        "noplaylist": not playlist,
        # A missing video must not end the rest of a playlist. engine.py picks
        # the errors up: nothing else would mention them.
        "ignoreerrors": "only_download",
        # Subtitles too: yt-dlp deletes the ones that are there before it asks
        # for them again, and may then be refused.
        "overwrites": False,
        "progress_hooks": progress_hooks or [],
        "postprocessor_hooks": postprocessor_hooks or [],
        # No "extractor_args": yt-dlp picks the YouTube player JS variant and
        # transport itself. Pinning player_js_variant to "main" broke every
        # download once yt-dlp stopped accepting it for current players
        # (KeyError('main')), and forcing the segmented "dashy" transport makes
        # even plain HTTPS formats download via http_dash_segments, which can
        # throttle much harder than direct HTTPS on some CDNs.
        # Note: previously we passed ignore_no_formats_error=True here, which
        # silently swallowed the exact failure caused by a missing EJS solver
        # ("No video formats found"). The remote_components fallback below
        # plus a clear startup diagnostic make that error message useful again.
        # Network resilience
        "retries": 10,
        "fragment_retries": 10,
        # By default yt-dlp leaves out a segment it cannot get, and calls the
        # video complete with a hole in it.
        "skip_unavailable_fragments": False,
        "socket_timeout": 30,
        # A virus scanner opens every finished file, and then yt-dlp cannot give
        # it its name. Its own attempts are over in no time, these in 3 seconds.
        "file_access_retries": 6,
        "retry_sleep_functions": {"file_access": lambda n: 0.05 * 2**n},
        # Use a larger initial buffer on fast connections while still letting
        # yt-dlp resize dynamically as needed.
        "buffersize": _DEFAULT_BUFFER_SIZE,
        # Use chunked HTTP requests for plain HTTPS formats. This helps yt-dlp
        # recover from long-lived connection throttling without forcing every
        # YouTube download onto the slower segmented transport path.
        "http_chunk_size": _DEFAULT_HTTP_CHUNK_SIZE,
        # Only applies to the native dash/hls transports.
        "concurrent_fragment_downloads": _DEFAULT_CONCURRENT_FRAGMENT_DOWNLOADS,
        # No "throttledratelimit": yt-dlp cannot tell a throttled connection
        # from a slow one, and would start over every three seconds.
        # None (yt-dlp's default) when they are on PATH.
        "ffmpeg_location": find_ffmpeg() or None,
    }
    if playlist:
        opts["lazy_playlist"] = True  # download while the list is still being read
        # Without this, all that is known about every video stays in memory.
        opts["extract_flat"] = "discard_in_playlist"
        if playlist_limit is not None:
            opts["playlistend"] = playlist_limit
    else:
        # A channel link is a list whatever "noplaylist" says. This keeps
        # yt-dlp from looking all of its videos up.
        opts["extract_flat"] = "in_playlist"
        opts["playlistend"] = 1
    # Only configure Deno JS runtime when the binary is present (SABR-fork feature)
    if deno_path:
        opts["js_runtimes"] = {"deno": {"path": deno_path}}
    # Allow yt-dlp to fetch EJS challenge-solver scripts at runtime when the
    # bundled ``yt-dlp-ejs`` package is not installed. Unsupported entries are
    # ignored by yt-dlp with a warning, so this is safe across versions.
    if remote_components:
        opts["remote_components"] = remote_components
    opts["format_sort"] = _format_sort(format_preset, prefer_direct_formats)
    if not is_audio:
        # MKV for what does not belong in an MP4, such as VP9.
        opts["merge_output_format"] = "mp4/mkv"
        # Move the MOOV atom (seek index) to the start of the MP4 file.
        # Without this, DASH fragment downloads place it at the end,
        # making seeking impossible in long videos — the player restarts
        # from the beginning instead of jumping to the requested time.
        # -threads 0: let ffmpeg auto-detect CPU cores (no effect for
        # remux with -c copy, but speeds up any re-encoding fallback).
        opts["postprocessor_args"] = {
            "merger": ["-movflags", "+faststart", "-threads", "0"],
        }

    # Subtitles
    if subtitles:
        opts["writesubtitles"] = True
        opts["writeautomaticsub"] = True
        opts["subtitleslangs"] = [code + _REGION for code in SUBTITLE_LANGUAGES]
        opts["subtitlesformat"] = "srt/best"

    # SponsorBlock must run BEFORE FFmpegExtractAudio so chapters exist in the video stream
    if sponsorblock:
        pps = opts.setdefault("postprocessors", [])
        pps.append({"key": "SponsorBlock"})
        pps.append(
            {
                "key": "ModifyChapters",
                "remove_sponsor_segments": ["sponsor", "selfpromo", "interaction"],
            }
        )

    # Audio-only: FFmpegExtractAudio must be LAST postprocessor
    if is_audio:
        opts["outtmpl"] = {
            "default": os.path.join(folder, _MP3_SOURCE_NAME),
            # And the finished MP3, once engine.py has put ".mp3" at the end.
            "subtitle": os.path.join(folder, _FILE_NAME),
        }
        opts.setdefault("postprocessors", []).append(
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        )

    if quiet:
        opts["quiet"] = True
        # quiet does NOT imply noprogress in yt-dlp — the progress bar is
        # written regardless unless this is set explicitly. Without it the GUI
        # spews "[download] 42% of 195MiB..." to stdout while showing its own
        # progress bar, and a non-ASCII title in that output crashes the worker
        # thread outright when stdout is redirected to a file.
        opts["noprogress"] = True
    # No "cookiesfrombrowser", which hands yt-dlp every cookie the browser has:
    # see read_sign_in().
    return opts


def get_ydl_version() -> str:
    """Return the installed yt-dlp version string."""
    # yt-dlp ≥2026 moved the attribute to yt_dlp.version.__version__
    ver = getattr(yt_dlp, "__version__", None) or getattr(
        getattr(yt_dlp, "version", None), "__version__", "unknown"
    )
    return str(ver)


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


class _TerminalEvents:
    """What the command prints while a link downloads (engine.Events)."""

    def video(self, title: str, thumbnail: str) -> None:
        del thumbnail  # nowhere to show it
        print(f"\nTitle    : {title}")

    def progress(self, data: dict[str, Any]) -> None:
        if data["status"] == "downloading":
            percent: str = str(data.get("_percent_str", "?%")).strip()
            speed: str = str(data.get("_speed_str", "?")).strip()
            eta: str = str(data.get("_eta_str", "?")).strip()
            print(f"\r  {percent}  |  Speed: {speed}  |  ETA: {eta}   ", end="", flush=True)
        elif data["status"] == "finished":
            # Not "complete" yet. The spaces cover what is left of the line above.
            print("\r" + "  Downloaded, processing\u2026".ljust(60))

    def postprocessing(self, name: str) -> None:
        print(f"  Post-processing: {name}\u2026")

    def recording(self, going_on: bool) -> None:
        if going_on:
            print("  Recording a live stream. Press Ctrl+C to stop it and keep what was recorded.")


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI parser.

    Separate from main() so tests can exercise parsing without running a
    download.
    """
    parser = argparse.ArgumentParser(
        prog="yt-downloader",
        description="Download YouTube videos and playlists via yt-dlp.",
    )
    parser.add_argument("url", nargs="?", help="YouTube URL (prompted for if omitted)")
    parser.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help="Save folder (default: ./downloads)",
    )
    parser.add_argument(
        "-f",
        "--format",
        dest="format_preset",
        default="best",
        choices=sorted(FORMAT_PRESETS),
        help="Quality preset (default: best)",
    )
    parser.add_argument("--subtitles", action="store_true", help="Download EN/AR subtitles")
    parser.add_argument("--sponsorblock", action="store_true", help="Strip sponsor segments")
    parser.add_argument("--playlist", action="store_true", help="Download the whole playlist")
    parser.add_argument(
        "--prefer-direct",
        dest="prefer_direct_formats",
        action="store_true",
        help="Prefer direct HTTP formats over segmented transports",
    )
    parser.add_argument(
        "--use-cookies",
        action="store_true",
        help="Use your browser's YouTube sign-in, for videos that need one. yt-dlp warns "
        "that YouTube can ban an account for this, above all after many downloads",
    )
    return parser


def _prompt(message: str, default: str = "") -> str:
    """Prompt on an interactive terminal; fall back to *default* otherwise.

    Guarding on isatty keeps piped and scripted invocations from dying with an
    uncaught EOFError.

    The isatty() call is inside the try because a *closed* stdin is still
    truthy, so the falsy check does not cover it and isatty() then raises
    ValueError. An embedding host that closes stdin before calling main()
    would otherwise get a traceback.
    """
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return default
        return input(message).strip() or default
    except (EOFError, ValueError, OSError):
        return default


def _make_stdout_lenient() -> None:
    """Stop an unencodable video title from killing the download.

    When stdout is redirected on Windows it falls back to the locale encoding
    (typically cp1252), so printing a CJK or emoji title raises
    UnicodeEncodeError and aborts a download that had otherwise succeeded.
    Degrading those characters to '?' is strictly better than crashing, and
    changing the encoding outright would produce mojibake in a real console.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(Exception):
                reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    _make_stdout_lenient()
    try:
        exit_code = _run(args)
    except KeyboardInterrupt:  # before the download or after it
        print("\nCancelled by user.")
        exit_code = _CANCELLED
    if exit_code:
        sys.exit(exit_code)


# 130 = terminated by SIGINT.  Exiting 0 here reported success for an aborted
# download, which broke any script checking the status.
_CANCELLED = 130


def _run(args: argparse.Namespace) -> int:
    """The command itself. Returns its exit code."""
    print("=" * 50)
    print("       YouTube Video Downloader (yt-dlp)")
    print("=" * 50)
    print(describe_ejs_status())

    url = (args.url or _prompt("\nPaste YouTube URL: ")).strip()
    if not url:
        print("No URL provided. Exiting.")
        return 1

    if not is_valid_url(url):
        print("Error: That doesn't look like a YouTube URL.")
        return 1

    if is_playlist_url(url) and not args.playlist:
        print(
            "Error: This link leads to a playlist or channel.\n"
            "Add --playlist to download all of its videos."
        )
        return 1

    if not has_ffmpeg():
        print(
            "Error: ffmpeg was not found on PATH.\n"
            "It is required to merge video+audio, extract MP3, and strip sponsor\n"
            f"segments. {_GET_FFMPEG}"
        )
        return 1

    output_dir = resolve_folder(
        args.output_dir or _prompt("Save folder [press Enter for 'downloads']: ", "downloads")
    )

    # Not at the top of the file: engine imports the options from here.
    from engine import DownloadOptions, ItemStatus, download_url, summarise

    options = DownloadOptions(
        output_dir,
        format_preset=args.format_preset,
        subtitles=args.subtitles,
        sponsorblock=args.sponsorblock,
        playlist=args.playlist,
        prefer_direct_formats=args.prefer_direct_formats,
        use_cookies=args.use_cookies,
    )
    print(f"\nFetching info for: {url}")
    print(f"Saving to: {os.path.abspath(output_dir)}")
    report = download_url(url, options, _TerminalEvents(), threading.Event())

    print(f"\n{summarise([report])}")
    if len(report.items) > 1:  # otherwise the line above says it all
        for item in report.items:
            if item.reason:
                print(f"  {item.status}: {item.title}: {item.reason}")
    if report.cancelled:
        return _CANCELLED
    return int(any(item.status is ItemStatus.FAILED for item in report.items))


if __name__ == "__main__":
    main()
