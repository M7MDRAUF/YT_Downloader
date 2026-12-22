"""Tests for windows/check_build.py — the first start of a finished build.

The start itself is verified by running it on a real build (CI does); these
cover what surrounds it.
"""

import os
import pathlib
import subprocess
import zipfile
from typing import Any

import pytest

from windows import check_build


class TestNewPcEnvironment:
    MACHINE = {  # noqa: RUF012 - a constant
        "SYSTEMROOT": r"C:\Windows",
        "TEMP": r"C:\Temp",
        "PATH": r"C:\ffmpeg\bin;C:\deno",
        "LOCALAPPDATA": r"C:\Users\me\AppData\Local",
        "APPDATA": r"C:\Users\me\AppData\Roaming",
    }

    def test_an_installed_copy_of_the_app_is_out_of_reach(self) -> None:
        env = check_build.new_pc_environment("profile", self.MACHINE)
        assert env["LOCALAPPDATA"] == os.path.join("profile", "Local")
        assert env["APPDATA"] == os.path.join("profile", "Roaming")

    def test_this_machines_programs_do_not_stand_in_for_missing_ones(self) -> None:
        env = check_build.new_pc_environment("profile", self.MACHINE)
        assert "ffmpeg" not in env["PATH"]
        assert "deno" not in env["PATH"]
        assert r"C:\Windows" in env["PATH"]

    def test_the_rest_stays(self) -> None:
        assert check_build.new_pc_environment("profile", self.MACHINE)["TEMP"] == r"C:\Temp"


class TestAppFolder:
    def test_a_folder_is_used_as_it_is(self, tmp_path: pathlib.Path) -> None:
        assert check_build.app_folder(str(tmp_path), "unused") == str(tmp_path)

    def test_a_zip_is_unpacked_first(self, tmp_path: pathlib.Path) -> None:
        # The zip is what people get.
        archive = tmp_path / "YT-Downloader-1.1.0-windows-x64.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("YT Downloader/app/bootstrap.py", "")
        root = pathlib.Path(check_build.app_folder(str(archive), str(tmp_path / "temp")))
        assert root.name == "YT Downloader"
        assert (root / "app" / "bootstrap.py").is_file()


def record_commands(monkeypatch: pytest.MonkeyPatch, failing: str = "") -> list[list[str]]:
    """The commands check() will run; the *failing* step exits with 1."""
    commands: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: Any) -> "subprocess.CompletedProcess[str]":
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if failing in cmd else 0)

    monkeypatch.setattr(check_build.subprocess, "run", run)
    return commands


class TestCheck:
    def test_sets_up_with_the_runtime_then_looks_from_the_new_environment(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commands = record_commands(monkeypatch)
        check_build.check(str(tmp_path))
        setup, probe = commands
        assert setup[0] == str(tmp_path / "runtime" / "python.exe")
        assert "setup" in setup
        assert probe[0].endswith(os.path.join("YT_Downloader", "venv", "Scripts", "python.exe"))
        assert not probe[0].startswith(str(tmp_path))
        assert "probe" in probe

    @pytest.mark.parametrize(("step", "ran"), [("setup", 1), ("probe", 2)])
    def test_a_failed_step_fails_the_check(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, step: str, ran: int
    ) -> None:
        commands = record_commands(monkeypatch, failing=step)
        with pytest.raises(SystemExit, match=step):
            check_build.check(str(tmp_path))
        assert len(commands) == ran
