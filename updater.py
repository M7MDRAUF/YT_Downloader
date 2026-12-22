"""Keep the app's runtime dependencies current.

Every GUI start upgrades yt-dlp and everything it depends on *before* anything
imports them (``launcher.py`` owns that ordering). The order matters: Windows
refuses to replace a loaded extension module (brotli, pycryptodomex and
websockets all ship one), and upgrading a package that is already imported
leaves the process running a mix of old and new modules.

The upgrade runs in three phases so that the only parts that may be abandoned
are the parts that change nothing:

1. **check** — ``pip install --dry-run --report``: resolve the newest versions
   and list what would change. Safe to kill, so Skip and the timeout apply.
2. **download** — ``pip download``: fetch exactly the wheels the check chose
   into a temporary folder. Just as safe to kill, and the only slow part.
3. **install** — install those files, without the network, then import
   yt-dlp in a fresh interpreter. If pip fails part-way or that self-test
   fails, put the previous versions back. Skip cannot stop this phase: an
   interrupted install can leave a package half removed. Only a last-resort
   timeout (``INSTALL_TIMEOUT``) ends a pip that has stopped responding.

An install stays on record in the state file, with the versions it replaces,
until it has ended well. A start that finds one there (a power cut, or a
rollback that needed the network) first checks what it left and puts the
previous versions back.

All phases take wheels only: resolving a source-only release runs its build
code, which an unattended update must never do. Only a virtual environment
is updated — a Python shared with other programs is left alone.

Standard library only: this module is imported before any third-party package.
"""

import base64
import contextlib
import csv
import dataclasses
import datetime
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import IO, Any, Protocol

from config import DATA_DIR, atomic_write_json
from version import __version__

DISABLE_FLAG = "--no-update"
DISABLE_ENV = "YT_DOWNLOADER_NO_UPDATE"
LOG_FILE = os.path.join(DATA_DIR, "update.log")
# What the next start needs to know: the nightly channel (see
# _follows_nightly), an update that failed its self-test, and an install that
# has not ended well. All describe one environment, so the file lives in it: the
# Windows app's venv and a pip-installed copy share DATA_DIR but not their
# packages.
STATE_NAME = "yt-downloader-update-state.json"
STATE_FILE = os.path.join(sys.prefix, STATE_NAME)
# Beside it, the wheels the last updates installed: what a rollback needs, when
# the connection that brought a bad update may be gone. The Windows app
# (windows/bootstrap.py) names the folder with the ones it came with, too.
KEPT_WHEELS = "yt-downloader-wheels"
BUNDLED_WHEELS_ENV = "YT_DOWNLOADER_WHEELS"

# The check only reads the index, so it can be given up on; pip's own
# --timeout/--retries below bound each network call inside it.
CHECK_TIMEOUT = 120.0
# Long, for a slow connection: Skip is there for anyone who will not wait.
DOWNLOAD_TIMEOUT = 900.0
# Last resort only: killing an install is exactly what the phase split avoids.
# (A rollback may have to download, and pip's socket timeouts stop a stalled
# download long before this.)
INSTALL_TIMEOUT = 900.0
# The first import after an upgrade compiles every .pyc, which is slow on a
# synced folder (OneDrive) or a cold disk.
SELF_TEST_TIMEOUT = 120.0

# The app's own releases (see newer_app_release). What was last heard of them is
# kept with the user's data, not in STATE_FILE: the app also runs from a Python
# shared with other programs, which it has no business writing in.
RELEASE_FILE = os.path.join(DATA_DIR, "app-release.json")
_RELEASE_API = "https://api.github.com/repos/M7MDRAUF/YT_Downloader/releases/latest"
_RELEASE_PAGE_RE = re.compile(r"https://github\.com/M7MDRAUF/YT_Downloader/[\w./+-]*", re.ASCII)
_DAY_SECONDS = 24 * 60 * 60.0

_POLL_SECONDS = 0.1

# Resolved when called, not when defined, so tests can redirect LOG_FILE and
# STATE_FILE away from the real data directory and environment.
_DEFAULT_PATH: Any = object()

# yt-dlp extras whose packages are optional: kept current *through the extra*
# (so yt-dlp's own version caps apply) but only when the user installed them.
# Each has a "pin-" twin that names exact versions, as "pin" does for "default".
_OPTIONAL_YT_DLP_EXTRAS: dict[str, str] = {
    "curl-cffi": "curl_cffi",
    "deno": "deno",
    "secretstorage": "secretstorage",
}
# The app's own optional packages: upgraded when present, never installed.
_OPTIONAL_PACKAGES = ("Pillow",)

# -P: "python -m" puts the current directory first on sys.path, and the app
# may be started from a download folder where anybody can leave a pip.py.
_PIP = (sys.executable, "-P", "-m", "pip")

# A source-only release would run its build code during the check and try
# to compile during the install. Without a wheel, pip keeps the installed
# version instead.
_WHEELS_ONLY = "--only-binary=:all:"

_PIP_ARGS = (
    "--disable-pip-version-check",
    "--no-input",
    "--progress-bar",
    "off",
    # One retry, not pip's default five with backoff: offline, five retries
    # per package turn a failed check into a minute-long wait.
    "--retries",
    "1",
    "--timeout",
    "10",
)

# urllib3 logs this once for every request that loses its connection (refused,
# DNS, timeout, TLS, proxy). pip then quietly falls back to the installed
# versions and exits 0, so this line is the only sign the check never reached
# the index.
_NETWORK_TROUBLE = "after connection broken by"
# ... and these say why it is no use trying again: the machine is offline, or
# the index did not even answer within pip's --timeout. A retry would only make
# that start slower.
_OFFLINE_RE = re.compile(
    r"NameResolutionError|getaddrinfo failed|name resolution|Name or service not known"
    r"|nodename nor servname|unreachable|No route to host|ConnectTimeoutError"
)
# What pip says when no set of versions meets the requirements.
_UNRESOLVABLE_RE = re.compile(r"No matching distribution found|ResolutionImpossible")

# The directory holding the app's modules: download.py sits next to this file
# in a source checkout, a pip install (py-modules) and the Windows build's app\.
_APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _self_test_script(app_dir: str) -> str:
    """The self-test run in a fresh interpreter after an install.

    Importing yt-dlp is not enough: an option the app passes can stop being
    accepted while yt-dlp itself still imports. So it also builds the app's
    real options and the YouTube extractor with them. Offline, and no browser's
    cookies are read: the options never do that.

    Nor is building them: player_js_variant=['main'] was accepted, and then
    every download failed with KeyError('main') while yt-dlp worked out the
    address of YouTube's player. So that address is built too, for every player
    yt-dlp knows. The names used for that are private, so a yt-dlp that lacks
    one or changed its arguments is not at fault, and the step is left out. Any
    other error is one, also without the app's options.

    Last, engine.py downloads something from this machine to itself. It needs
    more of yt-dlp than options, private parts included, and an app whose
    engine cannot be imported does not even open to say so.
    """
    return (
        "import sys\n"
        f"sys.path.insert(0, {app_dir!r})\n"
        "import yt_dlp\n"
        "with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True}):\n"
        "    pass\n"
        "import download\n"
        "opts = download.build_ydl_opts(quiet=True)\n"
        "from yt_dlp.extractor import gen_extractor_classes\n"
        "known = {ie.ie_key().lower() for ie in gen_extractor_classes()}\n"
        "for key, args in opts.get('extractor_args', {}).items():\n"
        "    if key.lower() not in known:\n"
        "        sys.exit(f'extractor_args names an unknown extractor: {key!r}')\n"
        "    if not isinstance(args, dict) or not all(\n"
        "        isinstance(v, list) and all(isinstance(x, str) for x in v)\n"
        "        for v in args.values()\n"
        "    ):\n"
        "        sys.exit(f'extractor_args[{key!r}] is not a dict of string lists')\n"
        "with yt_dlp.YoutubeDL(opts) as ydl:\n"
        "    ie = ydl.get_info_extractor('Youtube')\n"
        "    if not ie.suitable('https://www.youtube.com/watch?v=jNQXAC9IVRw'):\n"
        "        sys.exit('the YouTube extractor does not accept a watch URL')\n"
        "def build_player_urls(options):\n"
        "    with yt_dlp.YoutubeDL(options) as ydl:\n"
        "        ie = ydl.get_info_extractor('Youtube')\n"
        "        for variant in ie._PLAYER_JS_VARIANT_MAP:\n"
        "            ie._construct_player_url(player_id='0123abcd', variant=variant)\n"
        "try:\n"
        "    build_player_urls({'quiet': True, 'no_warnings': True})\n"
        "except (AttributeError, TypeError) as exc:\n"
        "    print(f'player URLs not checked: {exc!r}', file=sys.stderr)\n"
        "else:\n"
        "    build_player_urls(opts)\n"
        "import engine\n"
        "engine.self_test()\n"
        "print(yt_dlp.version.__version__)\n"
    )


_SELF_TEST = _self_test_script(_APP_DIR)

# Windows: stop each pip run from flashing a console window when the GUI was
# started with pythonw.
_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Outcome(StrEnum):
    UPDATED = "updated"  # newer versions installed and verified
    CURRENT = "current"  # nothing to update
    SKIPPED = "skipped"  # the user skipped the check or the download
    UNAVAILABLE = "unavailable"  # this environment must not be touched
    CHECK_FAILED = "check failed"  # the index could not be read; nothing changed
    FAILED = "failed"  # the download or an install failed; what is installed still works
    ROLLED_BACK = "rolled back"  # an update failed its self-test and was undone
    BROKEN = "broken"  # an update failed its self-test and could not be undone
    HELD_BACK = "held back"  # the same update failed its self-test last time


_SEVERITY: dict[Outcome, str] = {
    Outcome.UPDATED: "success",
    Outcome.CURRENT: "idle",
    Outcome.SKIPPED: "idle",
    Outcome.UNAVAILABLE: "idle",
    Outcome.CHECK_FAILED: "warn",
    Outcome.FAILED: "warn",
    Outcome.ROLLED_BACK: "warn",
    Outcome.BROKEN: "error",
    Outcome.HELD_BACK: "warn",
}


@dataclass(frozen=True)
class PackageChange:
    name: str
    old: str | None  # None: newly installed
    new: str


@dataclass(frozen=True)
class UpdateResult:
    outcome: Outcome
    message: str
    changes: tuple[PackageChange, ...] = ()

    @property
    def severity(self) -> str:
        """The GUI status state this result is shown with."""
        return _SEVERITY[self.outcome]


@dataclass(frozen=True)
class CommandResult:
    returncode: int | None  # None: the program could not be started
    stdout: str
    stderr: str
    cancelled: bool = False
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not (self.cancelled or self.timed_out)


Progress = Callable[[str, bool], None]  # (message, skippable)


class Runner(Protocol):
    """How commands get run; ``run_command`` in production, a fake in tests."""

    def __call__(
        self,
        cmd: Sequence[str],
        timeout: float | None,
        cancel: threading.Event | None,
        stop_when: Callable[[str], bool] | None = None,
        /,
    ) -> CommandResult: ...


VersionLookup = Callable[[str], str | None]


# ---------------------------------------------------------------------------
# Whether to run at all
# ---------------------------------------------------------------------------


def auto_update_enabled(
    cfg: Mapping[str, Any], argv: Sequence[str], environ: Mapping[str, str]
) -> bool:
    """False when the user switched updates off, by flag, variable or setting."""
    if DISABLE_FLAG in argv:
        return False
    if environ.get(DISABLE_ENV, "").strip().lower() not in ("", "0", "false", "no"):
        return False
    return bool(cfg.get("auto_update", True))


def unavailable_reason() -> str | None:
    """Why this Python environment must not be updated, or None if it can be."""
    if getattr(sys, "frozen", False):
        return "Auto-update is not available in a packaged build"
    if "yt_dlp" in sys.modules:
        # Only a launcher script from before yt-downloader-gui moved to
        # launcher:main imports gui (and so yt-dlp) first.
        return (
            "Auto-update skipped: started by an old launcher script"
            " \u2014 reinstall the app (pip install .) to enable it"
        )
    if not _in_virtualenv():
        # Eagerly upgrading requests, urllib3 and the rest would change
        # packages other programs use, and pip checks no other package's
        # requirements for these commands. It also covers PEP 668 Pythons.
        return (
            "Auto-update runs only in a virtual environment:"
            " this Python is shared with other programs"
        )
    if not _pip_available():
        return "Auto-update unavailable: pip is not installed for this Python"
    if _installed_from_source("yt-dlp"):
        return "Auto-update skipped: yt-dlp was installed from source, not from PyPI"
    return None


def _pip_available() -> bool:
    return importlib.util.find_spec("pip") is not None


def _in_virtualenv() -> bool:
    """True in a venv/virtualenv: an environment of the app's own."""
    return sys.prefix != sys.base_prefix


def _installed_from_source(name: str) -> bool:
    """True for a VCS, local-path or direct-URL install, which pip records in
    ``direct_url.json``. Replacing one with the PyPI release would silently
    throw away a build the user chose on purpose."""
    try:
        direct_url = importlib.metadata.distribution(name).read_text("direct_url.json")
    except importlib.metadata.PackageNotFoundError:
        return False
    return bool(direct_url)


# ---------------------------------------------------------------------------
# What to upgrade
# ---------------------------------------------------------------------------


def installed_version(name: str) -> str | None:
    """Installed version of distribution *name*, or None if it is absent."""
    # pip changes site-packages from another process; drop cached directory
    # listings so a lookup after an install sees the new metadata.
    importlib.invalidate_caches()
    try:
        return importlib.metadata.version(name)
    except Exception:  # absent, or a half-written dist-info after a failed install
        return None


_PRE_RELEASE_RE = re.compile(r"\d[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview|dev)\d*(?![a-z])")


def is_prerelease(version: str) -> bool:
    """PEP 440 pre-release or dev release. A local label (``+...``) is ignored."""
    public = version.split("+", 1)[0].lower()
    return _PRE_RELEASE_RE.search(public) is not None


def canonical_name(name: str) -> str:
    """PEP 503 normalised distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def runtime_requirements(
    version_of: VersionLookup = installed_version,
    nightly: bool | None = None,
    pinned: bool = True,
    stay: bool = False,
) -> list[str]:
    """The requirement strings whose whole dependency tree gets upgraded.

    *nightly* defaults to "the installed yt-dlp is a pre-release". *pinned*
    asks for the exact dependency versions the yt-dlp release was tested with.
    *stay* upgrades only what goes with the installed yt-dlp.
    """
    extras = ["default"]
    extras += [extra for extra, dist in _OPTIONAL_YT_DLP_EXTRAS.items() if version_of(dist)]
    if pinned:
        extras += ["pin", *(f"pin-{extra}" for extra in extras[1:])]
    yt_dlp = f"yt-dlp[{','.join(extras)}]"
    current = version_of("yt-dlp")
    if nightly is None:
        nightly = current is not None and is_prerelease(current)
    if current and stay:
        yt_dlp += f"=={current}"
    elif current:
        # The installed version is the floor: to meet a pin pip would rather
        # go back to an older yt-dlp whose pins it can meet. (Without a local
        # "+label", which ">=" does not allow.)
        floor = current.split("+", 1)[0]
        # A specifier that names a pre-release lets pip consider
        # pre-releases for yt-dlp alone; --pre would pull alphas of urllib3,
        # requests and everything else. For a final release, .dev0 of the
        # same version is the lowest pre-release that is no downgrade.
        yt_dlp += f">={floor}{'.dev0' if nightly and not is_prerelease(floor) else ''}"
    return [yt_dlp, *(name for name in _OPTIONAL_PACKAGES if version_of(name))]


def build_check_command(
    requirements: Sequence[str], report_path: str, *, deps: bool = True
) -> list[str]:
    """pip resolving the newest versions of the whole tree (without *deps*, of
    the named packages alone), installing nothing."""
    return [
        *_PIP,
        "install",
        "--upgrade",
        # The default "only-if-needed" leaves dependencies alone whenever the
        # installed version still satisfies yt-dlp's range.
        "--upgrade-strategy",
        "eager",
        *([] if deps else ["--no-deps"]),
        "--dry-run",
        "--quiet",
        "--report",
        report_path,
        _WHEELS_ONLY,
        *_PIP_ARGS,
        *requirements,
    ]


def build_download_command(pins: Sequence[tuple[str, str]], dest: str) -> list[str]:
    """pip fetching the wheels of exactly *pins* into *dest*, installing nothing."""
    return [
        *_PIP,
        "download",
        "--no-deps",
        _WHEELS_ONLY,
        "--dest",
        dest,
        *_PIP_ARGS,
        *(f"{name}=={version}" for name, version in pins),
    ]


def build_install_command(
    pins: Sequence[tuple[str, str]],
    *,
    find_links: Sequence[str] = (),
    index: bool = True,
    wheels_only: bool = True,
) -> list[str]:
    """pip installing exactly *pins*. --no-deps: the check already resolved the
    full set, and a second resolution could pick different versions.

    The files come from the folders in *find_links* and, unless *index* is
    False, from the package index. A rollback passes ``wheels_only=False``:
    the version it restores may exist only as a source release, built here the
    first time.
    """
    return [
        *_PIP,
        "install",
        "--no-deps",
        *([] if index else ["--no-index"]),
        *(arg for folder in find_links for arg in ("--find-links", folder)),
        *([_WHEELS_ONLY] if wheels_only else []),
        *_PIP_ARGS,
        *(f"{name}=={version}" for name, version in pins),
    ]


def parse_report(text: str) -> list[tuple[str, str]]:
    """(name, version) of every distribution a pip installation report would
    install. Raises ValueError for anything that is not such a report."""
    try:
        return [
            (str(item["metadata"]["name"]), str(item["metadata"]["version"]))
            for item in json.loads(text)["install"]
        ]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"not a pip installation report: {exc!r}") from exc


class PackageFiles(Protocol):
    """What is on disk of the installed packages; InstalledFiles in production."""

    def intact(self, name: str, /) -> bool: ...

    def forget(self, name: str, /) -> None: ...


class InstalledFiles:
    """The packages in a site-packages folder (default: this Python's), as pip
    left them there.

    pip unpacks a package's metadata first and its scripts last, and a power
    cut can leave a file of the right size without its content. Neither shows
    in the version, which is all that pip itself looks at.
    """

    def __init__(self, site: str | None = None) -> None:
        self._site = site or sysconfig.get_path("purelib")

    def intact(self, name: str) -> bool:
        """False if a file that pip recorded for *name* is missing or changed,
        or the record itself is of no use.

        Only then: a file that another program holds open, or a package outside
        this environment (--system-site-packages), cannot be judged, and a
        repair would take a healthy package apart.
        """
        try:
            folders = self._metadata(name)
            if not folders:
                return True
            [folder] = folders  # two: pip could not remove the other
            with open(os.path.join(folder, "RECORD"), encoding="utf-8", newline="") as f:
                hashes = [(path, digest) for path, digest, _size in csv.reader(f) if digest]
            return bool(hashes) and all(self._matches(path, digest) for path, digest in hashes)
        except (FileNotFoundError, ValueError, csv.Error):
            return False
        except OSError:
            return True

    def forget(self, name: str) -> None:
        """Remove the metadata of *name*, so that pip installs it afresh. pip
        refuses to replace a package whose RECORD is gone, and beside one it
        cannot read it leaves two versions."""
        with contextlib.suppress(OSError):
            for folder in self._metadata(name):
                shutil.rmtree(folder, ignore_errors=True)

    def _metadata(self, name: str) -> list[str]:
        return [
            os.path.join(self._site, entry)
            for entry in os.listdir(self._site)
            if entry.endswith(".dist-info")
            and canonical_name(entry.split("-", 1)[0]) == canonical_name(name)
        ]

    def _matches(self, path: str, digest: str) -> bool:
        algorithm, _, expected = digest.partition("=")
        try:
            with open(os.path.join(self._site, path), "rb") as f:
                actual = hashlib.file_digest(f, algorithm).digest()
        except FileNotFoundError:
            return False
        except OSError:
            return True  # see intact(); the other files still count
        return base64.urlsafe_b64encode(actual).rstrip(b"=").decode("ascii") == expected


# ---------------------------------------------------------------------------
# Running pip
# ---------------------------------------------------------------------------


def _ignores_environment() -> bool:
    return bool(sys.flags.ignore_environment)


def run_command(
    cmd: Sequence[str],
    timeout: float | None = None,
    cancel: threading.Event | None = None,
    stop_when: Callable[[str], bool] | None = None,
) -> CommandResult:
    """Run *cmd*, killing it on *timeout*, when *cancel* is set, or as soon as
    a line of its stderr satisfies *stop_when*. Never raises."""
    env = dict(os.environ)
    if _ignores_environment():
        # Started with -E (the Windows app): PYTHONHOME or PYTHONPATH set for
        # another Python must not reach pip or the self-test either.
        env = {key: value for key, value in env.items() if not key.upper().startswith("PYTHON")}
    env.update(PYTHONIOENCODING="utf-8", PIP_NO_INPUT="1")
    # Settings that would install somewhere this interpreter never imports
    # from. (The same keys in pip.ini are caught after the install.)
    for key in ("PIP_TARGET", "PIP_PREFIX", "PIP_ROOT"):
        env.pop(key, None)
    env["PIP_USER"] = "0"
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.DEVNULL,  # a prompt must fail, not hang the launch
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=_NO_WINDOW,
        )
    except OSError as exc:
        return CommandResult(returncode=None, stdout="", stderr=str(exc))

    stdout: list[str] = []
    stderr: list[str] = []
    stop = threading.Event()

    def drain(stream: IO[str], lines: list[str], watch: bool) -> None:
        for line in stream:
            lines.append(line)
            if watch and stop_when is not None and stop_when(line):
                stop.set()

    readers = [
        threading.Thread(target=drain, args=(proc.stdout, stdout, False), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, stderr, True), daemon=True),
    ]
    for reader in readers:
        reader.start()

    deadline = None if timeout is None else time.monotonic() + timeout
    cancelled = timed_out = False
    while True:
        try:
            proc.wait(timeout=_POLL_SECONDS)  # returns the moment it exits
            break
        except subprocess.TimeoutExpired:
            pass
        cancelled = cancel is not None and cancel.is_set()
        timed_out = deadline is not None and time.monotonic() >= deadline
        if cancelled or timed_out or stop.is_set():
            proc.kill()
            proc.wait()
            break
    for reader in readers:
        # Bounded: a child pip started (a build backend) can hold the pipes
        # open after pip itself is gone.
        reader.join(timeout=5)
    return CommandResult(
        proc.returncode,
        "".join(stdout),
        "".join(stderr),
        cancelled=cancelled,
        timed_out=timed_out,
    )


# ---------------------------------------------------------------------------
# The update
# ---------------------------------------------------------------------------


def update_dependencies(
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
    *,
    runner: Runner = run_command,
    version_of: VersionLookup = installed_version,
    files: PackageFiles | None = None,
    now: Callable[[], float] = time.time,
    log_path: str | None = _DEFAULT_PATH,
    state_path: str | None = _DEFAULT_PATH,
) -> UpdateResult:
    """Upgrade the runtime dependency tree. Never raises: the app must start
    whatever happens here, so every failure becomes a result.

    *log_path* and *state_path* default to LOG_FILE and STATE_FILE; None
    turns either off.
    """
    log_path = LOG_FILE if log_path is _DEFAULT_PATH else log_path
    run = _Run(
        progress or (lambda _message, _skippable: None),
        cancel or threading.Event(),
        runner,
        version_of,
        files or InstalledFiles(),
        now,
        _State(STATE_FILE if state_path is _DEFAULT_PATH else state_path),
        _UpdateLog(),
    )
    try:
        result = _update(run)
    except Exception as exc:
        result = UpdateResult(Outcome.FAILED, f"Update failed: {exc}")
        run.state.revert()  # half-updated bookkeeping is worse than none
    run.state.save()
    if log_path:
        run.log.write(log_path, result)
    return result


@dataclass(frozen=True)
class _Run:
    """What one update works with."""

    progress: Progress
    cancel: threading.Event
    runner: Runner
    version_of: VersionLookup
    files: PackageFiles
    now: Callable[[], float]
    state: "_State"
    log: "_UpdateLog"

    def command(
        self,
        label: str,
        cmd: Sequence[str],
        timeout: float,
        cancel: threading.Event | None = None,
        stop_when: Callable[[str], bool] | None = None,
    ) -> CommandResult:
        result = self.runner(cmd, timeout, cancel, stop_when)
        self.log.add(label, cmd, result)
        return result


class _StoppedError(Exception):
    """The update ends here, before it has installed anything."""

    def __init__(self, outcome: Outcome, message: str) -> None:
        super().__init__(message)
        self.result = UpdateResult(outcome, message)


def read_state(path: str) -> dict[str, Any]:
    """What a state file holds; nothing if it is missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class _State:
    """The contents of STATE_FILE (or RELEASE_FILE), written back on save()."""

    def __init__(self, path: str | None) -> None:
        self.path = path
        self.data = read_state(path) if path else {}
        self._saved = dict(self.data)

    def save(self) -> bool:
        """Write what has changed. False if that failed or there is no file."""
        if self.path is None:
            return False
        if self.data != self._saved:
            try:
                atomic_write_json(self.path, self.data)
            except (OSError, TypeError, ValueError):
                return False
            self._saved = dict(self.data)
        return True

    def revert(self) -> None:
        """Back to what the file holds."""
        self.data = dict(self._saved)


def _held_back(state: Mapping[str, Any]) -> dict[str, str]:
    """The versions that failed their self-test, by package, unless another
    version of the app tested them: it may have passed an option that this one
    does not, or have given a slow PC less time."""
    record = state.get("held_back")
    if not isinstance(record, dict) or record.get("app_version") != __version__:
        return {}  # also a plain list: older versions did not record their own
    try:
        return dict(record.get("pins") or ())
    except (TypeError, ValueError):
        return {}


@dataclass(frozen=True)
class _Installing:
    """An install that is on record until it has ended well: the versions it
    brings and, for packages that were there before, the ones it replaces."""

    new: dict[str, str]
    old: dict[str, str]

    @classmethod
    def read(cls, state: Mapping[str, Any]) -> "_Installing | None":
        record = state.get("installing")
        if record is None:
            return None
        try:
            if isinstance(record, dict):
                return cls(dict(record["new"]), dict(record["old"]))
            return cls(dict(record), {})  # as written before the old ones were
        except (KeyError, TypeError, ValueError):
            return cls({}, {})


def _follows_nightly(current: str | None, state: Mapping[str, Any]) -> bool:
    """Whether yt-dlp is on the nightly channel.

    pip takes the highest version a specifier allows, so a stable release
    made after the last nightly replaces the nightly. That release is
    remembered as the "nightly holdover": while it is still installed, the
    channel is still nightly. A different final release means the user
    installed stable on purpose.
    """
    if current is None:
        return False
    return is_prerelease(current) or current == state.get("nightly_holdover")


def _on_nightly(run: _Run, unfinished: _Installing | None) -> bool:
    """Whether to look for nightlies. What an unfinished install left does not
    say: yt-dlp may be gone, or be a stable release that was to follow a
    nightly. Then the version it replaced does."""
    current = run.version_of("yt-dlp")
    if unfinished and current in (None, unfinished.new.get("yt-dlp")):
        current = unfinished.old.get("yt-dlp", current)
    return _follows_nightly(current, run.state.data)


def _remember_channel(run: _Run, nightly: bool) -> None:
    """Note a stable release that follows a nightly (see _follows_nightly)."""
    now = run.version_of("yt-dlp")
    if nightly and now is not None and not is_prerelease(now):
        run.state.data["nightly_holdover"] = now
    else:
        run.state.data.pop("nightly_holdover", None)


def _wanted(run: _Run) -> VersionLookup:
    """The installed versions, to ask for newer ones. A package that the install
    on record has lost counts as the version it had: otherwise nothing would ask
    for an optional one again, nor keep yt-dlp from going back."""
    lost = _Installing.read(run.state.data) or _Installing({}, {})
    return lambda name: run.version_of(name) or lost.old.get(canonical_name(name))


def _update(run: _Run) -> UpdateResult:
    unfinished = _Installing.read(run.state.data)
    nightly = _on_nightly(run, unfinished)
    damaged = False
    if unfinished is not None:
        run.progress("Checking the last update\u2026", False)
        damaged = _damaged(run, unfinished)
        if damaged or _half_done(run, unfinished):
            run.progress("Restoring the previous versions\u2026", False)
            _restore(run, unfinished)
            damaged = _damaged(run, unfinished)
        if not (damaged or _half_done(run, unfinished)):
            del run.state.data["installing"]
            _remember_channel(run, nightly)
    try:
        # Also when the restore did not help: a newer release may.
        result = _upgrade(run, nightly)
    except _StoppedError as stopped:
        result = stopped.result
    still_damaged = damaged and result.outcome is not Outcome.BROKEN
    if unfinished is not None and still_damaged and _damaged(run, unfinished):
        # Stays on record, so that the next start tries again.
        run.state.data.setdefault("installing", dataclasses.asdict(unfinished))
        return UpdateResult(
            Outcome.BROKEN,
            "The last update left yt-dlp or a package that belongs to it broken. "
            + _advice(run, unfinished),
        )
    return result


def _damaged(run: _Run, install: _Installing) -> bool:
    """Whether a package of *install* is gone or incomplete, or yt-dlp does not
    work. (An optional package that is gone would never be missed otherwise.)"""
    for name in install.new:
        if run.version_of(name) is None:
            if name in install.old:
                return True
        elif not run.files.intact(name):
            return True
    return not _self_test(run)


def _half_done(run: _Run, install: _Installing) -> bool:
    """Whether some packages are new and others still old: a set nobody tested,
    say a new yt-dlp beside the old version of its exact pin (yt-dlp-ejs)."""
    now = {name: run.version_of(name) for name in install.new}
    if any(
        version not in (install.new[name], install.old.get(name)) for name, version in now.items()
    ):
        return False  # the user has installed something else since
    return now != install.new and any(now[name] != old for name, old in install.old.items())


def _upgrade(run: _Run, nightly: bool) -> UpdateResult:
    state = run.state.data
    run.progress("Checking for updates\u2026", True)
    # Whatever happens to the folder afterwards is no reason to report a failed
    # update: Windows can hold on to the files of a pip that was just killed.
    with tempfile.TemporaryDirectory(
        prefix="yt-downloader-update-", ignore_cleanup_errors=True
    ) as tmp:
        pins = _check(run, tmp, nightly)
        held = _held_back(state)
        offered = _by_name(pins)
        holding = "yt-dlp" in held and offered.get("yt-dlp") == held["yt-dlp"]
        if holding:
            # That release stays out, whatever else is new. The other packages
            # still follow the yt-dlp that is installed; asking for those takes
            # a second check, which is no use while pip offers the same again.
            settled = not run.version_of("yt-dlp") or offered == state.get("nothing_else_in")
            pins = [] if settled else _check(run, tmp, nightly, stay=True)
        attempt = _by_name(pins) | ({"yt-dlp": held["yt-dlp"]} if holding else {})
        if (holding and not pins) or (pins and attempt == held):
            # The same versions failed their self-test last time; installing,
            # rolling back and testing twice again on every start helps nobody.
            if holding:
                state["nothing_else_in"] = offered
            shown = [("yt-dlp", held["yt-dlp"])] if holding else pins
            return UpdateResult(
                Outcome.HELD_BACK,
                f"Not reinstalling {_summarise([f'{name} {new}' for name, new in shown], 3)}:"
                " it failed its self-test last time",
            )
        if pins:
            wheels = os.path.join(tmp, "wheels")
            _download(run, pins, wheels)
            install = _put_on_record(run, _by_name(pins))
            result, failed_test = _install(run, pins, wheels, install)
            if result.outcome is not Outcome.BROKEN:
                del state["installing"]
            kept = _kept_wheels(run)
            if kept and result.outcome is Outcome.UPDATED:
                _keep_wheels(wheels, kept)
        else:
            state.pop("installing", None)  # half done, but pip has nothing to add
            result = UpdateResult(Outcome.CURRENT, "Dependencies are up to date")
            failed_test = False

    # Remember what the next start needs. Only a self-test failure is held
    # back: an install that failed (a locked file, say) may work
    # next time.
    if failed_test:
        versions = sorted([name, version] for name, version in attempt.items())
        state["held_back"] = {"app_version": __version__, "pins": versions}
    elif result.outcome is Outcome.UPDATED and not holding:
        state.pop("held_back", None)
        state.pop("nothing_else_in", None)
    if result.outcome is not Outcome.BROKEN:  # then the record still says it
        _remember_channel(run, nightly)
    return result


def _put_on_record(run: _Run, new: dict[str, str]) -> _Installing:
    """Note in the state file that *new* is being installed. The versions that
    an earlier, broken update replaced stay the ones to go back to."""
    old = {name: version for name in new if (version := run.version_of(name))}
    earlier = _Installing.read(run.state.data) or _Installing({}, {})
    install = _Installing(earlier.new | new, old | earlier.old)
    run.state.data["installing"] = dataclasses.asdict(install)
    run.state.save()
    return install


def _check(run: _Run, folder: str, nightly: bool, *, stay: bool = False) -> list[tuple[str, str]]:
    """(name, newest version) of every package to change; *stay* leaves yt-dlp
    itself alone. Tries again where that can help: once after a dropped
    connection, and once without yt-dlp's pins when they cannot be met (say, a
    pinned version has no wheel for this machine). Newer dependencies than
    yt-dlp was tested with beat no updates.
    """
    report_path = os.path.join(folder, "report.json")
    pinned = retry = True
    while True:
        requirements = runtime_requirements(_wanted(run), nightly, pinned, stay)
        cmd = build_check_command(requirements, report_path)
        # Any connection failure already means "could not check", so stop
        # there rather than wait for pip to fail on every package in turn.
        check = run.command("check", cmd, CHECK_TIMEOUT, run.cancel, _lost_connection)
        # A Skip that lands as pip exits cleanly still counts: the splash
        # already says it is skipping, and the install cannot be skipped.
        if check.cancelled or run.cancel.is_set():
            raise _StoppedError(Outcome.SKIPPED, "Update check skipped")
        lost = _lost_connection(check.stderr)
        if lost and retry and not _OFFLINE_RE.search(check.stderr):
            retry = False
            continue
        # Not when the index was out of reach: it has "no matching" anything then.
        if pinned and not (check.ok or lost) and _UNRESOLVABLE_RE.search(check.stderr):
            pinned = False
            continue
        if lost or not check.ok:
            raise _StoppedError(
                Outcome.CHECK_FAILED, f"Could not check for updates: {_index_error(check)}"
            )
        pins = _read_report(report_path)
        if (
            pinned
            and not stay
            and "yt-dlp" not in _by_name(pins)
            and _passed_over(run, folder, nightly)
        ):
            pinned = False
            continue
        return pins


def _passed_over(run: _Run, folder: str, nightly: bool) -> bool:
    """Whether the index has a newer yt-dlp than the installed one, after a
    check that found none. pip says nothing of a release whose pins it cannot
    meet as long as the installed one will do, and nor does it on nearly every
    other start, when there is none: so that is asked once a day."""
    if run.state.path is None or _within_a_day(run.state.data.get("asked_for_newer"), run.now()):
        return False
    report_path = os.path.join(folder, "newest.json")
    [yt_dlp, *_] = runtime_requirements(_wanted(run), nightly, pinned=False)
    cmd = build_check_command([yt_dlp], report_path, deps=False)
    answer = run.command("newer yt-dlp?", cmd, CHECK_TIMEOUT, run.cancel, _lost_connection)
    if answer.cancelled or run.cancel.is_set():
        raise _StoppedError(Outcome.SKIPPED, "Update check skipped")
    newest = None
    if answer.ok and not _lost_connection(answer.stderr):
        newest = _by_name(_read_report(report_path)).get("yt-dlp")
    if newest is not None and newest != _held_back(run.state.data).get("yt-dlp"):
        return True  # not on record as asked: the user may skip the download
    run.state.data["asked_for_newer"] = run.now()
    return False


def _lost_connection(stderr: str) -> bool:
    return _NETWORK_TROUBLE in stderr


def _read_report(path: str) -> list[tuple[str, str]]:
    # pip writes the report as UTF-8 regardless of the locale.
    with open(path, encoding="utf-8") as f:
        return parse_report(f.read())


def _by_name(pins: Iterable[tuple[str, str]]) -> dict[str, str]:
    return {canonical_name(name): version for name, version in pins}


def _download(run: _Run, pins: list[tuple[str, str]], dest: str) -> None:
    """Fetch the wheels of *pins* into *dest*, installing nothing."""
    run.progress(f"Downloading {_what(pins)}\u2026", True)
    # Unlike the check, not stopped at the first lost connection: pip tries
    # each file twice, and giving up would throw away the ones it already has.
    cmd = build_download_command(pins, dest)
    download = run.command("download", cmd, DOWNLOAD_TIMEOUT, run.cancel)
    if download.cancelled or run.cancel.is_set():
        raise _StoppedError(Outcome.SKIPPED, "Update skipped")
    if not download.ok:
        raise _StoppedError(
            Outcome.FAILED, f"Could not download the updates: {_index_error(download)}"
        )


def _install(
    run: _Run, pins: list[tuple[str, str]], wheels: str, record: _Installing
) -> tuple[UpdateResult, bool]:
    """Install *pins* from the folder *wheels*, or put everything back. Also
    says whether the new versions were all there and failed the self-test."""
    before = {name: run.version_of(name) for name, _ in pins}
    run.progress(f"Installing {_what(pins)}\u2026", False)
    # No cancel event: this phase must run to completion.
    cmd = build_install_command(pins, find_links=[wheels], index=False)
    install = run.command("install", cmd, INSTALL_TIMEOUT)

    run.progress("Verifying the update\u2026", False)
    if install.ok and _self_test(run):
        if any(run.version_of(name) != new for name, new in pins):
            # pip.ini with target/prefix/root: pip succeeded, somewhere else.
            elsewhere = UpdateResult(
                Outcome.FAILED,
                "pip reported success, but the new versions are not in this Python"
                " (check pip's target, prefix and root settings)",
            )
            return elsewhere, False
        changes = _yt_dlp_first(PackageChange(name, before[name], new) for name, new in pins)
        return UpdateResult(Outcome.UPDATED, _describe(changes), changes), False

    # Either pip stopped part-way — it keeps what it had already installed,
    # in an order it picks itself — or the new versions do not even import.
    # Both leave a set nobody tested: put the old one back.
    run.progress("Restoring the previous versions\u2026", False)
    _restore(run, record)
    left = _yt_dlp_first(
        PackageChange(name, before[name], new)
        for name, new in pins
        if before[name] is not None and run.version_of(name) == new
    )
    if _damaged(run, record):
        advice = _advice(run, record)
        result = UpdateResult(
            Outcome.BROKEN, f"The update broke yt-dlp and could not be undone. {advice}"
        )
    elif install.ok and left:
        result = UpdateResult(
            Outcome.FAILED, "The update failed its self-test and was only partly rolled back", left
        )
    elif install.ok:
        result = UpdateResult(
            Outcome.ROLLED_BACK, "The update failed its self-test and was rolled back"
        )
    else:
        failure = "Updates were only partly installed" if left else "Could not install updates"
        result = UpdateResult(Outcome.FAILED, f"{failure}: {_pip_error(install)}", left)
    return result, install.ok


def _restore(run: _Run, install: _Installing) -> None:
    """Put back the previous version of every package *install* changed, and the
    files of any it left incomplete: from the wheels at hand if they are all
    there, otherwise with the package index's help.
    Packages that were new are left in place: nothing else depends on them."""
    targets: list[tuple[str, str]] = []
    for name in install.new:
        now = run.version_of(name)
        target = install.old.get(name) or now
        intact = run.files.intact(name)
        if not intact:
            run.files.forget(name)
        if target and (now != target or not intact):
            targets.append((name, target))
    if not targets:
        return
    folders = [
        folder
        for folder in (_kept_wheels(run), os.environ.get(BUNDLED_WHEELS_ENV))
        if folder and os.path.isdir(folder)
    ]
    for index in (False, True) if folders else (True,):
        cmd = build_install_command(targets, find_links=folders, index=index, wheels_only=False)
        if run.command("rollback", cmd, INSTALL_TIMEOUT).ok:
            return


def _advice(run: _Run, install: _Installing) -> str:
    """How to repair by hand what *install* broke: back to the yt-dlp that
    worked, if it is known. Upgrading could only bring the bad one again."""

    def version_of(name: str) -> str | None:
        key = canonical_name(name)
        if key == "yt-dlp" and key in install.new:
            return install.old.get(key)
        return install.old.get(key) or install.new.get(key) or run.version_of(name)

    return repair_advice(runtime_requirements(version_of, stay=True))


def repair_advice(requirements: Sequence[str] = ("yt-dlp[default,pin]",)) -> str:
    """The command that reinstalls *requirements* in this Python, for people to
    copy: "python" may be another one than the app's."""
    # Not pythonw.exe, which would say nothing at all.
    python = re.sub(r"pythonw\.exe$", "python.exe", sys.executable, flags=re.IGNORECASE)
    parts = [python, "-m", "pip", "install", "--force-reinstall"]
    # Quoted unless it is plain: "&" and "(" mean something to the shells too.
    command = " ".join(
        part if re.fullmatch(r"[\w.:\\/+~-]+", part) else f'"{part}"'
        for part in [*parts, *requirements]
    )
    # PowerShell would take a quoted program for a piece of text.
    where = "In Command Prompt, run" if sys.platform == "win32" else "Run"
    return f"{where}: {command}"


def _kept_wheels(run: _Run) -> str | None:
    return os.path.join(os.path.dirname(run.state.path), KEPT_WHEELS) if run.state.path else None


def _keep_wheels(installed: str, kept: str) -> None:
    """Copy the wheels in *installed* to *kept*, in place of the versions they
    replaced. Failing costs a later rollback its local copy, nothing more."""

    def package(filename: str) -> str:
        return canonical_name(filename.split("-", 1)[0])

    with contextlib.suppress(OSError):
        os.makedirs(kept, exist_ok=True)
        wheels = os.listdir(installed)
        for wheel in wheels:
            # Under its own name only once complete: pip trusts what it finds.
            part = os.path.join(kept, wheel + ".part")
            shutil.copyfile(os.path.join(installed, wheel), part)
            os.replace(part, os.path.join(kept, wheel))
        replaced = {package(wheel) for wheel in wheels}
        for old in os.listdir(kept):
            if old not in wheels and package(old) in replaced:
                os.remove(os.path.join(kept, old))


def _self_test(run: _Run) -> bool:
    """Try the app's own options and a download on the installed yt-dlp, in a
    fresh interpreter (see _self_test_script)."""
    cmd = [sys.executable, "-P", "-c", _SELF_TEST]
    result = run.command("self-test", cmd, SELF_TEST_TIMEOUT)
    if result.timed_out:
        # On a slow PC the first import after an update, which compiles
        # everything, can take that long. The second finds it done.
        result = run.command("self-test", cmd, SELF_TEST_TIMEOUT)
    return result.ok


def _is_yt_dlp(name: str) -> bool:
    return canonical_name(name) == "yt-dlp"


def _yt_dlp_first(changes: Iterable[PackageChange]) -> tuple[PackageChange, ...]:
    """Report order: the package users care about leads (sort is stable)."""
    return tuple(sorted(changes, key=lambda change: not _is_yt_dlp(change.name)))


def _summarise(items: Sequence[str], limit: int) -> str:
    """The first *limit* items, then a count: keeps status lines one or two
    lines long however many packages changed."""
    more = len(items) - limit
    return ", ".join(items[:limit]) + (f" and {more} more" if more > 0 else "")


def _what(pins: Sequence[tuple[str, str]]) -> str:
    """Which packages, for a progress message: "2 updates: yt-dlp, certifi"."""
    names = [name for name, _ in sorted(pins, key=lambda pin: not _is_yt_dlp(pin[0]))]
    return f"{len(pins)} update{'s' if len(pins) != 1 else ''}: {_summarise(names, 4)}"


def _describe(changes: Sequence[PackageChange]) -> str:
    return "Updated " + _summarise([f"{change.name} {change.new}" for change in changes], 3)


def _index_error(result: CommandResult) -> str:
    """Why a command that reads the package index failed."""
    if not result.timed_out and _NETWORK_TROUBLE in result.stderr:
        return "no connection to the package index"
    return _pip_error(result)


def _pip_error(result: CommandResult) -> str:
    """pip's first ERROR line, which names the cause; later ones restate it."""
    if result.timed_out:
        return "timed out"
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    text = errors[0] if errors else lines[-1] if lines else f"exit code {result.returncode}"
    text = text.removeprefix("ERROR:").strip()
    return text if len(text) <= 200 else text[:197] + "..."


# ---------------------------------------------------------------------------
# New versions of the app itself
# ---------------------------------------------------------------------------


def _fetch_latest_release() -> Any:
    """GitHub's description of the latest release. The request carries nothing
    about the user, nor which version they run."""
    request = urllib.request.Request(
        _RELEASE_API,
        headers={"User-Agent": "YT-Downloader", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
        return json.loads(response.read(1_000_000))


def newer_app_release(
    record_path: str = _DEFAULT_PATH,
    *,
    fetch: Callable[[], Any] | None = None,  # default: _fetch_latest_release
    now: Callable[[], float] = time.time,
) -> tuple[str, str] | None:
    """(version, page address) of a release newer than this one, else None.

    Asks GitHub at most once a day, failures included, and remembers the answer
    in *record_path* (default: RELEASE_FILE). Never raises, but may take
    seconds: call it from a worker thread, and not when updates are switched off.
    """
    record = _State(RELEASE_FILE if record_path is _DEFAULT_PATH else record_path)
    try:
        if not _within_a_day(record.data.get("checked"), now()):
            # On record before asking: without a file to remember it in, the
            # app would ask at every start.
            record.data["checked"] = now()
            if not record.save():
                return None
            release = (fetch or _fetch_latest_release)()
            record.data["version"] = str(release["tag_name"]).removeprefix("v")
            record.data["url"] = str(release["html_url"])
            record.save()
        version, url = record.data["version"], record.data["url"]
        newer = _release_number(version) > _release_number(__version__)
        # The app opens this address: only ever a page of its own project.
        ours = _RELEASE_PAGE_RE.fullmatch(url) is not None and ".." not in url
        return (version, url) if newer and ours else None
    except Exception:  # no news: offline, an answer or a record that makes no sense
        return None


def _within_a_day(then: object, now: float) -> bool:
    """Whether *then*, a recorded time, is less than a day before *now*. Not if
    it makes no sense, nor if the clock has been set back since."""
    return isinstance(then, int | float) and 0 <= now - then < _DAY_SECONDS


def _release_number(version: str) -> tuple[int, ...]:
    """ "1.10.0" as (1, 10), so that versions compare by number. ValueError for
    anything but a final release."""
    if not re.fullmatch(r"\d+(\.\d+)*", version, re.ASCII):
        raise ValueError(f"not a release number: {version!r}")
    return tuple(int(part) for part in re.sub(r"(\.0+)+$", "", version).split("."))


class _UpdateLog:
    """The last update's pip output, kept for troubleshooting (see README)."""

    _MAX_LINES = 200  # per stream; enough for any real error, bounded for the file

    def __init__(self) -> None:
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._lines = [f"YT Downloader dependency update, {now}", f"Python: {sys.executable}"]

    def add(self, label: str, cmd: Sequence[str], result: CommandResult) -> None:
        status = f"exit code {result.returncode}"
        if result.cancelled:
            status += " (cancelled)"
        elif result.timed_out:
            status += " (timed out)"
        self._lines += ["", f"== {label}: {' '.join(cmd)}", status]
        for name, text in (("stdout", result.stdout), ("stderr", result.stderr)):
            if text.strip():
                self._lines += [f"-- {name}:", *text.rstrip().splitlines()[-self._MAX_LINES :]]

    def write(self, path: str, result: UpdateResult) -> None:
        self._lines += ["", f"Result: {result.outcome} - {result.message}"]
        with contextlib.suppress(OSError), open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self._lines) + "\n")
