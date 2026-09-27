"""Tests for windows/bootstrap.py — the Windows build's first-start setup.

The bundled runtime, venv creation and pip are played by a recording fake:
these tests check which environment the app ends up launched from, and that
a half-built environment is never mistaken for a ready one.
"""

# pyright: reportPrivateUsage=false

import json
import os
import pathlib
import threading
import zipfile
from collections.abc import Callable, Sequence
from typing import Any

import pytest

import launcher
from updater import CommandResult, Outcome
from windows import bootstrap

EXPECTED = {"runtime": "c:\\apps\\yt downloader\\runtime", "python": "3.14.7"}


@pytest.fixture(autouse=True)
def _no_real_setup_files(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(bootstrap, "SETUP_LOG", str(tmp_path / "setup.log"))
    monkeypatch.setattr(bootstrap, "SETUP_LOCK", str(tmp_path / ".yt_setup.lock"))


def make_venv(root: pathlib.Path, marker: object | None = EXPECTED) -> pathlib.Path:
    venv = root / "venv"
    (venv / "Scripts").mkdir(parents=True)
    (venv / "Scripts" / "pythonw.exe").write_bytes(b"MZ")
    if marker is not None:
        (venv / bootstrap.MARKER).write_text(json.dumps(marker), encoding="utf-8")
    return venv


def make_wheels(root: pathlib.Path) -> pathlib.Path:
    """The bundled wheels folder: pip plus the app's dependencies."""
    wheels = root / "wheels"
    wheels.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheels / "pip-26.2.1-py3-none-any.whl", "w") as wheel:
        wheel.writestr("pip/__init__.py", "")
        wheel.writestr("pip/__main__.py", "")
        wheel.writestr("pip-26.2.1.dist-info/METADATA", "Name: pip\nVersion: 26.2.1\n")
        wheel.writestr("pip-26.2.1.dist-info/RECORD", "")
    (wheels / "yt_dlp-2026.9.16.232951.dev0-py3-none-any.whl").write_bytes(b"PK")
    return wheels


class FakeRuntime:
    """Plays the bundled Python and the new venv's pip.

    ``venv`` creates the Scripts folder like the real module does; the pip
    step fails when ``pip_fails`` is set.
    """

    def __init__(self, venv_fails: bool = False, pip_fails: bool = False) -> None:
        self.venv_fails = venv_fails
        self.pip_fails = pip_fails
        self.commands: list[list[str]] = []

    def __call__(
        self,
        cmd: Sequence[str],
        timeout: float | None,
        cancel: threading.Event | None,
        stop_when: Callable[[str], bool] | None = None,
    ) -> CommandResult:
        args = list(cmd)
        self.commands.append(args)
        if "venv" in args:
            if self.venv_fails:
                return CommandResult(1, "", "Error: [WinError 5] Access is denied\n")
            scripts = pathlib.Path(args[-1]) / "Scripts"
            scripts.mkdir(parents=True, exist_ok=True)
            (scripts / "pythonw.exe").write_bytes(b"MZ")
            (scripts / "python.exe").write_bytes(b"MZ")
            return CommandResult(0, "", "")
        if self.pip_fails:
            return CommandResult(
                1, "", "ERROR: Could not find a version that satisfies the requirement Pillow\n"
            )
        return CommandResult(0, "Successfully installed yt-dlp Pillow\n", "")


class TestVenvReady:
    def test_ready_venv(self, tmp_path: pathlib.Path) -> None:
        assert bootstrap.venv_ready(str(make_venv(tmp_path)), EXPECTED) is True

    def test_missing_interpreter(self, tmp_path: pathlib.Path) -> None:
        venv = make_venv(tmp_path)
        (venv / "Scripts" / "pythonw.exe").unlink()
        assert bootstrap.venv_ready(str(venv), EXPECTED) is False

    def test_half_built_venv_has_no_marker(self, tmp_path: pathlib.Path) -> None:
        # Setup died after `venv` but before pip finished: not ready.
        assert bootstrap.venv_ready(str(make_venv(tmp_path, marker=None)), EXPECTED) is False

    def test_app_folder_moved(self, tmp_path: pathlib.Path) -> None:
        # pyvenv.cfg points at the old runtime folder, which may be gone.
        moved = {**EXPECTED, "runtime": "d:\\portable\\yt downloader\\runtime"}
        assert bootstrap.venv_ready(str(make_venv(tmp_path)), moved) is False

    def test_bundled_python_changed(self, tmp_path: pathlib.Path) -> None:
        # Compiled extensions in the venv belong to the old interpreter.
        newer = {**EXPECTED, "python": "3.15.0"}
        assert bootstrap.venv_ready(str(make_venv(tmp_path)), newer) is False

    def test_corrupt_marker(self, tmp_path: pathlib.Path) -> None:
        venv = make_venv(tmp_path)
        (venv / bootstrap.MARKER).write_text("{half", encoding="utf-8")
        assert bootstrap.venv_ready(str(venv), EXPECTED) is False


class TestSetup:
    @staticmethod
    def run(
        tmp_path: pathlib.Path, runtime: FakeRuntime, **kwargs: Any
    ) -> tuple[pathlib.Path, pathlib.Path, Any]:
        venv = tmp_path / "venv"
        wheels = kwargs.pop("wheels", None) or make_wheels(tmp_path)
        result = bootstrap.setup(
            str(venv),
            kwargs.pop("progress", lambda *_: None),
            runner=runtime,
            wheels=str(wheels),
            marker=EXPECTED,
            **kwargs,
        )
        return venv, wheels, result

    def test_creates_the_venv_then_installs_the_bundled_wheels(
        self, tmp_path: pathlib.Path
    ) -> None:
        runtime = FakeRuntime()
        venv, wheels, result = self.run(tmp_path, runtime, python="rt\\pythonw.exe")
        assert result.outcome is Outcome.UPDATED
        create, install = runtime.commands
        assert create[:1] == ["rt\\pythonw.exe"]
        assert create[-4:] == ["venv", "--clear", "--without-pip", str(venv)]
        assert install[0] == str(venv / "Scripts" / "python.exe")
        assert install[1:4] == ["-m", "pip", "install"]
        # Offline and from the bundle only, and never building from source.
        assert "--no-index" in install
        assert install[install.index("--find-links") + 1] == str(wheels)
        assert "--only-binary=:all:" in install
        # Compiling ~2000 modules up front tripled the setup time; Python
        # compiles the few it imports, on first use, instead.
        assert "--no-compile" in install

    def test_pip_is_unpacked_into_the_venv(self, tmp_path: pathlib.Path) -> None:
        # ensurepip compiles everything (seconds), and pip refuses to install
        # itself from its own wheel on Windows ("To modify pip, please run").
        # The updater needs pip in the venv afterwards.
        venv, _wheels, _result = self.run(tmp_path, FakeRuntime())
        site = venv / "Lib" / "site-packages"
        assert (site / "pip" / "__main__.py").is_file()
        assert (site / "pip-26.2.1.dist-info" / "METADATA").is_file()

    def test_missing_pip_wheel_is_reported(self, tmp_path: pathlib.Path) -> None:
        wheels = tmp_path / "wheels"
        wheels.mkdir()
        runtime = FakeRuntime()
        _venv, _wheels, result = self.run(tmp_path, runtime, wheels=wheels)
        assert result.outcome is Outcome.FAILED
        assert "pip" in result.message
        assert runtime.commands == []

    def test_broken_pip_wheel_is_reported(self, tmp_path: pathlib.Path) -> None:
        wheels = make_wheels(tmp_path)
        (wheels / "pip-26.2.1-py3-none-any.whl").write_bytes(b"not a zip")
        runtime = FakeRuntime()
        venv, _wheels, result = self.run(tmp_path, runtime, wheels=wheels)
        assert result.outcome is Outcome.FAILED
        assert "pip" in result.message
        assert len(runtime.commands) == 1  # stopped before installing anything
        assert not (venv / bootstrap.MARKER).exists()

    def test_seed_requirements_accept_a_nightly_yt_dlp(self) -> None:
        # A plain "yt-dlp[default]" would reject a bundled nightly wheel.
        assert any(
            req.startswith("yt-dlp[default]>=") and "dev" in req
            for req in bootstrap.SEED_REQUIREMENTS
        )

    def test_marker_is_written_only_after_pip_succeeds(self, tmp_path: pathlib.Path) -> None:
        venv, _wheels, _result = self.run(tmp_path, FakeRuntime())
        assert json.loads((venv / bootstrap.MARKER).read_text(encoding="utf-8")) == EXPECTED

    def test_failed_install_leaves_no_marker(self, tmp_path: pathlib.Path) -> None:
        venv, _wheels, result = self.run(tmp_path, FakeRuntime(pip_fails=True))
        assert result.outcome is Outcome.FAILED
        assert "Could not find a version that satisfies the requirement Pillow" in result.message
        assert not (venv / bootstrap.MARKER).exists()

    def test_failed_venv_stops_before_pip(self, tmp_path: pathlib.Path) -> None:
        runtime = FakeRuntime(venv_fails=True)
        _venv, _wheels, result = self.run(tmp_path, runtime)
        assert result.outcome is Outcome.FAILED
        assert "Access is denied" in result.message
        assert len(runtime.commands) == 1

    def test_reports_each_step(self, tmp_path: pathlib.Path) -> None:
        seen: list[tuple[str, bool]] = []
        self.run(
            tmp_path,
            FakeRuntime(),
            progress=lambda message, skippable: seen.append((message, skippable)),
        )
        assert len(seen) == 2
        assert all(skippable is False for _message, skippable in seen)

    def test_writes_a_log(self, tmp_path: pathlib.Path) -> None:
        log = tmp_path / "setup.log"
        self.run(tmp_path, FakeRuntime(pip_fails=True), log_path=str(log))
        text = log.read_text(encoding="utf-8")
        assert "--no-index" in text
        assert "Could not find a version" in text


class TestAppCommand:
    def test_runs_the_gui_from_the_venv(self) -> None:
        cmd = bootstrap.app_command("V", ["--no-update"], app_dir="A")
        assert cmd == [
            os.path.join("V", "Scripts", "pythonw.exe"),
            "-E",
            os.path.join("A", "gui.py"),
            "--no-update",
        ]


class _DrainingSplash:
    def __init__(self, cancel: threading.Event) -> None:
        self.cancel = cancel

    def run(self, events: launcher.Events) -> None:
        while events.get(timeout=10)[0] != "done":
            pass


class _Lock:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class TestMain:
    @pytest.fixture
    def env(self, tmp_path: pathlib.Path) -> dict[str, Any]:
        launched: list[list[str]] = []
        messages: list[tuple[str, str, bool]] = []
        lock = _Lock()
        return {
            "venv": str(tmp_path / "venv"),
            "launched": launched,
            "messages": messages,
            "lock": lock,
            "kwargs": {
                "venv": str(tmp_path / "venv"),
                "marker": EXPECTED,
                "launch": launched.append,
                "show_message": lambda title, text, error=False: messages.append(
                    (title, text, error)
                ),
                "splash_factory": _DrainingSplash,
                "acquire_lock": lambda: lock,
                "app_dir": "A",
                "wheels": str(make_wheels(tmp_path)),
            },
        }

    def test_ready_venv_starts_the_app_straight_away(
        self, env: dict[str, Any], tmp_path: pathlib.Path
    ) -> None:
        make_venv(tmp_path)
        runtime = FakeRuntime()
        assert bootstrap.main(["--no-update"], runner=runtime, **env["kwargs"]) == 0
        assert runtime.commands == []
        assert env["launched"] == [bootstrap.app_command(env["venv"], ["--no-update"], app_dir="A")]

    def test_first_start_sets_up_then_starts_the_app(self, env: dict[str, Any]) -> None:
        runtime = FakeRuntime()
        assert bootstrap.main([], runner=runtime, **env["kwargs"]) == 0
        assert len(runtime.commands) == 2
        assert env["launched"] == [bootstrap.app_command(env["venv"], [], app_dir="A")]
        assert env["lock"].closed

    def test_failed_setup_explains_and_does_not_start(self, env: dict[str, Any]) -> None:
        code = bootstrap.main([], runner=FakeRuntime(pip_fails=True), **env["kwargs"])
        assert code == 1
        assert env["launched"] == []
        [(_title, text, error)] = env["messages"]
        assert error is True
        assert "Pillow" in text
        assert env["lock"].closed

    def test_second_start_during_setup_waits_its_turn(self, env: dict[str, Any]) -> None:
        # Two first starts building one venv at once would break it.
        kwargs = {**env["kwargs"], "acquire_lock": lambda: None}
        runtime = FakeRuntime()
        assert bootstrap.main([], runner=runtime, **kwargs) == 0
        assert runtime.commands == []
        assert env["launched"] == []
        assert len(env["messages"]) == 1

    def test_setup_finished_by_another_start_is_not_repeated(
        self, env: dict[str, Any], tmp_path: pathlib.Path
    ) -> None:
        # The venv became ready while this start waited for the lock.
        def lock_then_ready() -> _Lock:
            make_venv(tmp_path)
            lock: _Lock = env["lock"]
            return lock

        runtime = FakeRuntime()
        kwargs = {**env["kwargs"], "acquire_lock": lock_then_ready}
        assert bootstrap.main([], runner=runtime, **kwargs) == 0
        assert runtime.commands == []
        assert len(env["launched"]) == 1


class TestExpectedMarker:
    def test_identifies_the_runtime_folder_and_python(self, tmp_path: pathlib.Path) -> None:
        marker = bootstrap.expected_marker(str(tmp_path / "Runtime"))
        assert marker["runtime"] == os.path.normcase(str(tmp_path / "Runtime"))
        assert marker["python"].count(".") == 2


class TestDefaultVenvDir:
    def test_lives_in_local_app_data(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        assert bootstrap.default_venv_dir() == str(tmp_path / "YT_Downloader" / "venv")
