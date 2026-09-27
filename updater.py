"""Keep the app's runtime dependencies current.

Every GUI start upgrades yt-dlp and everything it depends on *before* anything
imports them (``launcher.py`` owns that ordering). The order matters: Windows
refuses to replace a loaded extension module (brotli, pycryptodomex and
websockets all ship one), and upgrading a package that is already imported
leaves the process running a mix of old and new modules.

The upgrade runs in two phases so that the only part that may be abandoned is
the part that changes nothing:

1. **check** — ``pip install --dry-run --report``: resolve the newest versions
   and list what would change. Safe to kill, so Skip and the timeout apply.
2. **install** — install exactly the versions the check chose, then import
   yt-dlp in a fresh interpreter. If that self-test fails, put the previous
   versions back. pip is never killed here: an interrupted install can leave a
   package half removed.

Standard library only: this module is imported before any third-party package.
"""

import contextlib
import datetime
import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import IO, Any, Protocol

from config import DATA_DIR

DISABLE_FLAG = "--no-update"
DISABLE_ENV = "YT_DOWNLOADER_NO_UPDATE"
LOG_FILE = os.path.join(DATA_DIR, "update.log")

# The check only reads the index, so it can be given up on; pip's own
# --timeout/--retries below bound each network call inside it.
CHECK_TIMEOUT = 120.0
# Last resort only. pip's socket timeouts stop a stalled download long before
# this, and killing an install is exactly what the phase split avoids.
INSTALL_TIMEOUT = 900.0
# The first import after an upgrade compiles every .pyc, which is slow on a
# synced folder (OneDrive) or a cold disk.
SELF_TEST_TIMEOUT = 120.0

_POLL_SECONDS = 0.1

# yt-dlp extras whose packages are optional: kept current *through the extra*
# (so yt-dlp's own version caps apply) but only when the user installed them.
_OPTIONAL_YT_DLP_EXTRAS: dict[str, str] = {
    "curl-cffi": "curl_cffi",
    "deno": "deno",
    "secretstorage": "secretstorage",
}
# The app's own optional packages: upgraded when present, never installed.
_OPTIONAL_PACKAGES = ("Pillow",)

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

_SELF_TEST = (
    "import yt_dlp\n"
    "with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True}):\n"
    "    pass\n"
    "print(yt_dlp.version.__version__)\n"
)

# Windows: stop each pip run from flashing a console window when the GUI was
# started with pythonw.
_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Outcome(StrEnum):
    UPDATED = "updated"  # newer versions installed and verified
    CURRENT = "current"  # nothing to update
    SKIPPED = "skipped"  # the user skipped the check
    UNAVAILABLE = "unavailable"  # this environment must not be touched
    CHECK_FAILED = "check failed"  # the index could not be read; nothing changed
    FAILED = "failed"  # some or all installs failed; what is installed still works
    ROLLED_BACK = "rolled back"  # an update failed its self-test and was undone
    BROKEN = "broken"  # an update failed its self-test and could not be undone


_SEVERITY: dict[Outcome, str] = {
    Outcome.UPDATED: "success",
    Outcome.CURRENT: "idle",
    Outcome.SKIPPED: "idle",
    Outcome.UNAVAILABLE: "idle",
    Outcome.CHECK_FAILED: "warn",
    Outcome.FAILED: "warn",
    Outcome.ROLLED_BACK: "warn",
    Outcome.BROKEN: "error",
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
        return "Auto-update skipped: yt-dlp was already loaded (restart the app to update)"
    if not _pip_available():
        return "Auto-update unavailable: pip is not installed for this Python"
    if _externally_managed():
        return "Auto-update unavailable: this Python is managed by the OS package manager"
    if _installed_from_source("yt-dlp"):
        return "Auto-update skipped: yt-dlp was installed from source, not from PyPI"
    return None


def _pip_available() -> bool:
    return importlib.util.find_spec("pip") is not None


def _externally_managed() -> bool:
    """PEP 668: pip refuses to modify a distro's Python outside a virtualenv."""
    if sys.prefix != sys.base_prefix:
        return False
    stdlib = sysconfig.get_path("stdlib")
    return bool(stdlib) and os.path.isfile(os.path.join(stdlib, "EXTERNALLY-MANAGED"))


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
    except importlib.metadata.PackageNotFoundError:
        return None


_PRE_RELEASE_RE = re.compile(r"\d[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview|dev)\d*(?![a-z])")


def is_prerelease(version: str) -> bool:
    """PEP 440 pre-release or dev release. A local label (``+...``) is ignored."""
    public = version.split("+", 1)[0].lower()
    return _PRE_RELEASE_RE.search(public) is not None


def canonical_name(name: str) -> str:
    """PEP 503 normalised distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def runtime_requirements(version_of: VersionLookup = installed_version) -> list[str]:
    """The requirement strings whose whole dependency tree gets upgraded."""
    extras = ["default"]
    extras += [extra for extra, dist in _OPTIONAL_YT_DLP_EXTRAS.items() if version_of(dist)]
    yt_dlp = f"yt-dlp[{','.join(extras)}]"
    current = version_of("yt-dlp")
    if current and is_prerelease(current):
        # Stay on the nightly channel. A specifier that names a pre-release
        # lets pip consider pre-releases for yt-dlp alone; --pre would pull
        # alphas of urllib3, requests and everything else as well.
        yt_dlp += f">={current}"
    return [yt_dlp, *(name for name in _OPTIONAL_PACKAGES if version_of(name))]


def build_check_command(requirements: Sequence[str], report_path: str) -> list[str]:
    """pip resolving the newest versions of the whole tree, installing nothing."""
    return [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--upgrade",
        # The default "only-if-needed" leaves dependencies alone whenever the
        # installed version still satisfies yt-dlp's range.
        "--upgrade-strategy",
        "eager",
        "--dry-run",
        "--quiet",
        "--report",
        report_path,
        *_PIP_ARGS,
        *requirements,
    ]


def build_install_command(pins: Sequence[tuple[str, str]]) -> list[str]:
    """pip installing exactly *pins*. --no-deps: the check already resolved the
    full set, and a second resolution could pick different versions."""
    return [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--no-deps",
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


# ---------------------------------------------------------------------------
# Running pip
# ---------------------------------------------------------------------------


def run_command(
    cmd: Sequence[str],
    timeout: float | None = None,
    cancel: threading.Event | None = None,
    stop_when: Callable[[str], bool] | None = None,
) -> CommandResult:
    """Run *cmd*, killing it on *timeout*, when *cancel* is set, or as soon as
    a line of its stderr satisfies *stop_when*. Never raises."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PIP_NO_INPUT="1")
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
    log_path: str | None = LOG_FILE,
) -> UpdateResult:
    """Upgrade the runtime dependency tree. Never raises: the app must start
    whatever happens here, so every failure becomes a result."""
    log = _UpdateLog()
    try:
        result = _update(
            progress or (lambda _message, _skippable: None),
            cancel or threading.Event(),
            runner,
            version_of,
            log,
        )
    except Exception as exc:
        result = UpdateResult(Outcome.FAILED, f"Update failed: {exc}")
    if log_path:
        log.write(log_path, result)
    return result


def _update(
    progress: Progress,
    cancel: threading.Event,
    runner: Runner,
    version_of: VersionLookup,
    log: "_UpdateLog",
) -> UpdateResult:
    progress("Checking for updates\u2026", True)
    with tempfile.TemporaryDirectory(prefix="yt-downloader-update-") as tmp:
        report_path = os.path.join(tmp, "report.json")
        cmd = build_check_command(runtime_requirements(version_of), report_path)
        # Any connection failure already means "could not check", so stop
        # there rather than wait for pip to fail on every package in turn.
        check = runner(cmd, CHECK_TIMEOUT, cancel, lambda line: _NETWORK_TROUBLE in line)
        log.add("check", cmd, check)
        if check.cancelled:
            return UpdateResult(Outcome.SKIPPED, "Update check skipped")
        if not check.ok or _NETWORK_TROUBLE in check.stderr:
            return UpdateResult(
                Outcome.CHECK_FAILED, f"Could not check for updates: {_check_error(check)}"
            )
        # pip writes the report as UTF-8 regardless of the locale.
        with open(report_path, encoding="utf-8") as f:
            pins = parse_report(f.read())

    if not pins:
        return UpdateResult(Outcome.CURRENT, "Dependencies are up to date")
    return _install(pins, progress, runner, version_of, log)


def _install(
    pins: list[tuple[str, str]],
    progress: Progress,
    runner: Runner,
    version_of: VersionLookup,
    log: "_UpdateLog",
) -> UpdateResult:
    before = {name: version_of(name) for name, _ in pins}
    names = [name for name, _ in sorted(pins, key=lambda pin: not _is_yt_dlp(pin[0]))]
    count = f"{len(pins)} update{'s' if len(pins) != 1 else ''}"
    progress(f"Installing {count}: {_summarise(names, 4)}\u2026", False)
    cmd = build_install_command(pins)
    # No cancel event: this phase must run to completion.
    install = runner(cmd, INSTALL_TIMEOUT, None)
    log.add("install", cmd, install)

    progress("Verifying the update\u2026", False)
    if install.ok and _self_test(runner, log):
        changes = _yt_dlp_first(PackageChange(name, before[name], new) for name, new in pins)
        return UpdateResult(Outcome.UPDATED, _describe(changes), changes)

    # Either pip stopped part-way — it keeps what it had already installed,
    # in an order it picks itself, so a new yt-dlp can end up beside old
    # versions of its exact pins (yt-dlp-ejs) — or the new versions do not
    # even import. Both leave a set nobody tested: put the old one back.
    progress("Restoring the previous versions\u2026", False)
    _restore(before, runner, version_of, log)
    if not _self_test(runner, log):
        return UpdateResult(
            Outcome.BROKEN,
            "The update broke yt-dlp and could not be undone. "
            'Run: python -m pip install -U "yt-dlp[default]"',
        )
    left = _yt_dlp_first(
        PackageChange(name, before[name], new)
        for name, new in pins
        if before[name] is not None and version_of(name) == new
    )
    if install.ok:
        if not left:
            return UpdateResult(
                Outcome.ROLLED_BACK, "The update failed its self-test and was rolled back"
            )
        return UpdateResult(
            Outcome.FAILED, "The update failed its self-test and was only partly rolled back", left
        )
    reason = _pip_error(install)
    if not left:
        return UpdateResult(Outcome.FAILED, f"Could not install updates: {reason}")
    return UpdateResult(Outcome.FAILED, f"Updates were only partly installed: {reason}", left)


def _restore(
    before: Mapping[str, str | None], runner: Runner, version_of: VersionLookup, log: "_UpdateLog"
) -> None:
    """Reinstall the previous version of every package the install changed.
    Packages that were new are left in place: nothing else depends on them."""
    previous = [
        (name, old) for name, old in before.items() if old is not None and version_of(name) != old
    ]
    if previous:
        cmd = build_install_command(previous)
        log.add("rollback", cmd, runner(cmd, INSTALL_TIMEOUT, None))


def _self_test(runner: Runner, log: "_UpdateLog") -> bool:
    """Import yt-dlp and build a YoutubeDL in a fresh interpreter."""
    cmd = [sys.executable, "-c", _SELF_TEST]
    result = runner(cmd, SELF_TEST_TIMEOUT, None)
    log.add("self-test", cmd, result)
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


def _describe(changes: Sequence[PackageChange]) -> str:
    return "Updated " + _summarise([f"{change.name} {change.new}" for change in changes], 3)


def _check_error(check: CommandResult) -> str:
    if check.timed_out:
        return "timed out"
    if _NETWORK_TROUBLE in check.stderr:
        return "no connection to the package index"
    return _pip_error(check)


def _pip_error(result: CommandResult) -> str:
    """pip's first ERROR line, which names the cause; later ones restate it."""
    if result.timed_out:
        return "timed out"
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    text = errors[0] if errors else lines[-1] if lines else f"exit code {result.returncode}"
    text = text.removeprefix("ERROR:").strip()
    return text if len(text) <= 200 else text[:197] + "..."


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
