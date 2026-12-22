"""Test doubles shared across test modules.

Lives here rather than in conftest.py so both pytest and mypy can import it
by a normal module path.
"""

import contextlib
import json
import os
import re
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from http.cookiejar import Cookie
from typing import Any
from unittest import mock

import yt_dlp.cookies
from packaging.requirements import Requirement
from packaging.version import Version

from updater import CommandResult


def no_network() -> None:
    """In place of anything that would ask a server."""
    raise OSError("tests may not use the network")


# ---------------------------------------------------------------------------
# Browsers
# ---------------------------------------------------------------------------

# What a browser that is signed in to YouTube holds, as "domain name".
SIGNED_IN = (".youtube.com LOGIN_INFO", ".youtube.com SAPISID")


@contextlib.contextmanager
def cookie_stores_locked() -> Iterator[list[str]]:
    """Refuse every attempt to open a real browser's cookies, and list them.

    A test has to look at the list: the app takes a refusal for a browser that
    is not installed.
    """
    opened: list[str] = []

    def refuse(browser: str, *_args: Any, **_kwargs: Any) -> None:
        opened.append(browser)
        raise AssertionError(f"tests may not open the cookies of {browser}")

    with mock.patch.object(yt_dlp.cookies, "extract_cookies_from_browser", refuse):
        yield opened


class FakeBrowsers:
    """Stands in for the yt-dlp function that reads a browser's cookies.

    *cookies* maps a browser to what it holds ("domain name"), or to the error
    that reading it ends with. Any other browser is not installed.
    """

    def __init__(self, **cookies: Sequence[str] | Exception) -> None:
        self.cookies = cookies
        self.opened: list[str] = []
        self.on_open: Callable[[str], object] = lambda _browser: None

    def __call__(self, browser: str, *_args: Any) -> yt_dlp.cookies.YoutubeDLCookieJar:
        self.opened.append(browser)
        self.on_open(browser)
        held = self.cookies.get(browser, FileNotFoundError(f"could not find {browser} cookies"))
        if isinstance(held, Exception):
            raise held
        jar = yt_dlp.cookies.YoutubeDLCookieJar()
        for cookie in held:
            domain, name = cookie.split()
            jar.set_cookie(
                Cookie(
                    version=0,
                    name=name,
                    value="secret",
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=True,
                    domain_initial_dot=domain.startswith("."),
                    path="/",
                    path_specified=True,
                    secure=True,
                    expires=None,
                    discard=False,
                    comment=None,
                    comment_url=None,
                    rest={},
                )
            )
        return jar


# ---------------------------------------------------------------------------
# pip
# ---------------------------------------------------------------------------


def canonical(name: str) -> str:
    """PEP 503 name normalisation, written out here so the fake does not
    borrow the code under test's own helper."""
    return re.sub(r"[-_.]+", "-", name).lower()


# Copied from real pip 26.3 runs: one line per lost connection, naming its cause.
RETRY_WARNING = (
    "WARNING: Retrying (Retry(total=0, connect=None, read=None, redirect=None, status=None)) "
    "after connection broken by '{cause}': /simple/{name}/"
)
NO_DNS = (
    "NameResolutionError(\"HTTPSConnection(host='pypi.org', port=443): Failed to resolve "
    "'pypi.org' ([Errno 11001] getaddrinfo failed)\")"
)
CONNECT_TIMEOUT = (
    "ConnectTimeoutError(HTTPSConnection(host='pypi.org', port=443), "
    "'Connection to pypi.org timed out. (connect timeout=10.0)')"
)
DROPPED = (
    "ConnectionResetError(10054, 'An existing connection was forcibly closed by the remote "
    "host', None, 10054, None)"
)

# pip options that take a value; everything else not starting with "-" is a
# requirement.
_OPTIONS_WITH_VALUES = {
    "--report",
    "--upgrade-strategy",
    "--timeout",
    "--retries",
    "--progress-bar",
    "--dest",
    "--find-links",
}


def wheel_name(name: str, version: str) -> str:
    return f"{canonical(name).replace('-', '_')}-{version}-py3-none-any.whl"


# Part of no yt-dlp install unless its extra, or the package itself, is asked for.
_OPTIONAL = {"curl-cffi", "deno", "secretstorage", "pillow"}


def _names_prerelease(requirement: str) -> bool:
    """True if the requirement's *specifier* names a pre-release, which is the
    one case where pip considers pre-releases without ``--pre``. Only the
    specifier counts: the "b3" in "urllib3" is part of a name."""
    specifier = re.sub(r"^[A-Za-z0-9._-]+(\[[^\]]*\])?", "", requirement)
    return re.search(r"\d(?:\.dev|a|b|rc)\d", specifier) is not None


def pip_report(pins: Sequence[tuple[str, str]], requested: Sequence[str] = ()) -> dict[str, Any]:
    """An installation report with the same structure pip writes."""
    return {
        "version": "1",
        "pip_version": "26.2.1",
        "install": [
            {
                "download_info": {
                    "url": "https://files.pythonhosted.org/packages/00/00/"
                    f"{name.replace('-', '_')}-{version}-py3-none-any.whl",
                    "archive_info": {
                        "hashes": {"sha256": "0" * 64},
                        "hash": "sha256=" + "0" * 64,
                    },
                },
                "is_direct": False,
                "is_yanked": False,
                "requested": name in requested,
                **({"requested_extras": ["default"]} if name == "yt-dlp" else {}),
                "metadata": {
                    "metadata_version": "2.4",
                    "name": name,
                    "version": version,
                    "summary": f"{name} \u2014 test double",
                    # Real metadata is full of non-Latin-1 text and pip writes it
                    # as raw UTF-8. Byte 0x81 (in the UTF-8 for "Á") is
                    # undefined in cp1252, so reading the report with Windows'
                    # default encoding raises instead of silently misreading.
                    "author_email": "\u00c1d\u00e1m \u010eur\u010dek <adam@example.org>",
                    "requires_python": ">=3.10",
                },
            }
            for name, version in pins
        ],
        "environment": {
            "implementation_name": "cpython",
            "implementation_version": "3.14.7",
            "os_name": "nt",
            "platform_machine": "AMD64",
            "platform_python_implementation": "CPython",
            "platform_release": "11",
            "platform_system": "Windows",
            "platform_version": "10.0.26200",
            "python_full_version": "3.14.7",
            "python_version": "3.14",
            "sys_platform": "win32",
        },
    }


@dataclass
class PipCall:
    kind: str  # "check" | "ask" (is there a newer yt-dlp?) | "download" | "install" | "self-test"
    cmd: list[str]
    timeout: float | None
    cancel: threading.Event | None
    stop_when: Callable[[str], bool] | None


@dataclass
class FakePip:
    """Plays pip's part for updater tests: a fake environment plus a fake index.

    It follows what real pip does with the commands the updater emits, so
    tests can assert on the resulting environment instead of on the command
    text:

    - a resolve (``--report``) upgrades only what the options allow: nothing
      without ``--upgrade``, only the named packages unless the strategy is
      ``eager``, and pre-releases only for a requirement whose specifier names
      one (or for everything under ``--pre``) -- and then, like pip, it takes
      the *highest* allowed version, so a stable release newer than the
      newest nightly wins. A release in ``sdist_only`` has no wheel: without
      ``--only-binary=:all:`` pip picks it when it is newest and runs its
      build code to get its metadata (recorded in ``builds``). Without
      ``--dry-run`` a resolve also installs, exactly like pip.
    - yt-dlp's ``pin`` extra holds dependencies at exactly the versions that
      ``pins`` lists for the chosen yt-dlp. When a yt-dlp's pins cannot be met
      (``unpinnable``), pip takes an older one as far as the specifier allows:
      one from ``older``, or without a word the installed one. It reports
      ResolutionImpossible only when that leaves none. ``--no-deps`` ignores
      all of that and looks at the named packages alone.
    - a download puts the pinned wheels into ``--dest`` and installs nothing.
    - a pinned install refuses a version in ``sdist_only`` under
      ``--only-binary=:all:`` (no wheel to take), and otherwise
      applies ``name==version`` in pip's own order — not
      the order given: unrelated requirements go in reverse name order
      (seen in a real run: yt-dlp, websockets, urllib3, ...) — and stops at
      the first pin listed in ``failing_pins``, keeping what it already
      applied. A version that is already there is left as it is, also when
      its files are ``damaged``. ``--no-index`` leaves it only the wheels in
      the ``--find-links`` folders; one missing wheel stops it before it
      changes anything.
    - the self-test (``python -c``) fails while any ``broken`` version is
      installed or yt-dlp is ``damaged``.
    - it also plays updater.InstalledFiles: ``intact`` and ``forget``.
    - with ``redirect_installs`` (pip configured with ``target``/``prefix``),
      installs report success but land outside the environment.

    Offline (``offline`` is the reason pip gives for it), each index request
    costs seconds (Windows takes ~2s to refuse even a loopback connection), so
    ``index_requests`` counts how many the check got through before
    ``stop_when`` ended it. ``dropped_checks`` counts checks still to lose
    their connection, after which the network is back.
    """

    installed: dict[str, str]
    latest: dict[str, str]
    prereleases: dict[str, str] = field(default_factory=dict)
    pins: dict[str, dict[str, str]] = field(default_factory=dict)
    unpinnable: set[str] = field(default_factory=set)
    older: tuple[str, ...] = ()
    sdist_only: dict[str, str] = field(default_factory=dict)
    redirect_installs: bool = False
    broken: set[tuple[str, str]] = field(default_factory=set)
    damaged: set[str] = field(default_factory=set)
    failing_pins: set[str] = field(default_factory=set)
    offline: str = ""
    dropped_checks: int = 0
    download_times_out: bool = False
    check_error: str | None = None
    check_times_out: bool = False
    calls: list[PipCall] = field(default_factory=list)
    index_requests: int = 0
    builds: list[str] = field(default_factory=list)

    def version_of(self, name: str) -> str | None:
        return self.installed.get(canonical(name))

    def intact(self, name: str) -> bool:
        return canonical(name) not in self.damaged

    def forget(self, name: str) -> None:
        self.installed.pop(canonical(name), None)  # its files stay as they are

    def kinds(self) -> list[str]:
        return [call.kind for call in self.calls]

    def __call__(
        self,
        cmd: Sequence[str],
        timeout: float | None = None,
        cancel: threading.Event | None = None,
        stop_when: Callable[[str], bool] | None = None,
    ) -> CommandResult:
        args = list(cmd)
        if "-c" in args[1:3]:
            kind = "self-test"
        elif "--report" in args:
            kind = "ask" if "--no-deps" in args else "check"
        else:
            kind = args[args.index("pip") + 1]
        self.calls.append(PipCall(kind, args, timeout, cancel, stop_when))
        if kind in ("check", "ask"):
            return self._resolve(args, cancel, stop_when)
        if kind == "self-test":
            return self._self_test()
        if kind == "download":
            return self._download(args, cancel)
        return self._install(args)

    # -- behaviours ---------------------------------------------------------

    def _resolve(
        self,
        args: list[str],
        cancel: threading.Event | None,
        stop_when: Callable[[str], bool] | None,
    ) -> CommandResult:
        if cancel is not None and cancel.is_set():
            return CommandResult(returncode=1, stdout="", stderr="", cancelled=True)
        if self.check_times_out:
            return CommandResult(returncode=1, stdout="", stderr="", timed_out=True)
        if self.check_error is not None:
            return CommandResult(returncode=1, stdout="", stderr=self.check_error + "\n")

        report_path = args[args.index("--report") + 1]
        lost = self.offline
        if self.dropped_checks:
            self.dropped_checks -= 1
            lost = DROPPED
        if lost:
            # Verified against real pip: every index request fails after one
            # retry warning, the installed versions still satisfy the
            # requirements, and pip exits 0 with an empty report.
            warnings: list[str] = []
            for name in self.latest:
                self.index_requests += 1
                warnings.append(RETRY_WARNING.format(name=name, cause=lost) + "\n")
                if stop_when is not None and stop_when(warnings[-1]):
                    # Killed by the runner: no report, exit code from the kill.
                    return CommandResult(returncode=1, stdout="", stderr="".join(warnings))
            self._write(report_path, [], [])
            return CommandResult(returncode=0, stdout="", stderr="".join(warnings))

        requested = {canonical(Requirement(req).name): req for req in self._requirements(args)}
        yt_dlp = Requirement(requested.get("yt-dlp", "yt-dlp"))
        pinned = "pin" in yt_dlp.extras
        upgrade = "--upgrade" in args
        eager = (
            "--upgrade-strategy" in args and args[args.index("--upgrade-strategy") + 1] == "eager"
        )
        global_pre = "--pre" in args
        wheels_only = "--only-binary=:all:" in args
        alone = "--no-deps" in args
        chosen = self.installed.get("yt-dlp", "")

        pins: list[tuple[str, str]] = []
        for name in sorted(self.latest, key=lambda name: name != "yt-dlp"):
            stable, installed = self.latest[name], self.installed.get(name)
            if alone and name not in requested:
                continue
            if name in _OPTIONAL and not {name} & (requested.keys() | yt_dlp.extras):
                continue
            if installed is not None and (not upgrade or (not eager and name not in requested)):
                continue  # already satisfied and pip was not asked to upgrade it
            wants_pre = global_pre or _names_prerelease(requested.get(name, ""))
            candidates = [stable]
            if installed is not None:
                candidates.append(installed)  # pip keeps it when nothing newer is allowed
            if name == "yt-dlp":
                candidates += self.older
            if wants_pre and name in self.prereleases:
                candidates.append(self.prereleases[name])
            if not wheels_only and name in self.sdist_only:
                candidates.append(self.sdist_only[name])
            if name == "yt-dlp":
                candidates = [
                    version
                    for version in candidates
                    if yt_dlp.specifier.contains(version, prereleases=True)
                    and not (pinned and not alone and version in self.unpinnable)
                ]
                if not candidates:
                    # Copied from a real run.
                    return CommandResult(
                        returncode=1,
                        stdout="",
                        stderr=(
                            f"ERROR: Cannot install {requested[name]} because these package "
                            "versions have conflicting dependencies.\n"
                            "ERROR: ResolutionImpossible: for help visit https://pip.pypa.io/\n"
                        ),
                    )
            elif pinned and name in self.pins.get(chosen, {}):
                candidates = [self.pins[chosen][name]]  # exactly this one, even if it is older
            target = max(candidates, key=Version)
            if name == "yt-dlp":
                chosen = target
            if self.sdist_only.get(name) == target:
                self.builds.append(f"{name}=={target}")  # setup code ran
            if installed != target:
                pins.append((name, target))

        self._write(report_path, pins, list(requested))
        if "--dry-run" not in args:
            self.installed.update(pins)  # a report without --dry-run installs too
        return CommandResult(returncode=0, stdout="", stderr="")

    def _download(self, args: list[str], cancel: threading.Event | None) -> CommandResult:
        dest = args[args.index("--dest") + 1]
        for pin in self._requirements(args):
            if cancel is not None and cancel.is_set():
                return CommandResult(returncode=1, stdout="", stderr="", cancelled=True)
            if self.download_times_out:
                return CommandResult(returncode=1, stdout="", stderr="", timed_out=True)
            name, _, version = pin.partition("==")
            if self.offline:
                warning = RETRY_WARNING.format(name=name, cause=self.offline) + "\n"
                return self._no_matching_distribution(pin, warning)
            if "--only-binary=:all:" in args and self.sdist_only.get(canonical(name)) == version:
                return self._no_matching_distribution(pin)
            os.makedirs(dest, exist_ok=True)
            with open(os.path.join(dest, wheel_name(name, version)), "wb") as f:
                f.write(b"PK")
        return CommandResult(returncode=0, stdout="", stderr="")

    @staticmethod
    def _no_matching_distribution(pin: str, before: str = "") -> CommandResult:
        return CommandResult(
            returncode=1,
            stdout="",
            stderr=(
                f"{before}ERROR: Could not find a version that satisfies the requirement {pin}"
                f" (from versions: none)\nERROR: No matching distribution found for {pin}\n"
            ),
        )

    def _install(self, args: list[str]) -> CommandResult:
        pins = self._requirements(args)
        folders = [args[i + 1] for i, arg in enumerate(args) if arg == "--find-links"]
        has_index = "--no-index" not in args and not self.offline
        for pin in pins:
            name, _, version = pin.partition("==")
            wheel = wheel_name(name, version)
            if any(os.path.isfile(os.path.join(folder, wheel)) for folder in folders):
                continue
            source_only = self.sdist_only.get(canonical(name)) == version
            if not has_index or (source_only and "--only-binary=:all:" in args):
                return self._no_matching_distribution(pin)
        for pin in sorted(pins, key=lambda pin: canonical(pin.split("==")[0]), reverse=True):
            name, _, version = pin.partition("==")
            if self.installed.get(canonical(name)) == version:
                continue  # "Requirement already satisfied"
            if pin in self.failing_pins:
                return CommandResult(
                    returncode=1,
                    stdout="",
                    stderr=(
                        "ERROR: Could not install packages due to an OSError: [WinError 32] "
                        "The process cannot access the file because it is being used by "
                        f"another process: '{pin.split('==')[0]}'\n"
                    ),
                )
            if not self.redirect_installs:
                self.installed[canonical(name)] = version
                self.damaged.discard(canonical(name))
        return CommandResult(returncode=0, stdout="", stderr="")

    def _self_test(self) -> CommandResult:
        if "yt-dlp" in self.damaged or self.broken & self.installed.items():
            return CommandResult(
                returncode=1,
                stdout="",
                stderr="Traceback (most recent call last):\nImportError: broken build\n",
            )
        return CommandResult(
            returncode=0, stdout=self.installed.get("yt-dlp", "") + "\n", stderr=""
        )

    # -- plumbing -----------------------------------------------------------

    @staticmethod
    def _requirements(args: list[str]) -> list[str]:
        reqs: list[str] = []
        skip_next = False
        for arg in args[args.index("pip") + 2 :]:  # past: python -P -m pip install
            if skip_next:
                skip_next = False
            elif arg in _OPTIONS_WITH_VALUES:
                skip_next = True
            elif not arg.startswith("-"):
                reqs.append(arg)
        return reqs

    @staticmethod
    def _write(path: str, pins: list[tuple[str, str]], requested: list[str]) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(pip_report(pins, requested), f, ensure_ascii=False)
