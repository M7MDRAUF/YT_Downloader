"""Tests for windows/build_exe.py — what the Windows build ships.

The build itself (copying, pip download, gcc, zip) is verified by running it;
these cover the decisions inside it.
"""

import pathlib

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
            "Lib/ensurepip/_bundled/pip-26.2.1-py3-none-any.whl",  # ...with pip in it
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
