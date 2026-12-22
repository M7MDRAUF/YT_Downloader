"""Start a finished Windows build for the first time, as a PC with nothing installed would.

    python windows/check_build.py "dist/YT-Downloader-1.1.0-windows-x64.zip"

Takes the zip (what people get) or the app folder. No window opens and nothing
of this machine's is used or changed:

1. ``setup``: the bundled runtime builds the app's environment with
   app/bootstrap.py, exactly as on a first start.
2. ``probe``: that environment loads the app's own modules and yt-dlp, and
   runs Deno, ffmpeg and ffprobe where the app itself finds them.

LOCALAPPDATA and APPDATA are temporary, so an installed copy of the app is
left alone, and PATH holds only Windows: a Deno or ffmpeg this machine has
must not hide that the build came without one.
"""

import argparse
import importlib
import os
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from collections.abc import Mapping
from typing import Any

# Generous: antivirus scans every new file of the runtime and the environment.
_STEP_TIMEOUT = 900


def new_pc_environment(profile: str, environ: Mapping[str, str]) -> dict[str, str]:
    """*environ* with an empty user profile in *profile* and no program of this machine's."""
    windows = environ.get("SYSTEMROOT", r"C:\Windows")
    return {
        **environ,
        "PATH": os.pathsep.join([os.path.join(windows, "System32"), windows]),
        "LOCALAPPDATA": os.path.join(profile, "Local"),
        "APPDATA": os.path.join(profile, "Roaming"),
    }


def app_folder(build: str, temp: str) -> str:
    """The app folder: *build* itself, or the one in the zip *build*, unpacked into *temp*."""
    if not build.lower().endswith(".zip"):
        return build
    with zipfile.ZipFile(build) as archive:
        archive.extractall(temp)
        return os.path.join(temp, archive.namelist()[0].partition("/")[0])


def check(build: str) -> None:
    """Run both steps on *build*, or exit saying which one failed."""
    with tempfile.TemporaryDirectory(prefix="yt first start ", ignore_cleanup_errors=True) as temp:
        temp = os.path.realpath(temp)  # GitHub's runners have an 8.3 name for theirs
        root = app_folder(build, temp)
        env = new_pc_environment(temp, os.environ)
        venv = os.path.join(env["LOCALAPPDATA"], "YT_Downloader", "venv")
        for step, python in (
            ("setup", os.path.join(root, "runtime", "python.exe")),
            ("probe", os.path.join(venv, "Scripts", "python.exe")),
        ):
            print(f"- {step}", flush=True)
            # -E and -s as the launcher passes them; -P: not the bootstrap.py
            # beside this file; -B: a folder being checked stays as built.
            flags = ["-E", "-s", "-P", "-B", "-X", "utf8"]
            app = os.path.join(root, "app")
            result = subprocess.run(
                [python, *flags, os.path.abspath(__file__), "--step", step, "--profile", temp, app],
                cwd=root,
                env=env,
                timeout=_STEP_TIMEOUT,
            )
            if result.returncode != 0:
                raise SystemExit(f"The first start failed at: {step}")
    print("The first start works.")


def _in_new_profile(profile: str | None) -> bool:
    """True if this process runs in *profile* and nothing is in it yet, as
    check() left it. The user's own AppData always has something in it."""
    if not profile:
        return False
    folders = new_pc_environment(profile, {})
    return all(
        os.environ.get(name) == folders[name] and not os.path.exists(folders[name])
        for name in ("LOCALAPPDATA", "APPDATA")
    )


def _setup(app: str, profile: str | None) -> None:
    """Runs on the bundled runtime: build the environment.

    bootstrap.setup() replaces whatever environment it finds, so this refuses
    to run where that could be the one of an installed copy of the app.
    """
    if not _in_new_profile(profile):
        raise SystemExit("--step setup only runs in the temporary profile this script makes")
    bootstrap: Any = _app_module(app, "bootstrap")
    venv = bootstrap.default_venv_dir()
    result = bootstrap.setup(venv, lambda text, *_: print(" ", text), log_path=bootstrap.SETUP_LOG)
    print(" ", result.message)
    if not bootstrap.venv_ready(venv, bootstrap.expected_marker()):
        with open(bootstrap.SETUP_LOG, encoding="utf-8") as log:
            raise SystemExit(log.read())


def _probe(app: str) -> None:
    """Runs in the environment the setup built: is everything there, and does it run?"""
    download: Any = _app_module(app, "download")
    # gui brings in the rest of the app; loading it opens no window.
    for name in ("launcher", "gui", "yt_dlp", "yt_dlp_ejs", "PIL"):
        importlib.import_module(name)
    print("  yt-dlp", download.get_ydl_version())
    if sysconfig.get_platform() != "win-amd64":
        print("  Deno and ffmpeg are not part of this build")
        return
    deno, folder = download._find_deno(), download.find_ffmpeg()
    if not deno:
        raise SystemExit("The app finds no Deno in its environment")
    if not folder:
        raise SystemExit("The app finds no bundled ffmpeg and ffprobe")
    _first_line(deno, "--version")
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        _first_line(os.path.join(folder, name), "-version")
    _check_options(download)


def _check_options(download: Any) -> None:
    """yt-dlp itself accepts the ffmpeg that the app's options name."""
    yt_dlp: Any = importlib.import_module("yt_dlp")
    ffmpeg: Any = importlib.import_module("yt_dlp.postprocessor.ffmpeg")
    download.get_cookies_browser = lambda: None  # never open a browser's cookies here
    with yt_dlp.YoutubeDL(download.build_ydl_opts(quiet=True)) as ydl:
        processor = ffmpeg.FFmpegPostProcessor(ydl)
        if not (processor.available and processor.probe_available):
            raise SystemExit("yt-dlp cannot use the bundled ffmpeg")


def _app_module(app: str, name: str) -> Any:
    if app not in sys.path:
        sys.path.insert(0, app)
    return importlib.import_module(name)


def _first_line(program: str, flag: str) -> None:
    """Run *program*; print where it is and the first line it says."""
    result = subprocess.run(
        [program, flag], check=True, capture_output=True, text=True, errors="replace", timeout=120
    )
    print(f"  {result.stdout.splitlines()[0]}\n    {program}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("build", help="the zip, or the app folder")
    # For check() alone: what it runs in the build's own interpreters.
    parser.add_argument("--step", choices=("setup", "probe"), help=argparse.SUPPRESS)
    parser.add_argument("--profile", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    build = os.path.abspath(args.build)
    if args.step == "setup":
        _setup(build, args.profile)
    elif args.step == "probe":
        _probe(build)
    else:
        check(build)


if __name__ == "__main__":
    main()
