"""Test doubles shared across test modules.

Lives here rather than in conftest.py so both pytest and mypy can import it
by a normal module path.
"""

import json
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from packaging.version import Version

from updater import CommandResult


class FakeYDL:
    """A stand-in for ``yt_dlp.YoutubeDL`` recording how it was driven."""

    instances: ClassVar[list["FakeYDL"]] = []

    def __init__(self, opts: dict[str, Any] | None = None) -> None:
        self.opts = opts or {}
        self.extract_calls: list[tuple[str, bool]] = []
        self.download_calls: list[list[str]] = []
        self.process_calls: list[dict[str, Any]] = []
        self.info: dict[str, Any] | None = {"title": "T", "duration": 61}
        FakeYDL.instances.append(self)

    def __enter__(self) -> "FakeYDL":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def extract_info(self, url: str, download: bool = True) -> dict[str, Any] | None:
        self.extract_calls.append((url, download))
        return self.info

    def download(self, urls: list[str]) -> None:
        self.download_calls.append(urls)

    def process_info(self, info: dict[str, Any]) -> None:
        self.process_calls.append(info)


# ---------------------------------------------------------------------------
# pip
# ---------------------------------------------------------------------------


def canonical(name: str) -> str:
    """PEP 503 name normalisation, written out here so the fake does not
    borrow the code under test's own helper."""
    return re.sub(r"[-_.]+", "-", name).lower()


# Copied from a real pip 26.2 run against an unreachable index.
RETRY_WARNING = (
    "WARNING: Retrying (Retry(total=0, connect=None, read=None, redirect=None, status=None)) "
    "after connection broken by 'NewConnectionError(\"HTTPSConnection(host='pypi.org', "
    "port=443): Failed to establish a new connection: [WinError 10061] No connection could "
    "be made because the target machine actively refused it\")': /simple/{name}/"
)

# pip options that take a value; everything else not starting with "-" is a
# requirement.
_OPTIONS_WITH_VALUES = {
    "--report",
    "--upgrade-strategy",
    "--timeout",
    "--retries",
    "--progress-bar",
}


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
    kind: str  # "check" | "install" | "self-test"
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
    - a pinned install refuses a version in ``sdist_only`` under
      ``--only-binary=:all:`` (no wheel to take), and otherwise
      applies ``name==version`` in pip's own order — not
      the order given: unrelated requirements go in reverse name order
      (seen in a real run: yt-dlp, websockets, urllib3, ...) — and stops at
      the first pin listed in ``failing_pins``, keeping what it already
      applied.
    - the self-test (``python -c``) fails while any ``broken`` version is
      installed.
    - with ``redirect_installs`` (pip configured with ``target``/``prefix``),
      installs report success but land outside the environment.

    Offline, each index request costs seconds (Windows takes ~2s to refuse
    even a loopback connection), so ``index_requests`` counts how many the
    check got through before ``stop_when`` ended it.
    """

    installed: dict[str, str]
    latest: dict[str, str]
    prereleases: dict[str, str] = field(default_factory=dict)
    sdist_only: dict[str, str] = field(default_factory=dict)
    redirect_installs: bool = False
    broken: set[tuple[str, str]] = field(default_factory=set)
    failing_pins: set[str] = field(default_factory=set)
    offline: bool = False
    check_error: str | None = None
    check_times_out: bool = False
    calls: list[PipCall] = field(default_factory=list)
    index_requests: int = 0
    builds: list[str] = field(default_factory=list)

    def version_of(self, name: str) -> str | None:
        return self.installed.get(canonical(name))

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
        if "--report" in args:
            kind = "check"
        elif args[1:2] == ["-c"]:
            kind = "self-test"
        else:
            kind = "install"
        self.calls.append(PipCall(kind, args, timeout, cancel, stop_when))
        if kind == "check":
            return self._resolve(args, cancel, stop_when)
        if kind == "self-test":
            return self._self_test()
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
        if self.offline:
            # Verified against real pip: every index request fails after one
            # retry warning, the installed versions still satisfy the
            # requirements, and pip exits 0 with an empty report.
            warnings: list[str] = []
            for name in self.latest:
                self.index_requests += 1
                warnings.append(RETRY_WARNING.format(name=name) + "\n")
                if stop_when is not None and stop_when(warnings[-1]):
                    # Killed by the runner: no report, exit code from the kill.
                    return CommandResult(returncode=1, stdout="", stderr="".join(warnings))
            self._write(report_path, [], [])
            return CommandResult(returncode=0, stdout="", stderr="".join(warnings))

        requirements = self._requirements(args)
        requested = {
            canonical(re.split(r"[\[<>=!~;\s]", req, maxsplit=1)[0]): req for req in requirements
        }
        upgrade = "--upgrade" in args
        eager = (
            "--upgrade-strategy" in args and args[args.index("--upgrade-strategy") + 1] == "eager"
        )
        global_pre = "--pre" in args
        wheels_only = "--only-binary=:all:" in args

        pins: list[tuple[str, str]] = []
        for name, stable in self.latest.items():
            installed = self.installed.get(name)
            if installed is not None and (not upgrade or (not eager and name not in requested)):
                continue  # already satisfied and pip was not asked to upgrade it
            wants_pre = global_pre or _names_prerelease(requested.get(name, ""))
            candidates = [stable]
            if wants_pre and name in self.prereleases:
                candidates.append(self.prereleases[name])
            if not wheels_only and name in self.sdist_only:
                candidates.append(self.sdist_only[name])
            target = max(candidates, key=Version)
            if self.sdist_only.get(name) == target:
                self.builds.append(f"{name}=={target}")  # setup code ran
            if installed != target:
                pins.append((name, target))

        self._write(report_path, pins, list(requested))
        if "--dry-run" not in args:
            self.installed.update(pins)  # a report without --dry-run installs too
        return CommandResult(returncode=0, stdout="", stderr="")

    def _install(self, args: list[str]) -> CommandResult:
        pins = [arg for arg in args if "==" in arg and not arg.startswith("-")]
        for pin in sorted(pins, key=lambda pin: canonical(pin.split("==")[0]), reverse=True):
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
            name, _, version = pin.partition("==")
            if "--only-binary=:all:" in args and self.sdist_only.get(canonical(name)) == version:
                return CommandResult(
                    returncode=1,
                    stdout="",
                    stderr=(
                        f"ERROR: Could not find a version that satisfies the requirement {pin}"
                        " (from versions: none)\n"
                    ),
                )
            if not self.redirect_installs:
                self.installed[canonical(name)] = version
        return CommandResult(returncode=0, stdout="", stderr="")

    def _self_test(self) -> CommandResult:
        if any((name, version) in self.broken for name, version in self.installed.items()):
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
        for arg in args[4:]:  # past: python -m pip install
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
