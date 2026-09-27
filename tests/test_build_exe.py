"""Tests for windows/build_exe.py — what the Windows build ships.

The build itself (copying, pip download, gcc, zip) is verified by running it;
these cover the decisions inside it.
"""

import pathlib
import sys
import tomllib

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
            ("stable", "2026.9.16.232951.dev0", "yt-dlp[default]"),
            ("nightly", "2026.8.19", "yt-dlp[default]>=0.dev0"),
            # auto: whatever channel the venv doing the build follows
            ("auto", "2026.9.16.232951.dev0", "yt-dlp[default]>=0.dev0"),
            ("auto", "2026.8.19", "yt-dlp[default]"),
            ("auto", None, "yt-dlp[default]"),
        ],
    )
    def test_channel(self, channel: str, installed: str | None, expected: str) -> None:
        assert build_exe.seed_requirement(channel, installed) == expected
