"""Build the portable Windows app: ``dist/YT Downloader/``, a zip of it and its SHA-256.

    python windows/build_exe.py [--channel auto|stable|nightly] [--out dist] [--no-zip]

The result::

    YT Downloader/
      YT Downloader.exe   native launcher: runs app/bootstrap.py on runtime/pythonw.exe
      runtime/            the CPython this build runs on, trimmed (no tests, no site-packages,
                          no ensurepip: the first start unpacks pip from wheels/)
      app/                the app's modules, bootstrap.py and assets/icon.ico
      wheels/             yt-dlp, its dependencies, Deno (x64) and Pillow: an offline first start
      bin/                ffmpeg and ffprobe (x64), which the app finds there (download.py)
      README.md, SECURITY.md, LICENSE, THIRD-PARTY-NOTICES.txt

On its first start the app builds a virtual environment in
``%LOCALAPPDATA%\\YT_Downloader\\venv`` from ``wheels/`` and from then on keeps it
current like any other install (updater.py). Nobody needs Python installed.

windows/check_build.py then starts the result once, as a PC with nothing
installed would.

Needs: Windows, a python.org CPython (the one running this; it is copied),
network access for ``pip download`` and ffmpeg (kept in ``build/downloads``),
and MinGW-w64 ``gcc`` and ``windres`` on PATH for the launcher (for example
``winget install BrechtSanders.WinLibs.POSIX.UCRT``).
"""

import argparse
import hashlib
import http.client
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Iterator

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:  # run as a script: make the app's modules importable
    sys.path.insert(0, REPO)

from updater import installed_version, is_prerelease  # noqa: E402
from version import __version__  # noqa: E402

NAME = "YT Downloader"
APP_MODULES = (
    "config.py",
    "download.py",
    "engine.py",
    "gui.py",
    "launcher.py",
    "theme.py",
    "updater.py",
    "version.py",
)

# The ffmpeg shipped in bin/. A numbered release, never a rolling "latest" file:
# the digest has to stay true. For a newer one, take the digest from the
# release page (gyan.dev publishes the same) and update NOTICES as well, its
# GPL libraries' versions included (they are at the end of the archive's README).
FFMPEG_VERSION = "9.1"
FFMPEG_URL = (
    "https://github.com/GyanD/codexffmpeg/releases/download/"
    f"{FFMPEG_VERSION}/ffmpeg-{FFMPEG_VERSION}-essentials_build.zip"
)
FFMPEG_SHA256 = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
FFMPEG_LICENCE = "GPL-3.0-or-later"
FFMPEG_SOURCE_URL = f"https://ffmpeg.org/releases/ffmpeg-{FFMPEG_VERSION}.tar.xz"
# Name in the archive (below its one folder) -> name in bin/.
_FFMPEG_FILES = {
    "bin/ffmpeg.exe": "ffmpeg.exe",
    "bin/ffprobe.exe": "ffprobe.exe",
    "LICENSE": "FFMPEG-LICENSE.txt",
    # Lists the libraries linked into both programs, with their versions.
    "README.txt": "FFMPEG-README.txt",
}
NOTICES = os.path.join(REPO, "windows", "THIRD-PARTY-NOTICES.txt")
# Verified downloads, kept for the next build; git ignores build/.
DOWNLOADS = os.path.join(REPO, "build", "downloads")

# The one Windows platform with a Deno wheel on PyPI and a pinned ffmpeg above.
_X64 = "win-amd64"

# Parts of a CPython install the app never uses (paths relative to it,
# lower-case, forward slashes).
_SKIP_DIRS = {
    "doc",
    "include",
    "libs",
    "scripts",
    "tools",
    "lib/site-packages",  # the build machine's own packages
    "lib/ensurepip",  # a second pip: the first start unpacks the one in wheels/
    "lib/test",
    "lib/idlelib",
    "lib/turtledemo",
}
_SKIP_FILES = {"news.txt"}
_INSTALLER = re.compile(r"python-\d[^/]*\.exe")  # which GitHub leaves beside its Python
_SKIP_DLL_PREFIXES = ("_test", "_ctypes_test", "xxlimited", "xxsubtype")

# What the app needs from the trimmed runtime: tkinter with its Tcl library
# (the splash and the window), venv (the first start), and the extension
# modules yt-dlp relies on.
_RUNTIME_CHECK = "import ctypes, sqlite3, ssl, tkinter, venv, zipfile; tkinter.Tcl()"

_ARCHITECTURES = {_X64: "x64", "win-arm64": "arm64", "win32": "x86"}

Fetch = Callable[[str, str], None]


def runtime_files(home: str) -> Iterator[tuple[str, str]]:
    """(source, relative destination) for each file of the runtime to ship."""
    for dirpath, dirnames, filenames in os.walk(home):
        rel_dir = os.path.relpath(dirpath, home).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = [d for d in dirnames if _join(rel_dir, d).lower() not in _SKIP_DIRS]
        for name in filenames:
            rel = _join(rel_dir, name)
            lower = rel.lower()
            if lower in _SKIP_FILES or _INSTALLER.fullmatch(lower):
                continue
            if lower.startswith("dlls/") and name.lower().startswith(_SKIP_DLL_PREFIXES):
                continue
            yield os.path.join(dirpath, name), rel


def _join(rel_dir: str, name: str) -> str:
    return f"{rel_dir}/{name}" if rel_dir else name


def seed_requirement(channel: str, installed: str | None, platform: str) -> str:
    """The yt-dlp requirement the bundled wheels are downloaded for.

    ``auto`` follows the venv running the build. The app keeps whichever
    channel it starts on (updater.runtime_requirements). The ``pin`` extras
    are the exact dependency versions yt-dlp's maintainers chose for a release.
    """
    extras = "default,pin,deno,pin-deno" if platform == _X64 else "default,pin"
    nightly = channel == "nightly" or (
        channel == "auto" and installed is not None and is_prerelease(installed)
    )
    # Naming a pre-release lets pip consider yt-dlp's nightlies (only).
    return f"yt-dlp[{extras}]" + (">=0.dev0" if nightly else "")


def check_wheels(names: Iterable[str], platform: str) -> None:
    """Fail the build if Deno should be among the wheels and is not: pip only
    warns about an extra that the yt-dlp it settled on does not have."""
    if platform == _X64 and not any(name.startswith("deno-") for name in names):
        raise SystemExit("pip downloaded no Deno wheel, which YouTube downloads need")


def file_version(version: str) -> str:
    """*version* as the resource compiler takes it: four 16-bit numbers,
    written without leading zeros (windres reads 010 as octal)."""
    release = re.match(r"\d+(?:\.\d+)*", version)
    numbers = [str(min(int(n), 0xFFFF)) for n in release.group().split(".")] if release else []
    return ",".join([*numbers, "0", "0", "0", "0"][:4])


def archive_name(version: str, platform: str) -> str:
    """The zip's name, for the architecture of *platform* (``sysconfig.get_platform()``)."""
    return f"YT-Downloader-{version}-windows-{_ARCHITECTURES.get(platform, platform)}"


def fresh_folder(root: str) -> None:
    """Empty *root* for a new build, or say why it cannot be."""
    try:
        if os.path.exists(root):
            shutil.rmtree(root)
        os.makedirs(root)
    except OSError as exc:
        raise SystemExit(
            f"Cannot replace {root}: {exc}\n"
            "Close YouTube Downloader if it is running from there, then build again."
        ) from exc


def check_runtime(runtime: str) -> None:
    """Fail the build, rather than a user's first start, if the trimmed
    runtime cannot run the app."""
    try:
        subprocess.run(
            [os.path.join(runtime, "python.exe"), "-E", "-s", "-B", "-c", _RUNTIME_CHECK],
            check=True,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None) or exc
        raise SystemExit(f"The runtime in {runtime} is not usable:\n{detail}") from exc


def file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_checksum(archive: str) -> str:
    """Write *archive*'s SHA-256 beside it, as ``sha256sum --check`` reads it; return it."""
    digest = file_sha256(archive)
    with open(f"{archive}.sha256", "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{digest}  {os.path.basename(archive)}\n")
    return digest


def _fetch(url: str, path: str) -> None:
    print(f"  downloading {url}", flush=True)
    with urllib.request.urlopen(url, timeout=60) as response, open(path, "wb") as f:  # noqa: S310
        shutil.copyfileobj(response, f, 1024 * 1024)


def verified_archive(url: str, sha256: str, folder: str, fetch: Fetch = _fetch) -> str:
    """The file at *url*, from *folder* if an earlier build left it there.

    Whatever is not exactly the pinned file stops the build before anything
    is unpacked from it, and is not kept.
    """
    path = os.path.join(folder, url.rpartition("/")[2])
    if os.path.isfile(path) and file_sha256(path) == sha256:
        return path
    os.makedirs(folder, exist_ok=True)
    partial = f"{path}.part"
    try:
        fetch(url, partial)
    except (OSError, http.client.HTTPException) as exc:
        raise SystemExit(f"Could not download {url}: {exc}") from exc
    actual = file_sha256(partial)
    if actual != sha256:
        os.remove(partial)
        raise SystemExit(
            f"{url} is incomplete or not the pinned file:\n"
            f"  its SHA-256   {actual}\n"
            f"  the pinned    {sha256}"
        )
    os.replace(partial, path)
    return path


def unpack_ffmpeg(archive: str, dest: str) -> None:
    """Unpack _FFMPEG_FILES, and nothing else, into *dest*."""
    os.makedirs(dest, exist_ok=True)
    with zipfile.ZipFile(archive) as source:
        members = {name.partition("/")[2]: name for name in source.namelist()}
        for member, name in _FFMPEG_FILES.items():
            if member not in members:
                raise SystemExit(f"{archive} has no {member}")
            with source.open(members[member]) as src, open(os.path.join(dest, name), "wb") as out:
                shutil.copyfileobj(src, out)


def add_ffmpeg(dest: str, platform: str, fetch: Fetch = _fetch) -> None:
    """Ship the pinned ffmpeg in *dest*, on the platform it is built for."""
    if platform != _X64:
        print(f"- ffmpeg: not included, there is no pinned build for {platform};")
        print("    the app will need ffmpeg and ffprobe on PATH or from WinGet")
        return
    print(f"- ffmpeg: {FFMPEG_VERSION} ({FFMPEG_LICENCE})")
    unpack_ffmpeg(verified_archive(FFMPEG_URL, FFMPEG_SHA256, DOWNLOADS, fetch), dest)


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


def _download_wheels(dest: str, channel: str, platform: str) -> list[str]:
    requirement = seed_requirement(channel, installed_version("yt-dlp"), platform)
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
    """launcher.rc in *build*: the icon, a version resource and an asInvoker
    manifest, all named relative to *build*: windres reads file names in the
    ANSI code page, which a checkout's path need not fit."""
    shutil.copy2(os.path.join(REPO, "assets", "icon.ico"), os.path.join(build, "icon.ico"))
    with open(os.path.join(build, "launcher.manifest"), "w", encoding="utf-8") as f:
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
    numbers = file_version(version)
    rc = os.path.join(build, "launcher.rc")
    with open(rc, "w", encoding="utf-8") as f:
        f.write(
            '1 ICON "icon.ico"\n'
            '1 24 "launcher.manifest"\n'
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
        # Relative names inside *build* only, as in _resources.
        shutil.copy2(os.path.join(REPO, "windows", "launcher.c"), build)
        _resources(build, version)
        _run([windres, "launcher.rc", "-O", "coff", "-o", "launcher.res"], cwd=build)
        _run(
            [
                gcc,
                "-municode",
                "-mwindows",
                "-Os",
                "-s",
                "-static",
                "-Wall",
                "launcher.c",
                "launcher.res",
                "-o",
                "launcher.exe",
            ],
            cwd=build,
        )
        shutil.move(os.path.join(build, "launcher.exe"), exe)


def build(out: str, channel: str, make_zip: bool) -> str:
    """Build the app folder under *out*; return the path to the executable."""
    if sys.platform != "win32":
        raise SystemExit("The Windows build has to run on Windows.")
    version, platform = __version__, sysconfig.get_platform()
    root = os.path.join(out, NAME)
    fresh_folder(root)

    print(f"Building {NAME} {version} into {root}")
    runtime = os.path.join(root, "runtime")
    print("- runtime:", _copy_runtime(runtime), f"files from {sys.base_prefix}")
    check_runtime(runtime)
    _copy_app(os.path.join(root, "app"))
    print("- app: modules, bootstrap.py, icon")
    documents = [os.path.join(REPO, name) for name in ("README.md", "SECURITY.md", "LICENSE")]
    for path in (*documents, NOTICES):  # README.md sends its readers to SECURITY.md
        shutil.copy2(path, root)
    add_ffmpeg(os.path.join(root, "bin"), platform)
    print("- wheels:")
    wheels = _download_wheels(os.path.join(root, "wheels"), channel, platform)
    for wheel in wheels:
        print("    ", wheel)
    check_wheels(wheels, platform)
    exe = os.path.join(root, f"{NAME}.exe")
    print("- launcher:")
    _compile_launcher(exe, version)

    if make_zip:
        archive = shutil.make_archive(
            os.path.join(out, archive_name(version, platform)),
            "zip",
            root_dir=out,
            base_dir=NAME,
        )
        print(f"- zip: {archive} ({os.path.getsize(archive) / 1e6:.1f} MB)")
        print(f"  SHA-256: {write_checksum(archive)}")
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
    parser.add_argument("--no-zip", action="store_true", help="skip the zip and its SHA-256")
    args = parser.parse_args(argv)
    build(os.path.abspath(args.out), args.channel, not args.no_zip)


if __name__ == "__main__":
    main()
