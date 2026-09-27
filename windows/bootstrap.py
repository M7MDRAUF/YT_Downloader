"""First start of the Windows build: a private virtual environment, then the app.

``YT Downloader.exe`` runs this with the bundled interpreter
(``runtime/pythonw.exe -E -s app/bootstrap.py``). The app itself then runs from
a virtual environment in ``%LOCALAPPDATA%\\YT_Downloader\\venv``:

- the startup update (updater.py) only ever changes an environment the app
  owns, and a venv is that. A frozen executable would pin yt-dlp to whatever
  version it was built with, and YouTube breaks old versions within weeks.
- the bundled interpreter stays untouched, so the folder can live anywhere,
  including somewhere read-only.

The venv is (re)built from the wheels bundled beside the runtime, offline,
whenever it is missing, half-built, or belongs to another runtime folder or
Python version (the app folder moved, or a new build shipped a new Python).

Standard library only, like everything that runs before the update.
"""

import contextlib
import datetime
import glob
import json
import os
import platform
import subprocess
import sys
import zipfile
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import launcher
import updater
from config import DATA_DIR
from updater import CommandResult, Outcome, Progress, UpdateResult

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(APP_DIR)
RUNTIME = os.path.join(ROOT, "runtime")
WHEELS = os.path.join(ROOT, "wheels")

MARKER = "yt-downloader-venv.json"
SETUP_LOG = os.path.join(DATA_DIR, "setup.log")
SETUP_LOCK = os.path.join(DATA_DIR, ".yt_setup.lock")
# Local wheels only, so seconds rather than minutes; generous for slow disks
# and antivirus scanning every new file.
SETUP_TIMEOUT = 600.0

# Installed by name from the bundled wheels. ">=0.dev0" names a pre-release,
# so a nightly yt-dlp wheel is accepted (pip refuses pre-releases otherwise).
SEED_REQUIREMENTS = ("yt-dlp[default]>=0.dev0", "Pillow")

Runner = updater.Runner


def default_venv_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local"
    )
    return os.path.join(base, "YT_Downloader", "venv")


def expected_marker(runtime: str = RUNTIME) -> dict[str, str]:
    """What a venv built by this copy of the app records about itself."""
    return {
        "runtime": os.path.normcase(os.path.abspath(runtime)),
        "python": platform.python_version(),
    }


def venv_ready(venv: str, expected: Mapping[str, str]) -> bool:
    """True if *venv* was fully built for this runtime folder and Python."""
    if not os.path.isfile(os.path.join(venv, "Scripts", "pythonw.exe")):
        return False
    try:
        with open(os.path.join(venv, MARKER), encoding="utf-8") as f:
            marker: object = json.load(f)
    except (OSError, ValueError):
        return False
    return marker == dict(expected)


def setup(
    venv: str,
    progress: Progress,
    *,
    runner: Runner = updater.run_command,
    python: str = sys.executable,
    wheels: str = WHEELS,
    marker: Mapping[str, str] | None = None,
    log_path: str | None = None,
) -> UpdateResult:
    """Build *venv* from the bundled interpreter and wheels.

    Three steps, each measured on a real first start: ``venv`` without pip
    (ensurepip installs and compiles pip: seconds), pip unpacked from its wheel
    (pip will not install itself from its own wheel on Windows: "To modify
    pip, please run ..."), then everything else with ``--no-compile``
    (compiling ~2000 modules tripled the time; Python compiles the few it
    imports on first use). The marker that makes the venv "ready" is written
    last, so a setup that dies part-way is simply redone on the next start.
    """
    log = [f"YT Downloader first-start setup, {datetime.datetime.now():%Y-%m-%d %H:%M:%S}"]
    result = _build(venv, progress, runner, python, wheels, log)
    if result.outcome is Outcome.UPDATED:
        with open(os.path.join(venv, MARKER), "w", encoding="utf-8") as f:
            json.dump(dict(marker if marker is not None else expected_marker()), f)
    if log_path:
        with contextlib.suppress(OSError), open(log_path, "w", encoding="utf-8") as f:
            f.write("\n".join([*log, "", f"Result: {result.message}", ""]))
    return result


def _build(
    venv: str, progress: Progress, runner: Runner, python: str, wheels: str, log: list[str]
) -> UpdateResult:
    pip_wheels = sorted(glob.glob(os.path.join(wheels, "pip-*.whl")))
    if not pip_wheels:
        return _failed(f"no pip wheel in {wheels}")

    def run(cmd: list[str]) -> CommandResult:
        outcome = runner(cmd, SETUP_TIMEOUT, None)
        log.extend(["", "== " + " ".join(cmd), f"exit code {outcome.returncode}"])
        log.extend([outcome.stdout, outcome.stderr])
        return outcome

    progress("Creating the app's Python environment\u2026", False)
    created = run([python, "-m", "venv", "--clear", "--without-pip", venv])
    if not created.ok:
        return _failed(_reason(created))

    try:
        with zipfile.ZipFile(pip_wheels[-1]) as wheel:
            wheel.extractall(os.path.join(venv, "Lib", "site-packages"))
    except (OSError, zipfile.BadZipFile) as exc:
        log.extend(["", f"== unpack {pip_wheels[-1]}", repr(exc)])
        return _failed(f"the bundled pip wheel is unusable ({exc})")

    progress("Installing yt-dlp and its dependencies\u2026", False)
    installed = run(
        [
            os.path.join(venv, "Scripts", "python.exe"),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--find-links",
            wheels,
            "--only-binary=:all:",
            "--no-compile",
            "--disable-pip-version-check",
            "--no-input",
            *SEED_REQUIREMENTS,
        ]
    )
    if not installed.ok:
        return _failed(_reason(installed))
    return UpdateResult(Outcome.UPDATED, "The app's Python environment is ready")


def _failed(reason: str) -> UpdateResult:
    return UpdateResult(Outcome.FAILED, f"First-start setup failed: {reason}")


def _reason(result: CommandResult) -> str:
    if result.timed_out:
        return "timed out"
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    text = errors[0] if errors else lines[-1] if lines else f"exit code {result.returncode}"
    return text.removeprefix("ERROR:").strip()


def app_command(venv: str, argv: Sequence[str], app_dir: str = APP_DIR) -> list[str]:
    """The app, run by the venv's interpreter (-E: no stray PYTHON* settings)."""
    return [
        os.path.join(venv, "Scripts", "pythonw.exe"),
        "-E",
        os.path.join(app_dir, "gui.py"),
        *argv,
    ]


def _launch(cmd: Sequence[str]) -> None:
    subprocess.Popen(
        list(cmd),
        cwd=os.path.dirname(cmd[2]),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _setup_splash(cancel: Any) -> launcher.Splash:
    return launcher.UpdateSplash(
        cancel,
        title="Setting up YouTube Downloader",
        message="Preparing the first start\u2026",
        skippable=False,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    venv: str | None = None,
    marker: Mapping[str, str] | None = None,
    runner: Runner = updater.run_command,
    launch: Callable[[list[str]], Any] = _launch,
    show_message: Callable[..., None] = launcher.show_message,
    splash_factory: Callable[[Any], launcher.Splash] = _setup_splash,
    acquire_lock: Callable[[], Any] = lambda: launcher.acquire_instance_lock(SETUP_LOCK),
    app_dir: str = APP_DIR,
    wheels: str = WHEELS,
) -> int:
    """Make sure the venv is ready, then start the app from it."""
    args = sys.argv[1:] if argv is None else list(argv)
    venv = venv or default_venv_dir()
    expected = expected_marker() if marker is None else marker

    if not venv_ready(venv, expected):
        lock = acquire_lock()
        if lock is None:
            # Another start is building the venv; it opens the app when done.
            show_message(
                "YouTube Downloader",
                "YouTube Downloader is being set up and will open in a moment.",
            )
            return 0
        try:
            # It may have become ready while this start waited for the lock.
            if not venv_ready(venv, expected):
                result = launcher.run_update_with_splash(
                    update=lambda progress, _cancel: setup(
                        venv,
                        progress,
                        runner=runner,
                        wheels=wheels,
                        marker=expected,
                        log_path=SETUP_LOG,
                    ),
                    splash_factory=splash_factory,
                )
                if result.outcome is not Outcome.UPDATED:
                    show_message(
                        "YouTube Downloader could not start",
                        f"{result.message}\n\nThe setup log is at:\n{SETUP_LOG}",
                        error=True,
                    )
                    return 1
        finally:
            with contextlib.suppress(OSError):
                lock.close()

    launch(app_command(venv, args, app_dir=app_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
