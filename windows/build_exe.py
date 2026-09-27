"""Build the portable Windows app: ``dist/YT Downloader/`` and a zip of it.

    python windows/build_exe.py [--channel auto|stable|nightly] [--out dist] [--no-zip]

The result::

    YT Downloader/
      YT Downloader.exe   native launcher: runs app/bootstrap.py on runtime/pythonw.exe
      runtime/            the CPython this build runs on, trimmed (no tests, no site-packages)
      app/                the app's modules, bootstrap.py and assets/icon.ico
      wheels/             yt-dlp[default], its dependencies and Pillow: an offline first start
      README.md, LICENSE

On its first start the app builds a virtual environment in
``%LOCALAPPDATA%\\YT_Downloader\\venv`` from ``wheels/`` and from then on keeps it
current like any other install (updater.py). Nobody needs Python installed.

Needs: Windows, a python.org CPython (the one running this; it is copied),
network access for ``pip download``, and MinGW-w64 ``gcc`` and ``windres`` on
PATH for the launcher (for example ``winget install BrechtSanders.WinLibs.POSIX.UCRT``).
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:  # run as a script: make the app's modules importable
    sys.path.insert(0, REPO)

from updater import installed_version, is_prerelease  # noqa: E402

NAME = "YT Downloader"
APP_MODULES = ("config.py", "download.py", "gui.py", "launcher.py", "theme.py", "updater.py")

# Parts of a CPython install the app never uses (paths relative to it,
# lower-case, forward slashes).
_SKIP_DIRS = {
    "doc",
    "include",
    "libs",
    "scripts",
    "tools",
    "lib/site-packages",  # the build machine's own packages
    "lib/test",
    "lib/idlelib",
    "lib/turtledemo",
}
_SKIP_FILES = {"news.txt"}
_SKIP_DLL_PREFIXES = ("_test", "_ctypes_test", "xxlimited", "xxsubtype")


def runtime_files(home: str) -> Iterator[tuple[str, str]]:
    """(source, relative destination) for each file of the runtime to ship."""
    for dirpath, dirnames, filenames in os.walk(home):
        rel_dir = os.path.relpath(dirpath, home).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = [d for d in dirnames if _join(rel_dir, d).lower() not in _SKIP_DIRS]
        for name in filenames:
            rel = _join(rel_dir, name)
            lower = rel.lower()
            if lower in _SKIP_FILES:
                continue
            if lower.startswith("dlls/") and name.lower().startswith(_SKIP_DLL_PREFIXES):
                continue
            yield os.path.join(dirpath, name), rel


def _join(rel_dir: str, name: str) -> str:
    return f"{rel_dir}/{name}" if rel_dir else name


def seed_requirement(channel: str, installed: str | None) -> str:
    """The yt-dlp requirement the bundled wheels are downloaded for.

    ``auto`` follows the venv running the build. The app keeps whichever
    channel it starts on (updater.runtime_requirements).
    """
    nightly = channel == "nightly" or (
        channel == "auto" and installed is not None and is_prerelease(installed)
    )
    # Naming a pre-release lets pip consider yt-dlp's nightlies (only).
    return "yt-dlp[default]>=0.dev0" if nightly else "yt-dlp[default]"


def _version() -> str:
    with open(os.path.join(REPO, "pyproject.toml"), "rb") as f:
        return str(tomllib.load(f)["project"]["version"])


def _run(cmd: list[str], **kwargs: object) -> None:
    print("  $", " ".join(f'"{part}"' if " " in part else part for part in cmd), flush=True)
    subprocess.run(cmd, check=True, **kwargs)  # type: ignore[call-overload]


def _copy_runtime(dest: str) -> int:
    home = sys.base_prefix
    if not os.path.isfile(os.path.join(home, "pythonw.exe")):
        raise SystemExit(f"{home} does not look like a Windows CPython install")
    count = 0
    for src, rel in runtime_files(home):
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(src, target)
        count += 1
    return count


def _copy_app(dest: str) -> None:
    os.makedirs(os.path.join(dest, "assets"))
    for name in APP_MODULES:
        shutil.copy2(os.path.join(REPO, name), dest)
    shutil.copy2(os.path.join(REPO, "windows", "bootstrap.py"), dest)
    shutil.copy2(os.path.join(REPO, "assets", "icon.ico"), os.path.join(dest, "assets"))


def _download_wheels(dest: str, channel: str) -> list[str]:
    requirement = seed_requirement(channel, installed_version("yt-dlp"))
    _run(
        [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--only-binary=:all:",
            "--disable-pip-version-check",
            "--dest",
            dest,
            requirement,
            "Pillow",
            # The first start runs pip from this wheel to build the venv.
            "pip",
        ]
    )
    return sorted(os.listdir(dest))


def _resources(build: str, version: str) -> str:
    """launcher.rc: the icon, a version resource and an asInvoker manifest."""
    icon = os.path.join(REPO, "assets", "icon.ico").replace("\\", "/")
    manifest = os.path.join(build, "launcher.manifest")
    with open(manifest, "w", encoding="utf-8") as f:
        f.write(
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">\n'
            '  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3">'
            "<security><requestedPrivileges>\n"
            '    <requestedExecutionLevel level="asInvoker" uiAccess="false"/>\n'
            "  </requestedPrivileges></security></trustInfo>\n"
            '  <application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings>\n'
            '    <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true</dpiAware>\n'
            "  </windowsSettings></application>\n"
            "</assembly>\n"
        )
    numbers = ",".join([*version.split("."), "0", "0", "0"][:4])
    rc = os.path.join(build, "launcher.rc")
    with open(rc, "w", encoding="utf-8") as f:
        f.write(
            f'1 ICON "{icon}"\n'
            f'1 24 "{manifest.replace(chr(92), "/")}"\n'
            "1 VERSIONINFO\n"
            f"FILEVERSION {numbers}\n"
            f"PRODUCTVERSION {numbers}\n"
            "BEGIN\n"
            '  BLOCK "StringFileInfo"\n'
            "  BEGIN\n"
            '    BLOCK "040904B0"\n'
            "    BEGIN\n"
            '      VALUE "FileDescription", "YouTube Downloader"\n'
            f'      VALUE "FileVersion", "{version}"\n'
            f'      VALUE "InternalName", "{NAME}"\n'
            '      VALUE "LegalCopyright", "MIT License"\n'
            f'      VALUE "OriginalFilename", "{NAME}.exe"\n'
            f'      VALUE "ProductName", "{NAME}"\n'
            f'      VALUE "ProductVersion", "{version}"\n'
            "    END\n"
            "  END\n"
            '  BLOCK "VarFileInfo"\n'
            "  BEGIN\n"
            '    VALUE "Translation", 0x409, 1200\n'
            "  END\n"
            "END\n"
        )
    return rc


def _compile_launcher(exe: str, version: str) -> None:
    gcc, windres = shutil.which("gcc"), shutil.which("windres")
    if not (gcc and windres):
        raise SystemExit(
            "The launcher needs MinGW-w64 gcc and windres on PATH, for example:\n"
            "  winget install BrechtSanders.WinLibs.POSIX.UCRT"
        )
    with tempfile.TemporaryDirectory(prefix="yt-launcher-") as build:
        res = os.path.join(build, "launcher.res")
        _run([windres, _resources(build, version), "-O", "coff", "-o", res])
        _run(
            [
                gcc,
                "-municode",
                "-mwindows",
                "-Os",
                "-s",
                "-static",
                "-Wall",
                "-Werror",
                os.path.join(REPO, "windows", "launcher.c"),
                res,
                "-o",
                exe,
            ]
        )


def build(out: str, channel: str, make_zip: bool) -> str:
    """Build the app folder under *out*; return the path to the executable."""
    if sys.platform != "win32":
        raise SystemExit("The Windows build has to run on Windows.")
    version = _version()
    root = os.path.join(out, NAME)
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root)

    print(f"Building {NAME} {version} into {root}")
    print(
        "- runtime:", _copy_runtime(os.path.join(root, "runtime")), f"files from {sys.base_prefix}"
    )
    _copy_app(os.path.join(root, "app"))
    print("- app: modules, bootstrap.py, icon")
    for name in ("README.md", "LICENSE"):
        shutil.copy2(os.path.join(REPO, name), root)
    print("- wheels:")
    for wheel in _download_wheels(os.path.join(root, "wheels"), channel):
        print("    ", wheel)
    exe = os.path.join(root, f"{NAME}.exe")
    print("- launcher:")
    _compile_launcher(exe, version)

    if make_zip:
        archive = shutil.make_archive(
            os.path.join(out, f"YT-Downloader-{version}-windows-x64"),
            "zip",
            root_dir=out,
            base_dir=NAME,
        )
        print(f"- zip: {archive} ({os.path.getsize(archive) / 1e6:.1f} MB)")
    print(f"Done: {exe}")
    return exe


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--channel",
        choices=("auto", "stable", "nightly"),
        default="auto",
        help="yt-dlp channel of the bundled wheels (auto: same as this venv)",
    )
    parser.add_argument("--out", default=os.path.join(REPO, "dist"), help="output folder")
    parser.add_argument("--no-zip", action="store_true", help="skip the zip archive")
    args = parser.parse_args(argv)
    build(os.path.abspath(args.out), args.channel, not args.no_zip)


if __name__ == "__main__":
    main()
