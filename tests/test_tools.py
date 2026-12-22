"""Tests for how download.py finds the programs it runs: Deno and ffmpeg.

Offline and independent of this machine: PATH, WinGet's folder and the
environment's scripts folder are all replaced.
"""

# pyright: reportPrivateUsage=false

import pathlib
import sysconfig
from collections.abc import Iterator
from typing import Any

import pytest

import download

EXE = sysconfig.get_config_var("EXE") or ""


def make_tools(folder: pathlib.Path, *names: str) -> pathlib.Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / f"{name}{EXE}").write_bytes(b"x")
    return folder


class Machine:
    """A machine with nothing installed, until a test says otherwise."""

    def __init__(self, root: pathlib.Path) -> None:
        self.scripts = root / "venv" / "Scripts"
        self.local_app_data = root / "Local"
        self.winget = self.local_app_data / "Microsoft" / "WinGet" / "Links"
        self.app = root / "YT Downloader" / "app"
        self.bin = root / "YT Downloader" / "bin"
        self.on_path: dict[str, str] = {}


@pytest.fixture
def machine(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Machine]:
    fake = Machine(tmp_path)
    monkeypatch.setattr(download.shutil, "which", lambda name: fake.on_path.get(name))
    monkeypatch.setattr(download.sysconfig, "get_path", lambda _name: str(fake.scripts))
    monkeypatch.setenv("LOCALAPPDATA", str(fake.local_app_data))
    for cached in (download._find_deno, download.has_ffmpeg):
        cached.cache_clear()
    yield fake
    for cached in (download._find_deno, download.has_ffmpeg):
        cached.cache_clear()


@pytest.fixture
def windows_app(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> Machine:
    """download.py running from the Windows app's folder (windows/build_exe.py)."""
    machine.app.mkdir(parents=True)
    (machine.app / "bootstrap.py").touch()
    monkeypatch.setattr(download, "__file__", str(machine.app / "download.py"))
    return machine


class TestFindDeno:
    def test_none_when_nowhere(self, machine: Machine) -> None:
        assert download._find_deno() is None

    def test_in_the_environment_scripts_folder(self, machine: Machine) -> None:
        # Where pip puts the deno wheel's executable. The GUI is started by
        # path, not from an activated venv, so that folder is not on PATH.
        make_tools(machine.scripts, "deno")
        assert download._find_deno() == str(machine.scripts / f"deno{EXE}")

    def test_in_the_winget_folder(self, machine: Machine) -> None:
        make_tools(machine.winget, "deno")
        assert download._find_deno() == str(machine.winget / f"deno{EXE}")

    def test_scripts_then_path_then_winget(self, machine: Machine) -> None:
        # yt-dlp's own order. The environment's Deno is the version yt-dlp
        # asked for; an old one on PATH must not hide it.
        make_tools(machine.winget, "deno")
        machine.on_path["deno"] = "/opt/deno"
        assert download._find_deno() == "/opt/deno"
        download._find_deno.cache_clear()
        make_tools(machine.scripts, "deno")
        assert download._find_deno() == str(machine.scripts / f"deno{EXE}")

    def test_without_localappdata(self, machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LOCALAPPDATA")  # as on Linux and macOS
        assert download._find_deno() is None


class TestDescribeEjsStatus:
    @pytest.mark.parametrize("bundled", [True, False])
    def test_says_what_to_do_without_a_runtime(
        self, machine: Machine, monkeypatch: pytest.MonkeyPatch, bundled: bool
    ) -> None:
        # The solver scripts need something to run them: "JS runtime: none"
        # alone told nobody that downloads were about to fail, or what to do.
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: bundled)
        message = download.describe_ejs_status()
        assert "JS runtime: none" in message
        assert "Install Deno" in message
        assert "https://deno.com" in message

    @pytest.mark.parametrize("bundled", [True, False])
    def test_no_advice_with_a_runtime(
        self, machine: Machine, monkeypatch: pytest.MonkeyPatch, bundled: bool
    ) -> None:
        monkeypatch.setattr(download, "_has_bundled_ejs", lambda: bundled)
        make_tools(machine.scripts, "deno")
        message = download.describe_ejs_status()
        assert message.endswith("JS runtime: deno")
        assert "nstall" not in message


class TestFindFfmpeg:
    def test_none_when_nowhere(self, windows_app: Machine) -> None:
        assert download.find_ffmpeg() is None
        assert download.has_ffmpeg() is False

    def test_bundled_with_the_windows_app(self, windows_app: Machine) -> None:
        make_tools(windows_app.bin, "ffmpeg", "ffprobe")
        assert download.find_ffmpeg() == str(windows_app.bin)
        assert download.has_ffmpeg() is True

    def test_bundled_comes_before_path_and_winget(self, windows_app: Machine) -> None:
        # The version the build was tested with, not whatever the PC has.
        make_tools(windows_app.bin, "ffmpeg", "ffprobe")
        make_tools(windows_app.winget, "ffmpeg", "ffprobe")
        windows_app.on_path = {"ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"}
        assert download.find_ffmpeg() == str(windows_app.bin)

    def test_on_path_is_left_to_yt_dlp(self, machine: Machine) -> None:
        # Two folders on purpose: naming either one would lose the other.
        make_tools(machine.winget, "ffmpeg", "ffprobe")
        machine.on_path = {"ffmpeg": "/home/me/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"}
        assert download.find_ffmpeg() == ""
        assert download.has_ffmpeg() is True

    def test_in_the_winget_folder(self, machine: Machine) -> None:
        make_tools(machine.winget, "ffmpeg", "ffprobe")
        assert download.find_ffmpeg() == str(machine.winget)
        assert download.has_ffmpeg() is True

    def test_ffmpeg_alone_on_path_is_enough(self, machine: Machine) -> None:
        # yt-dlp then reads codecs with "ffmpeg -i". Only cutting out sponsor
        # segments needs ffprobe, which is no reason to refuse every download.
        machine.on_path = {"ffmpeg": "/usr/bin/ffmpeg"}
        assert download.find_ffmpeg() == ""
        assert download.has_ffmpeg() is True

    def test_ffprobe_alone_on_path_is_not(self, machine: Machine) -> None:
        machine.on_path = {"ffprobe": "/usr/bin/ffprobe"}
        assert download.find_ffmpeg() is None

    @pytest.mark.parametrize("only", ["ffmpeg", "ffprobe"])
    def test_a_folder_needs_both_programs(self, windows_app: Machine, only: str) -> None:
        # Both come together there: one alone is a damaged copy, and naming its
        # folder would keep yt-dlp from finding the other one on PATH.
        make_tools(windows_app.bin, only)
        make_tools(windows_app.winget, only)
        assert download.find_ffmpeg() is None
        assert download.has_ffmpeg() is False

    def test_a_bin_folder_beside_a_checkout_is_not_the_apps(
        self, machine: Machine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ~/YT_Downloader/download.py must not pick up ~/bin.
        machine.app.mkdir(parents=True)
        monkeypatch.setattr(download, "__file__", str(machine.app / "download.py"))
        make_tools(machine.bin, "ffmpeg", "ffprobe")
        assert download.find_ffmpeg() is None


class TestFfmpegLocationOption:
    def test_names_the_bundled_folder(self, windows_app: Machine) -> None:
        make_tools(windows_app.bin, "ffmpeg", "ffprobe")
        assert download.build_ydl_opts()["ffmpeg_location"] == str(windows_app.bin)

    def test_is_unset_when_path_has_ffmpeg(self, machine: Machine) -> None:
        # None is yt-dlp's default: it runs ffmpeg and ffprobe by name.
        machine.on_path = {"ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"}
        assert download.build_ydl_opts()["ffmpeg_location"] is None

    def test_yt_dlp_runs_the_programs_in_that_folder(self, windows_app: Machine) -> None:
        import yt_dlp
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

        make_tools(windows_app.bin, "ffmpeg", "ffprobe")
        opts: Any = download.build_ydl_opts(quiet=True)
        with yt_dlp.YoutubeDL(opts) as ydl:
            paths = FFmpegPostProcessor(ydl)._paths
        assert {pathlib.Path(path).parent for path in paths.values()} == {windows_app.bin}
