"""First start of the Windows build: a private virtual environment, then the app.

``YT Downloader.exe`` runs this with the bundled interpreter
(``runtime/pythonw.exe -E -s -X utf8 -X faulthandler app/bootstrap.py``) and
waits for it: unless it exits with 0 or EXIT_REPORTED, the launcher shows
what it wrote to stderr. The app itself then runs, its output going to
``launcher.GUI_LOG``, from a virtual environment in
``%LOCALAPPDATA%\\YT_Downloader\\venv``:

- the startup update (updater.py) only ever changes an environment the app
  owns, and a venv is that. A frozen executable would pin yt-dlp to whatever
  version it was built with, and YouTube breaks old versions within weeks.
- the bundled interpreter stays untouched, so the folder can live anywhere,
  including somewhere read-only.

The venv is (re)built from the wheels bundled beside the runtime, offline,
whenever it is missing, half-built, belongs to another runtime folder, Python
version or version of the app (the app folder moved, or a new build shipped
other wheels), or the app asked for it to be (``launcher.REPAIR_MARKER_ENV``).

Standard library only, like everything that runs before the update.
"""

import contextlib
import ctypes
import datetime
import glob
import json
import os
import subprocess
import sys
import traceback
import zipfile
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import launcher
import updater
from config import DATA_DIR, atomic_write_json
from updater import CommandResult, Outcome, Progress, UpdateResult
from version import __version__

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(APP_DIR)
RUNTIME = os.path.join(ROOT, "runtime")
WHEELS = os.path.join(ROOT, "wheels")

MARKER = "yt-downloader-venv.json"
SETUP_LOG = os.path.join(DATA_DIR, "setup.log")
# Local wheels only, so seconds rather than minutes; generous for slow disks
# and antivirus scanning every new file.
SETUP_TIMEOUT = 600.0
# How much of pip's error fits in the message box; the setup log keeps it all.
REASON_CHARS = 300

# Failed, and said why in a message box. YT Downloader.exe (launcher.c) shows
# an error of its own for any exit code but this and 0.
EXIT_REPORTED = 64

Runner = updater.Runner


def seed_requirements(wheels: str) -> list[str]:
    """What the first start installs, by name, from the bundled *wheels*.

    ">=0.dev0" names a pre-release, so a nightly yt-dlp wheel is accepted (pip
    refuses pre-releases otherwise). Deno only when it was bundled: it has no
    wheel for Windows on ARM64.
    """
    extras = ["default", "pin"]
    if glob.glob(os.path.join(glob.escape(wheels), "deno-*.whl")):
        extras += ["deno", "pin-deno"]
    return [f"yt-dlp[{','.join(extras)}]>=0.dev0", "Pillow"]


def default_venv_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local"
    )
    return os.path.join(base, "YT_Downloader", "venv")


def expected_marker(runtime: str = RUNTIME) -> dict[str, str]:
    """What a venv built by this copy of the app records about itself.

    The runtime folder as the file system resolves it (reaching it through a
    junction or a subst drive is not a move), Python's minor version (a bug-fix
    release keeps the ABI the venv's compiled packages were built for), and the
    app's version: a new build may bring packages the old one did not have.
    """
    return {
        "app": __version__,
        "runtime": os.path.normcase(os.path.realpath(runtime)),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
    }


def venv_ready(venv: str, expected: Mapping[str, str]) -> bool:
    """True if *venv* was fully built by this version of the app for this
    runtime folder and Python, and the interpreter its pyvenv.cfg names is
    still there.

    The venv's launcher looks for Python at exactly that path: had the venv
    been built through a junction, subst or mapped drive that has since gone,
    every start would fail although the marker, made of real paths, matches.
    """
    if not os.path.isfile(os.path.join(venv, "Scripts", "pythonw.exe")):
        return False
    try:
        with open(os.path.join(venv, MARKER), encoding="utf-8") as f:
            marker: object = json.load(f)
    except (OSError, ValueError):
        return False
    home = _venv_home(venv)
    return (
        marker == dict(expected)
        and home is not None
        and os.path.normcase(os.path.realpath(home)) == expected.get("runtime")
    )


def _venv_home(venv: str) -> str | None:
    """The interpreter folder *venv*'s pyvenv.cfg points at."""
    try:
        with open(os.path.join(venv, "pyvenv.cfg"), encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.partition("=")
                if sep and key.strip().lower() == "home":
                    return value.strip()
    except (OSError, UnicodeDecodeError):
        return None
    return None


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
    """Build *venv* from the bundled interpreter and wheels. Never raises.

    Three steps, each measured on a real first start: ``venv`` without pip
    (ensurepip installs and compiles pip: seconds), pip unpacked from its wheel
    (pip will not install itself from its own wheel on Windows: "To modify
    pip, please run ..."), then everything else with ``--no-compile``
    (compiling ~2000 modules up front took 14-17 s of a 23 s setup; Python
    compiles the few it imports on first use).
    """
    log = [f"YT Downloader first-start setup, {datetime.datetime.now():%Y-%m-%d %H:%M:%S}"]
    try:
        result = _build(
            venv,
            progress,
            runner,
            python,
            wheels,
            marker if marker is not None else expected_marker(),
            log,
        )
    except Exception as exc:  # a message and a log beat a start that silently dies
        log.extend(["", traceback.format_exc().rstrip()])
        result = _failed(str(exc) or type(exc).__name__)
    if log_path:
        with contextlib.suppress(OSError), open(log_path, "w", encoding="utf-8") as f:
            f.write("\n".join([*log, "", f"Result: {result.message}", ""]))
    return result


def _build(
    venv: str,
    progress: Progress,
    runner: Runner,
    python: str,
    wheels: str,
    marker: Mapping[str, str],
    log: list[str],
) -> UpdateResult:
    # The marker goes first and comes back last: whatever a setup that stops
    # part-way leaves behind never passes for a finished environment.
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(venv, MARKER))

    pip_wheels = sorted(glob.glob(os.path.join(glob.escape(wheels), "pip-*.whl")))
    if not pip_wheels:
        return _failed(f"no pip wheel in {wheels}")

    def run(cmd: list[str]) -> CommandResult:
        outcome = runner(cmd, SETUP_TIMEOUT, None)
        log.extend(["", "== " + " ".join(cmd), f"exit code {outcome.returncode}"])
        log.extend([outcome.stdout, outcome.stderr])
        return outcome

    # An update that could not be undone is one reason to be here, and the
    # bundled versions would only be updated to the same release again.
    state_file = os.path.join(venv, updater.STATE_NAME)
    held_back = updater.read_state(state_file).get("held_back")

    progress("Creating the app's Python environment\u2026", False)
    # From the interpreter's real path, which pyvenv.cfg then records (see
    # venv_ready), and isolated from this machine's PYTHON* settings and user
    # site-packages.
    created = run([os.path.realpath(python), "-I", "-m", "venv", "--clear", "--without-pip", venv])
    if held_back:
        # Straight away: a setup that fails from here on starts over next time.
        with contextlib.suppress(OSError):
            atomic_write_json(state_file, {"held_back": held_back})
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
            "-P",  # no pip.py from the folder the app was started in
            "-m",
            "pip",
            "install",
            "--isolated",  # a pip.ini meant for the user's own projects has no say here
            "--no-index",
            "--find-links",
            wheels,
            "--only-binary=:all:",
            "--no-compile",
            "--disable-pip-version-check",
            "--no-input",
            *seed_requirements(wheels),
        ]
    )
    if not installed.ok:
        return _failed(_reason(installed))
    atomic_write_json(os.path.join(venv, MARKER), dict(marker))
    return UpdateResult(Outcome.UPDATED, "The app's Python environment is ready")


def _failed(reason: str) -> UpdateResult:
    return UpdateResult(Outcome.FAILED, f"First-start setup failed: {reason}")


def _reason(result: CommandResult) -> str:
    if result.timed_out:
        return "timed out"
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    text = errors[0] if errors else lines[-1] if lines else f"exit code {result.returncode}"
    text = text.removeprefix("ERROR:").strip()
    return text if len(text) <= REASON_CHARS else text[: REASON_CHARS - 1] + "\u2026"


def app_command(venv: str, argv: Sequence[str], app_dir: str = APP_DIR) -> list[str]:
    """The app, run by the venv's interpreter: -E, no stray PYTHON* settings;
    faulthandler, a native crash still leaves a Python traceback in the log."""
    return [
        os.path.join(venv, "Scripts", "pythonw.exe"),
        "-E",
        "-X",
        "faulthandler",
        os.path.join(app_dir, "gui.py"),
        *argv,
    ]


def _launch(
    cmd: Sequence[str], cwd: str, environment: Mapping[str, str]
) -> "subprocess.Popen[bytes]":
    """Start the app, its output going to launcher.GUI_LOG.

    A fresh one per start, unless a copy of the app is running: this start will
    then only say so, and must not wipe what that copy has written. Windows
    refuses to delete a file that is open.
    """
    with contextlib.suppress(OSError):
        os.remove(launcher.GUI_LOG)
    try:
        output: Any = open(launcher.GUI_LOG, "ab")  # noqa: SIM115 - the child writes to it
    except OSError:
        output = subprocess.DEVNULL
    try:
        return subprocess.Popen(
            list(cmd),
            cwd=cwd,
            env=dict(environment),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
        )
    finally:
        if output is not subprocess.DEVNULL:
            output.close()


def _message_box(title: str, text: str, error: bool = False) -> None:
    """A native message box: it needs no Tk, which may be the broken part."""
    if sys.platform == "win32":
        icon = 0x10 if error else 0x40  # MB_ICONERROR, MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, text, title, icon | 0x10000)  # MB_SETFOREGROUND
    else:
        launcher.show_message(title, text, error)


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
    launch: Callable[[list[str], str, Mapping[str, str]], Any] = _launch,
    show_message: Callable[..., None] = _message_box,
    splash_factory: Callable[[Any], launcher.Splash] = _setup_splash,
    acquire_lock: Callable[[], Any] = launcher.acquire_instance_lock,
    app_dir: str = APP_DIR,
    wheels: str = WHEELS,
) -> int:
    """Make sure the venv is ready, then start the app from it."""
    args = sys.argv[1:] if argv is None else list(argv)
    venv = venv or default_venv_dir()
    expected = expected_marker() if marker is None else marker

    if not venv_ready(venv, expected):
        # The app's own lock: setup replaces the venv a running copy of the app
        # has loaded files from, and two setups at once would break it.
        try:
            lock = acquire_lock()
        except OSError as exc:
            show_message(
                "YouTube Downloader could not start", launcher.lock_failure_text(exc), error=True
            )
            return EXIT_REPORTED
        if lock is None:
            show_message(
                "YouTube Downloader",
                "YouTube Downloader is already open, or still getting ready. If no "
                "window appears, close any YouTube Downloader windows and start it again.",
            )
            return 0
        result: UpdateResult | None = None
        try:
            # Another start may have finished it since the check above.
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
        finally:
            with contextlib.suppress(OSError):
                lock.close()
        if result is not None and result.outcome is not Outcome.UPDATED:
            show_message(
                "YouTube Downloader could not start",
                f"{result.message}\n\nThe setup log is at:\n{SETUP_LOG}",
                error=True,
            )
            return EXIT_REPORTED

    launch(
        app_command(venv, args, app_dir=app_dir),
        app_dir,
        {
            **os.environ,
            launcher.REPAIR_MARKER_ENV: os.path.join(venv, MARKER),
            updater.BUNDLED_WHEELS_ENV: wheels,
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
