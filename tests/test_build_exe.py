"""Tests for windows/build_exe.py — what the Windows build ships.

The build itself (copying, pip download, gcc, zip) is verified by running it;
these cover the decisions inside it.
"""

import hashlib
import pathlib
import re
import sys
import tomllib
import zipfile
from collections.abc import Callable

import pytest

from windows import build_exe


def make_python_install(root: pathlib.Path) -> pathlib.Path:
    """A miniature CPython install tree with the parts the build cares about."""
    files = [
        "python.exe",
        "pythonw.exe",
        "python3.dll",
        "python314.dll",
        "vcruntime140.dll",
        "LICENSE.txt",
        "NEWS.txt",
        "DLLs/_tkinter.pyd",
        "DLLs/tcl90.dll",
        "DLLs/_testcapi.pyd",
        "DLLs/_ctypes_test.pyd",
        "DLLs/xxlimited.pyd",
        "Lib/os.py",
        "Lib/__pycache__/os.cpython-314.pyc",
        "Lib/venv/__init__.py",
        "Lib/venv/scripts/nt/venvwlauncher.exe",
        "Lib/ensurepip/_bundled/pip-26.2.1-py3-none-any.whl",
        "Lib/tkinter/__init__.py",
        "Lib/test/test_os.py",
        "Lib/idlelib/idle.py",
        "Lib/turtledemo/clock.py",
        "Lib/site-packages/yt_dlp/__init__.py",
        "Lib/site-packages/README.txt",
        "tcl/tcl9.0/init.tcl",
        "Doc/python.chm",
        "include/Python.h",
        "libs/python314.lib",
        "python-3.14.11-amd64.exe",
        "Scripts/pip.exe",
        "Tools/scripts/untabify.py",
    ]
    for rel in files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root


class TestRuntimeFiles:
    @pytest.fixture
    def shipped(self, tmp_path: pathlib.Path) -> set[str]:
        home = make_python_install(tmp_path / "Python314")
        return {rel for _src, rel in build_exe.runtime_files(str(home))}

    @pytest.mark.parametrize(
        "rel",
        [
            "python.exe",
            "pythonw.exe",
            "python3.dll",
            "python314.dll",
            "vcruntime140.dll",
            "LICENSE.txt",
            "DLLs/_tkinter.pyd",  # the GUI
            "DLLs/tcl90.dll",
            "tcl/tcl9.0/init.tcl",
            "Lib/os.py",
            "Lib/__pycache__/os.cpython-314.pyc",  # a read-only folder still starts fast
            "Lib/tkinter/__init__.py",
            "Lib/venv/__init__.py",  # the first start creates the app's venv...
            "Lib/venv/scripts/nt/venvwlauncher.exe",
        ],
    )
    def test_ships_what_the_app_needs(self, shipped: set[str], rel: str) -> None:
        assert rel in shipped

    @pytest.mark.parametrize(
        "rel",
        [
            "Lib/site-packages/yt_dlp/__init__.py",  # the build machine's own packages
            "Lib/site-packages/README.txt",
            "Lib/test/test_os.py",
            "Lib/idlelib/idle.py",
            "Lib/turtledemo/clock.py",
            # The first start unpacks pip from wheels/ (venv --without-pip):
            # ensurepip's copy would only be a second pip.
            "Lib/ensurepip/_bundled/pip-26.2.1-py3-none-any.whl",
            "DLLs/_testcapi.pyd",
            "DLLs/_ctypes_test.pyd",
            # GitHub leaves the installer, 33 MB, beside the Python it installed.
            "python-3.14.11-amd64.exe",
            "DLLs/xxlimited.pyd",
            "Doc/python.chm",
            "include/Python.h",
            "libs/python314.lib",
            "Scripts/pip.exe",
            "Tools/scripts/untabify.py",
            "NEWS.txt",
        ],
    )
    def test_leaves_out_what_it_does_not(self, shipped: set[str], rel: str) -> None:
        assert rel not in shipped


class TestAppModules:
    def test_ships_every_module_the_package_installs(self) -> None:
        # A module added to pyproject.toml but not to the build would leave
        # the Windows app failing on its first import.
        with open(pathlib.Path(build_exe.REPO) / "pyproject.toml", "rb") as f:
            modules = tomllib.load(f)["tool"]["setuptools"]["py-modules"]
        assert sorted(build_exe.APP_MODULES) == sorted(f"{name}.py" for name in modules)

    def test_pre_commit_checks_the_types_of_all_of_them(self) -> None:
        hooks = (pathlib.Path(build_exe.REPO) / ".pre-commit-config.yaml").read_text("utf-8")
        found = re.search(r"id: mypy\n +files: (.+)", hooks)
        assert found is not None
        missed = [name for name in build_exe.APP_MODULES if not re.search(found[1], name)]
        assert missed == []


class TestFileVersion:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("1.0.0", "1,0,0,0"),
            ("2.5", "2,5,0,0"),
            # The resource compiler takes four numbers and nothing else.
            ("1.2.3rc1", "1,2,3,0"),
            ("1.0.0.dev0", "1,0,0,0"),
            ("1.2.3.4.5", "1,2,3,4"),
            # windres reads 010 as octal, and each number is 16 bits.
            ("1.010.0", "1,10,0,0"),
            ("70000.1", "65535,1,0,0"),
        ],
    )
    def test_four_numbers(self, version: str, expected: str) -> None:
        assert build_exe.file_version(version) == expected


class TestArchiveName:
    @pytest.mark.parametrize(
        ("platform", "suffix"),
        [("win-amd64", "windows-x64"), ("win-arm64", "windows-arm64"), ("win32", "windows-x86")],
    )
    def test_names_the_runtime_architecture(self, platform: str, suffix: str) -> None:
        # The runtime is copied from the Python running the build.
        assert build_exe.archive_name("1.0.0", platform) == f"YT-Downloader-1.0.0-{suffix}"


class TestResources:
    def test_refers_to_its_files_by_relative_name(self, tmp_path: pathlib.Path) -> None:
        # windres reads file names in the rc file in the ANSI code page: a
        # checkout under a non-ASCII user name must still build.
        rc = pathlib.Path(build_exe._resources(str(tmp_path), "1.0.0"))
        text = rc.read_text(encoding="utf-8")
        assert '1 ICON "icon.ico"' in text
        assert '1 24 "launcher.manifest"' in text
        assert (tmp_path / "icon.ico").is_file()
        assert (tmp_path / "launcher.manifest").is_file()
        assert "FILEVERSION 1,0,0,0" in text


class TestFreshFolder:
    def test_replaces_an_earlier_build(self, tmp_path: pathlib.Path) -> None:
        root = tmp_path / "YT Downloader"
        (root / "runtime").mkdir(parents=True)
        build_exe.fresh_folder(str(root))
        assert root.is_dir()
        assert list(root.iterdir()) == []

    def test_a_build_in_use_stops_with_advice(self, tmp_path: pathlib.Path) -> None:
        # The earlier build is still running: say so rather than fail later
        # with a traceback about a folder that already exists.
        if sys.platform != "win32":
            pytest.skip("only Windows refuses to delete an open file")
        root = tmp_path / "YT Downloader"
        root.mkdir()
        with open(root / "YT Downloader.exe", "wb"), pytest.raises(SystemExit, match="Close"):
            build_exe.fresh_folder(str(root))


class TestRuntimeCheck:
    def test_a_complete_runtime_passes(self) -> None:
        if sys.platform != "win32":
            pytest.skip("a Windows CPython layout")
        build_exe.check_runtime(sys.base_prefix)  # the CPython the runtime is copied from

    def test_a_broken_runtime_fails_the_build(self, tmp_path: pathlib.Path) -> None:
        # Better now than on a user's first start.
        with pytest.raises(SystemExit, match="runtime"):
            build_exe.check_runtime(str(tmp_path))


class TestSeedRequirement:
    @pytest.mark.parametrize(
        ("channel", "installed", "expected"),
        [
            ("stable", "2026.9.16.232951.dev0", "yt-dlp[default,pin,deno,pin-deno]"),
            ("nightly", "2026.8.19", "yt-dlp[default,pin,deno,pin-deno]>=0.dev0"),
            # auto: whatever channel the venv doing the build follows
            ("auto", "2026.9.16.232951.dev0", "yt-dlp[default,pin,deno,pin-deno]>=0.dev0"),
            ("auto", "2026.8.19", "yt-dlp[default,pin,deno,pin-deno]"),
            ("auto", None, "yt-dlp[default,pin,deno,pin-deno]"),
        ],
    )
    def test_channel(self, channel: str, installed: str | None, expected: str) -> None:
        assert build_exe.seed_requirement(channel, installed, "win-amd64") == expected

    @pytest.mark.parametrize("platform", ["win-arm64", "win32"])
    def test_no_deno_where_it_has_no_wheel(self, platform: str) -> None:
        # Asking for it there makes pip fall back to a yt-dlp too old to know
        # the extra, or fail.
        assert build_exe.seed_requirement("stable", None, platform) == "yt-dlp[default,pin]"


class TestCheckWheels:
    def test_deno_has_to_be_there_on_x64(self) -> None:
        # pip only warns about an extra the yt-dlp it chose does not have.
        with pytest.raises(SystemExit, match="Deno"):
            build_exe.check_wheels(["yt_dlp-2026.12.12-py3-none-any.whl"], "win-amd64")

    def test_deno_is_not_missed_elsewhere(self) -> None:
        build_exe.check_wheels(["yt_dlp-2026.12.12-py3-none-any.whl"], "win-arm64")

    def test_a_deno_wheel_satisfies_it(self) -> None:
        build_exe.check_wheels(["deno-2.9.8-py3-none-win_amd64.whl"], "win-amd64")


def make_ffmpeg_zip(path: pathlib.Path, *leave_out: str) -> bytes:
    """A miniature of the ffmpeg release archive; returns its bytes."""
    with zipfile.ZipFile(path, "w") as archive:
        for name in (
            "bin/ffmpeg.exe",
            "bin/ffplay.exe",
            "bin/ffprobe.exe",
            "doc/ffmpeg.html",
            "LICENSE",
            "README.txt",
        ):
            if name not in leave_out:
                archive.writestr(f"ffmpeg-9.1-essentials_build/{name}", f"the {name}")
    return path.read_bytes()


class Server:
    """Stands in for the network: serves *content* and counts the requests."""

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.urls: list[str] = []

    def fetch(self, url: str, path: str) -> None:
        self.urls.append(url)
        pathlib.Path(path).write_bytes(self.content)


URL = "https://example.com/builds/ffmpeg-9.1.zip"


class TestVerifiedArchive:
    def get(self, cache: pathlib.Path, content: bytes, fetch: Callable[[str, str], None]) -> str:
        digest = hashlib.sha256(content).hexdigest()
        return build_exe.verified_archive(URL, digest, str(cache), fetch=fetch)

    def test_downloads_once(self, tmp_path: pathlib.Path) -> None:
        server = Server(b"the archive")
        cache = tmp_path / "downloads"
        first = self.get(cache, b"the archive", server.fetch)
        second = self.get(cache, b"the archive", server.fetch)
        assert first == second == str(cache / "ffmpeg-9.1.zip")
        assert pathlib.Path(first).read_bytes() == b"the archive"
        assert server.urls == [URL]

    @pytest.mark.parametrize("received", [b"something else", b"the arch", b""])
    def test_anything_but_the_pinned_file_stops_the_build(
        self, tmp_path: pathlib.Path, received: bytes
    ) -> None:
        with pytest.raises(SystemExit, match="SHA-256"):
            self.get(tmp_path, b"the archive", Server(received).fetch)
        assert list(tmp_path.iterdir()) == []  # nor is it there for the next build

    def test_a_damaged_copy_is_downloaded_again(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "ffmpeg-9.1.zip").write_bytes(b"the arc")
        path = self.get(tmp_path, b"the archive", Server(b"the archive").fetch)
        assert pathlib.Path(path).read_bytes() == b"the archive"

    def test_a_failed_download_stops_the_build(self, tmp_path: pathlib.Path) -> None:
        def offline(url: str, path: str) -> None:
            pathlib.Path(path).write_bytes(b"the")
            raise OSError("connection reset")

        with pytest.raises(SystemExit, match="connection reset"):
            self.get(tmp_path, b"the archive", offline)
        assert not (tmp_path / "ffmpeg-9.1.zip").exists()


class TestUnpackFfmpeg:
    def test_ships_the_two_programs_with_their_licence_and_readme(
        self, tmp_path: pathlib.Path
    ) -> None:
        archive = tmp_path / "ffmpeg.zip"
        make_ffmpeg_zip(archive)
        build_exe.unpack_ffmpeg(str(archive), str(tmp_path / "bin"))
        shipped = {path.name: path.read_text() for path in (tmp_path / "bin").iterdir()}
        assert shipped == {
            "ffmpeg.exe": "the bin/ffmpeg.exe",
            "ffprobe.exe": "the bin/ffprobe.exe",
            "FFMPEG-LICENSE.txt": "the LICENSE",
            # Names the exact version of every library linked into the two.
            "FFMPEG-README.txt": "the README.txt",
        }

    @pytest.mark.parametrize(
        "missing", ["bin/ffmpeg.exe", "bin/ffprobe.exe", "LICENSE", "README.txt"]
    )
    def test_an_archive_without_one_of_them_stops_the_build(
        self, tmp_path: pathlib.Path, missing: str
    ) -> None:
        archive = tmp_path / "ffmpeg.zip"
        make_ffmpeg_zip(archive, missing)
        with pytest.raises(SystemExit, match=missing):
            build_exe.unpack_ffmpeg(str(archive), str(tmp_path / "bin"))


class TestAddFfmpeg:
    def test_only_the_pinned_archive_is_shipped(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        content = make_ffmpeg_zip(tmp_path / "source.zip")
        monkeypatch.setattr(build_exe, "FFMPEG_SHA256", hashlib.sha256(content).hexdigest())
        monkeypatch.setattr(build_exe, "DOWNLOADS", str(tmp_path / "downloads"))
        server = Server(content)
        build_exe.add_ffmpeg(str(tmp_path / "bin"), "win-amd64", fetch=server.fetch)
        assert server.urls == [build_exe.FFMPEG_URL]
        assert (tmp_path / "bin" / "ffmpeg.exe").is_file()

    def test_other_architectures_go_without_and_say_so(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        server = Server(b"")
        build_exe.add_ffmpeg(str(tmp_path / "bin"), "win-arm64", fetch=server.fetch)
        assert server.urls == []
        assert not (tmp_path / "bin").exists()
        assert "not included" in capsys.readouterr().out


class TestThirdPartyNotices:
    def test_names_the_exact_ffmpeg_shipped(self) -> None:
        # The GPL asks for the way to the source of this very build: a new pin
        # has to come with a new notice.
        notices = pathlib.Path(build_exe.NOTICES).read_text(encoding="utf-8")
        assert f"FFmpeg {build_exe.FFMPEG_VERSION}" in notices
        assert build_exe.FFMPEG_URL in notices
        assert build_exe.FFMPEG_SHA256 in notices
        assert build_exe.FFMPEG_LICENCE in notices
        assert build_exe.FFMPEG_SOURCE_URL in notices

    def test_names_every_ffmpeg_file_shipped(self) -> None:
        notices = pathlib.Path(build_exe.NOTICES).read_text(encoding="utf-8")
        for name in build_exe._FFMPEG_FILES.values():
            assert f"bin\\{name}" in notices

    @pytest.mark.parametrize("library", ["x264", "x265", "Xvid", "vid.stab", "Rubber Band"])
    def test_says_where_the_source_of_each_gpl_library_is(self, library: str) -> None:
        # FFmpeg's own source is not all of it: these are linked in as well.
        notices = pathlib.Path(build_exe.NOTICES).read_text(encoding="utf-8")
        assert re.search(rf"^ +{re.escape(library)} .*\n? +https://", notices, re.MULTILINE)


class TestWriteChecksum:
    def test_can_be_checked_with_sha256sum(self, tmp_path: pathlib.Path) -> None:
        archive = tmp_path / "YT-Downloader-1.1.0-windows-x64.zip"
        archive.write_bytes(b"the app")
        digest = hashlib.sha256(b"the app").hexdigest()
        assert build_exe.write_checksum(str(archive)) == digest
        # Bytes: sha256sum on Linux takes a CR for a part of the file's name.
        written = (tmp_path / f"{archive.name}.sha256").read_bytes()
        assert written == f"{digest}  {archive.name}\n".encode()
