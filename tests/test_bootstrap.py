"""Tests for windows/bootstrap.py — the Windows build's first-start setup.

The bundled runtime, venv creation and pip are played by a recording fake:
these tests check which environment the app ends up launched from, and that
a half-built environment is never mistaken for a ready one.
"""

# pyright: reportPrivateUsage=false

import json
import os
import pathlib
import shutil
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar

import pytest

import launcher
import updater
from tests.helpers import NO_DNS, FakePip, wheel_name
from updater import CommandResult, Outcome, UpdateResult
from version import __version__
from windows import bootstrap

# What setup() is told to record. venv_ready() tests build a real runtime
# folder instead (make_runtime): it looks at the file system.
EXPECTED = {"runtime": "c:\\apps\\yt downloader\\runtime", "python": "3.14"}


@pytest.fixture(autouse=True)
def _no_real_setup_files(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(bootstrap, "SETUP_LOG", str(tmp_path / "setup.log"))
    monkeypatch.setattr(launcher, "_LOCK_FILE", str(tmp_path / ".yt_gui.lock"))
    monkeypatch.setattr(launcher, "GUI_LOG", str(tmp_path / "gui.log"))


def make_runtime(root: pathlib.Path) -> dict[str, str]:
    """The bundled runtime folder; returns the marker a venv built from it records."""
    runtime = root / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "pythonw.exe").write_bytes(b"MZ")
    return bootstrap.expected_marker(str(runtime))


def make_venv(
    root: pathlib.Path, marker: object | None, home: pathlib.Path | None = None
) -> pathlib.Path:
    """A venv whose pyvenv.cfg names *home* (default: root/runtime), with
    *marker* written unless it is None (a half-built venv)."""
    venv = root / "venv"
    (venv / "Scripts").mkdir(parents=True)
    (venv / "Scripts" / "pythonw.exe").write_bytes(b"MZ")
    home = root / "runtime" if home is None else home
    (venv / "pyvenv.cfg").write_text(
        f"home = {home}\ninclude-system-site-packages = false\nversion = 3.14.7\n",
        encoding="utf-8",
    )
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

    ``venv`` creates the Scripts folder like the real module does, and
    ``--clear`` empties the old one first; the pip step fails when
    ``pip_fails`` is set, with *pip_error* if given.
    """

    def __init__(
        self, venv_fails: bool = False, pip_fails: bool = False, pip_error: str | None = None
    ) -> None:
        self.venv_fails = venv_fails
        self.pip_fails = pip_fails or pip_error is not None
        self.pip_error = pip_error or (
            "ERROR: Could not find a version that satisfies the requirement Pillow\n"
        )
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
            if "--clear" in args:
                shutil.rmtree(args[-1], ignore_errors=True)
            scripts = pathlib.Path(args[-1]) / "Scripts"
            scripts.mkdir(parents=True, exist_ok=True)
            (scripts / "pythonw.exe").write_bytes(b"MZ")
            (scripts / "python.exe").write_bytes(b"MZ")
            return CommandResult(0, "", "")
        if self.pip_fails:
            return CommandResult(1, "", self.pip_error)
        return CommandResult(0, "Successfully installed yt-dlp Pillow\n", "")


class TestVenvReady:
    @pytest.fixture
    def expected(self, tmp_path: pathlib.Path) -> dict[str, str]:
        return make_runtime(tmp_path)

    def test_ready_venv(self, tmp_path: pathlib.Path, expected: dict[str, str]) -> None:
        assert bootstrap.venv_ready(str(make_venv(tmp_path, expected)), expected) is True

    def test_missing_interpreter(self, tmp_path: pathlib.Path, expected: dict[str, str]) -> None:
        venv = make_venv(tmp_path, expected)
        (venv / "Scripts" / "pythonw.exe").unlink()
        assert bootstrap.venv_ready(str(venv), expected) is False

    def test_half_built_venv_has_no_marker(
        self, tmp_path: pathlib.Path, expected: dict[str, str]
    ) -> None:
        # Setup died after `venv` but before pip finished: not ready.
        assert bootstrap.venv_ready(str(make_venv(tmp_path, None)), expected) is False

    def test_app_folder_moved(self, tmp_path: pathlib.Path, expected: dict[str, str]) -> None:
        # pyvenv.cfg points at the old runtime folder, which may be gone.
        moved = {**expected, "runtime": "d:\\portable\\yt downloader\\runtime"}
        assert bootstrap.venv_ready(str(make_venv(tmp_path, expected)), moved) is False

    def test_bundled_python_changed(self, tmp_path: pathlib.Path, expected: dict[str, str]) -> None:
        # Compiled extensions in the venv belong to the old interpreter.
        newer = {**expected, "python": "3.15"}
        assert bootstrap.venv_ready(str(make_venv(tmp_path, expected)), newer) is False

    def test_corrupt_marker(self, tmp_path: pathlib.Path, expected: dict[str, str]) -> None:
        venv = make_venv(tmp_path, expected)
        (venv / bootstrap.MARKER).write_text("{half", encoding="utf-8")
        assert bootstrap.venv_ready(str(venv), expected) is False

    def test_the_interpreter_the_venv_names_is_gone(
        self, tmp_path: pathlib.Path, expected: dict[str, str]
    ) -> None:
        # Built through a junction, subst or mapped drive that has since gone:
        # the marker (real paths) still matches, but the venv's launcher looks
        # for Python where pyvenv.cfg says, and every start would fail.
        venv = make_venv(tmp_path, expected, home=tmp_path / "gone")
        assert bootstrap.venv_ready(str(venv), expected) is False

    def test_a_venv_that_names_its_runtime_through_a_junction(
        self, tmp_path: pathlib.Path, expected: dict[str, str]
    ) -> None:
        # Built through a junction that is still there (by an older version,
        # say): the same runtime, so no rebuild on every start.
        if sys.platform != "win32":
            pytest.skip("NTFS junctions")
        import _winapi

        _winapi.CreateJunction(str(tmp_path / "runtime"), str(tmp_path / "runtime-link"))
        venv = make_venv(tmp_path, expected, home=tmp_path / "runtime-link")
        assert bootstrap.venv_ready(str(venv), expected) is True

    def test_a_venv_of_another_interpreter(
        self, tmp_path: pathlib.Path, expected: dict[str, str]
    ) -> None:
        other = tmp_path / "other"
        other.mkdir()
        (other / "pythonw.exe").write_bytes(b"MZ")
        venv = make_venv(tmp_path, expected, home=other)
        assert bootstrap.venv_ready(str(venv), expected) is False

    def test_pyvenv_cfg_without_home(
        self, tmp_path: pathlib.Path, expected: dict[str, str]
    ) -> None:
        venv = make_venv(tmp_path, expected)
        (venv / "pyvenv.cfg").write_text("version = 3.14.7\n", encoding="utf-8")
        assert bootstrap.venv_ready(str(venv), expected) is False

    def test_no_pyvenv_cfg(self, tmp_path: pathlib.Path, expected: dict[str, str]) -> None:
        venv = make_venv(tmp_path, expected)
        (venv / "pyvenv.cfg").unlink()
        assert bootstrap.venv_ready(str(venv), expected) is False


class TestSetup:
    @staticmethod
    def run(
        tmp_path: pathlib.Path, runtime: bootstrap.Runner, **kwargs: Any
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
        assert create[:1] == [os.path.realpath("rt\\pythonw.exe")]
        # Isolated: no PYTHON* settings or user site-packages of this machine.
        assert create[1] == "-I"
        assert create[-4:] == ["venv", "--clear", "--without-pip", str(venv)]
        assert install[0] == str(venv / "Scripts" / "python.exe")
        assert install[1:5] == ["-P", "-m", "pip", "install"]
        # Offline and from the bundle only, and never building from source.
        assert "--no-index" in install
        assert install[install.index("--find-links") + 1] == str(wheels)
        assert "--only-binary=:all:" in install
        # Compiling ~2000 modules up front took 14-17 s of a 23 s setup;
        # Python compiles the few it imports, on first use, instead.
        assert "--no-compile" in install

    def test_seed_install_ignores_pip_configuration(self, tmp_path: pathlib.Path) -> None:
        # A pip.ini meant for the user's own projects (target=, user=,
        # require-virtualenv=...) has no say over the app's bundled install.
        runtime = FakeRuntime()
        self.run(tmp_path, runtime)
        _create, install = runtime.commands
        assert "--isolated" in install

    def test_app_folder_with_brackets_in_its_name(self, tmp_path: pathlib.Path) -> None:
        # "YT Downloader [portable]" is a fine folder name, but to glob,
        # [...] is a pattern.
        wheels = make_wheels(tmp_path / "YT Downloader [portable]")
        _venv, _wheels, result = self.run(tmp_path, FakeRuntime(), wheels=wheels)
        assert result.outcome is Outcome.UPDATED

    def test_a_failed_rebuild_never_leaves_a_trusted_marker(self, tmp_path: pathlib.Path) -> None:
        # `venv --clear` can stop part-way (a file in use): whatever it left
        # must not pass for a finished environment.
        venv = make_venv(tmp_path, EXPECTED)
        _venv, _wheels, result = self.run(tmp_path, FakeRuntime(venv_fails=True))
        assert result.outcome is Outcome.FAILED
        assert not (venv / bootstrap.MARKER).exists()

    def test_never_raises(self, tmp_path: pathlib.Path) -> None:
        def crashing(
            _cmd: Sequence[str],
            _timeout: float | None,
            _cancel: threading.Event | None,
            _stop_when: Callable[[str], bool] | None = None,
            /,
        ) -> CommandResult:
            raise RuntimeError("disk on fire")

        log = tmp_path / "setup.log"
        _venv, _wheels, result = self.run(tmp_path, crashing, log_path=str(log))
        assert result.outcome is Outcome.FAILED
        assert "disk on fire" in result.message
        assert "Traceback" in log.read_text(encoding="utf-8")

    def test_a_long_error_is_shortened_for_the_message(self, tmp_path: pathlib.Path) -> None:
        # The reason is shown in a message box; the log keeps all of it.
        error = "ERROR: " + "x" * 5000
        log = tmp_path / "setup.log"
        _venv, _wheels, result = self.run(tmp_path, FakeRuntime(pip_error=error), log_path=str(log))
        assert result.outcome is Outcome.FAILED
        assert len(result.message) < 400
        assert "x" * 5000 in log.read_text(encoding="utf-8")

    def test_builds_from_the_interpreter_s_real_path(self, tmp_path: pathlib.Path) -> None:
        # pyvenv.cfg records the path venv ran with: started through a
        # junction or subst drive that later goes, the venv would be dead.
        if sys.platform != "win32":
            pytest.skip("NTFS junctions")
        import _winapi

        real = tmp_path / "real"
        real.mkdir()
        (real / "pythonw.exe").write_bytes(b"MZ")
        _winapi.CreateJunction(str(real), str(tmp_path / "link"))
        runtime = FakeRuntime()
        self.run(tmp_path, runtime, python=str(tmp_path / "link" / "pythonw.exe"))
        assert os.path.normcase(runtime.commands[0][0]) == os.path.normcase(
            os.path.realpath(real / "pythonw.exe")
        )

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

    @pytest.mark.parametrize(
        ("deno_wheel", "yt_dlp"),
        [
            (None, "yt-dlp[default,pin]>=0.dev0"),  # Windows on ARM64: deno has no wheel
            ("deno-2.9.9-py3-none-win_amd64.whl", "yt-dlp[default,pin,deno,pin-deno]>=0.dev0"),
            ("denoiser-1.0-py3-none-any.whl", "yt-dlp[default,pin]>=0.dev0"),
        ],
    )
    def test_installs_what_was_bundled(
        self, tmp_path: pathlib.Path, deno_wheel: str | None, yt_dlp: str
    ) -> None:
        # Offline, asking for deno without its wheel would fail every first
        # start; and without "dev", a bundled nightly yt-dlp would be refused.
        wheels = make_wheels(tmp_path / "YT Downloader [portable]")
        if deno_wheel:
            (wheels / deno_wheel).write_bytes(b"PK")
        runtime = FakeRuntime()
        self.run(tmp_path, runtime, wheels=wheels)
        assert runtime.commands[-1][-2:] == [yt_dlp, "Pillow"]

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

    @pytest.mark.parametrize("pip_fails", [False, True])
    def test_a_rebuild_remembers_the_update_that_broke_the_venv(
        self, tmp_path: pathlib.Path, pip_fails: bool
    ) -> None:
        # Also when this setup fails: the next start tries again from here.
        venv = make_venv(tmp_path, None)
        held_back = {"app_version": __version__, "pins": [["yt-dlp", "2026.8.19"]]}
        (venv / updater.STATE_NAME).write_text(
            json.dumps({"held_back": held_back, "installing": [["yt-dlp", "1"]]}),
            encoding="utf-8",
        )
        self.run(tmp_path, FakeRuntime(pip_fails=pip_fails))
        # Only that: the interrupted install went with the old environment.
        assert updater.read_state(str(venv / updater.STATE_NAME)) == {"held_back": held_back}

    @pytest.mark.parametrize("state", [None, "{corrupt", '{"nightly_holdover": "2026.9.20"}'])
    def test_a_rebuild_with_nothing_to_remember(
        self, tmp_path: pathlib.Path, state: str | None
    ) -> None:
        venv = make_venv(tmp_path, None)
        if state is not None:
            (venv / updater.STATE_NAME).write_text(state, encoding="utf-8")
        _venv, _wheels, result = self.run(tmp_path, FakeRuntime())
        assert result.outcome is Outcome.UPDATED
        assert not (venv / updater.STATE_NAME).exists()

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


class _App:
    """The Windows app from one start to the next: setup when the venv is not
    trusted, then launcher.main() with the real update on a fake pip."""

    BUNDLED: ClassVar[dict[str, str]] = {"yt-dlp": "2026.6.9", "idna": "3.19", "pillow": "12.0.0"}

    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.venv = tmp_path / "venv"
        self.wheels = make_wheels(tmp_path)
        for name, version in self.BUNDLED.items():
            (self.wheels / wheel_name(name, version)).write_bytes(b"PK")
        self.setups = 0
        self.pip = FakePip(
            installed={},
            latest={"yt-dlp": "2026.8.19", "idna": "3.20", "pillow": "12.1.0"},
            pins={
                "2026.6.9": {"idna": "3.19"},
                "2026.8.19": {"idna": "3.20"},
                "2026.9.20": {"idna": "3.21"},
            },
            broken={("yt-dlp", "2026.9.20")},
        )
        self._monkeypatch = monkeypatch
        monkeypatch.setattr(launcher, "_environment_dir", lambda: str(self.venv))
        monkeypatch.setenv(updater.BUNDLED_WHEELS_ENV, str(self.wheels))

    def start(self, runner: updater.Runner | None = None) -> Outcome:
        marker = self.venv / bootstrap.MARKER
        if not marker.exists():
            bootstrap.setup(
                str(self.venv),
                lambda *_: None,
                runner=FakeRuntime(),
                wheels=str(self.wheels),
                marker=EXPECTED,
            )
            self.setups += 1
            self.pip.installed = dict(self.BUNDLED)
            self.pip.damaged = set()
        self._monkeypatch.setenv(launcher.REPAIR_MARKER_ENV, str(marker))
        shown: list[UpdateResult | None] = []
        launcher.main(
            [],
            update=lambda _argv: updater.update_dependencies(
                runner=runner or self.pip,
                version_of=self.pip.version_of,
                files=self.pip,
                log_path=None,
                state_path=str(self.venv / updater.STATE_NAME),
            ),
            load_app=lambda: shown.append,
        )
        [result] = shown
        assert result is not None
        return result.outcome


class TestStartsAfterABrokenUpdate:
    @pytest.fixture
    def app(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _App:
        return _App(tmp_path, monkeypatch)

    def test_a_bad_release_is_not_installed_again_after_the_rebuild(self, app: _App) -> None:
        # It fails beside idna 3.21, and cannot be undone. The rebuilt venv has
        # the bundled versions, so what pip offers now is another set.
        assert app.start() is Outcome.UPDATED
        app.pip.latest.update({"yt-dlp": "2026.9.20", "idna": "3.21"})
        app.pip.failing_pins = {"yt-dlp==2026.8.19"}  # a file in use, say
        assert app.start() is Outcome.BROKEN
        app.pip.calls.clear()
        app.pip.offline = NO_DNS
        assert app.start() is Outcome.CHECK_FAILED
        assert app.pip.installed == app.BUNDLED
        app.pip.offline = ""
        assert app.start() is Outcome.UPDATED  # Pillow is no part of it
        assert app.pip.installed == {"yt-dlp": "2026.6.9", "idna": "3.19", "pillow": "12.1.0"}
        assert not any("yt-dlp==2026.9.20" in call.cmd for call in app.pip.calls)
        assert [app.start() for _ in range(2)] == [Outcome.HELD_BACK, Outcome.HELD_BACK]
        assert app.setups == 2  # the first start, and the repair

        app.pip.latest["yt-dlp"] = "2026.9.21"  # the fix
        assert app.start() is Outcome.UPDATED
        assert app.pip.installed["yt-dlp"] == "2026.9.21"

    def test_an_interrupted_one_is_undone_without_a_network_or_a_rebuild(self, app: _App) -> None:
        app.pip.latest.update({"yt-dlp": "2026.9.20", "idna": "3.21"})

        class PowerCutError(BaseException):
            pass

        def cut_after_the_install(
            cmd: Sequence[str],
            timeout: float | None,
            cancel: threading.Event | None,
            stop_when: Callable[[str], bool] | None = None,
        ) -> CommandResult:
            result = app.pip(cmd, timeout, cancel, stop_when)
            if app.pip.kinds()[-1] == "install":
                raise PowerCutError
            return result

        with pytest.raises(PowerCutError):
            app.start(cut_after_the_install)
        app.pip.offline = NO_DNS
        assert app.start() is Outcome.CHECK_FAILED
        assert app.pip.installed == app.BUNDLED
        app.pip.offline = ""
        assert app.start() is Outcome.ROLLED_BACK  # only now is it known to be bad
        assert [app.start() for _ in range(2)] == [Outcome.UPDATED, Outcome.HELD_BACK]
        assert app.setups == 1


class TestAppCommand:
    def test_runs_the_gui_from_the_venv(self) -> None:
        cmd = bootstrap.app_command("V", ["--no-update"], app_dir="A")
        assert cmd == [
            os.path.join("V", "Scripts", "pythonw.exe"),
            "-E",
            # A native crash leaves a Python traceback in the log.
            "-X",
            "faulthandler",
            os.path.join("A", "gui.py"),
            "--no-update",
        ]


class TestLaunch:
    def test_the_app_s_output_goes_to_a_log(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        # pythonw has no console: without the log, an error after the app
        # opened would leave no trace.
        log = tmp_path / "gui.log"
        monkeypatch.setattr(launcher, "GUI_LOG", str(log))
        code = "import sys; print('to stdout'); print('to stderr', file=sys.stderr)"
        process = bootstrap._launch([sys.executable, "-c", code], str(tmp_path), os.environ)
        assert process.wait(timeout=60) == 0
        text = log.read_text(encoding="utf-8", errors="replace")
        assert "to stdout" in text
        assert "to stderr" in text

    def test_a_log_that_cannot_be_written_does_not_stop_the_app(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(launcher, "GUI_LOG", str(tmp_path / "missing folder" / "gui.log"))
        process = bootstrap._launch([sys.executable, "-c", "print(1)"], str(tmp_path), os.environ)
        assert process.wait(timeout=60) == 0

    @pytest.mark.skipif(sys.platform != "win32", reason="how Windows treats a file in use")
    def test_a_second_start_keeps_the_log_of_the_copy_that_runs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        log, go_on = tmp_path / "gui.log", tmp_path / "go on"
        monkeypatch.setattr(launcher, "GUI_LOG", str(log))

        def start(code: str) -> Any:
            return bootstrap._launch([sys.executable, "-c", code], str(tmp_path), os.environ)

        running = start(
            "import os, time\n"
            "print('before', flush=True)\n"
            f"while not os.path.exists({str(go_on)!r}): time.sleep(0.01)\n"
            "print('after')"
        )
        try:
            deadline = time.monotonic() + 30
            while "before" not in log.read_text(encoding="utf-8"):
                assert time.monotonic() < deadline, "the first copy never started"
                time.sleep(0.01)
            assert start("pass").wait(timeout=60) == 0  # finds the lock taken, and ends
        finally:
            go_on.touch()
            assert running.wait(timeout=60) == 0
        assert log.read_text(encoding="utf-8").split() == ["before", "after"]

        assert start("print('new')").wait(timeout=60) == 0  # control: nothing runs now
        assert log.read_text(encoding="utf-8").split() == ["new"]

    def test_runs_in_the_given_folder_with_the_given_environment(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        log = tmp_path / "gui.log"
        monkeypatch.setattr(launcher, "GUI_LOG", str(log))
        code = "import os; print(os.getcwd()); print(os.environ['YT_TEST_VALUE'])"
        process = bootstrap._launch(
            [sys.executable, "-c", code], str(tmp_path), {**os.environ, "YT_TEST_VALUE": "here"}
        )
        assert process.wait(timeout=60) == 0
        cwd, value = log.read_text(encoding="utf-8", errors="replace").splitlines()
        assert os.path.normcase(cwd) == os.path.normcase(str(tmp_path))
        assert value == "here"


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
        expected = make_runtime(tmp_path)
        launched: list[list[str]] = []
        contexts: list[tuple[str, dict[str, str]]] = []
        messages: list[tuple[str, str, bool]] = []
        lock_closed_when_shown: list[bool] = []
        lock = _Lock()

        def launch(cmd: list[str], cwd: str, environment: Mapping[str, str]) -> None:
            launched.append(cmd)
            contexts.append((cwd, dict(environment)))

        def show_message(title: str, text: str, error: bool = False) -> None:
            messages.append((title, text, error))
            lock_closed_when_shown.append(lock.closed)

        return {
            "venv": str(tmp_path / "venv"),
            "expected": expected,
            "launched": launched,
            "contexts": contexts,
            "messages": messages,
            "lock_closed_when_shown": lock_closed_when_shown,
            "lock": lock,
            "kwargs": {
                "venv": str(tmp_path / "venv"),
                "marker": expected,
                "launch": launch,
                "show_message": show_message,
                "splash_factory": _DrainingSplash,
                "acquire_lock": lambda: lock,
                "app_dir": "A",
                "wheels": str(make_wheels(tmp_path)),
            },
        }

    def test_ready_venv_starts_the_app_straight_away(
        self, env: dict[str, Any], tmp_path: pathlib.Path
    ) -> None:
        make_venv(tmp_path, env["expected"])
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
        # YT Downloader.exe adds no message of its own for this exit code.
        assert code == bootstrap.EXIT_REPORTED
        assert env["launched"] == []
        [(_title, text, error)] = env["messages"]
        assert error is True
        assert "Pillow" in text
        # Freed before the message: a start made meanwhile simply tries again.
        assert env["lock_closed_when_shown"] == [True]

    def test_the_app_is_told_where_the_marker_is(self, env: dict[str, Any]) -> None:
        # launcher.py removes it when the app cannot load, so that the next
        # start rebuilds the venv.
        assert bootstrap.main([], runner=FakeRuntime(), **env["kwargs"]) == 0
        [(cwd, environment)] = env["contexts"]
        assert cwd == "A"
        assert environment[launcher.REPAIR_MARKER_ENV] == os.path.join(
            env["venv"], bootstrap.MARKER
        )

    def test_the_app_is_told_where_the_bundled_wheels_are(self, env: dict[str, Any]) -> None:
        # updater.py rolls back from them when the network is gone.
        assert bootstrap.main([], runner=FakeRuntime(), **env["kwargs"]) == 0
        [(_cwd, environment)] = env["contexts"]
        assert environment[updater.BUNDLED_WHEELS_ENV] == env["kwargs"]["wheels"]

    def test_a_lock_file_that_cannot_be_written_is_explained(self, env: dict[str, Any]) -> None:
        def denied() -> _Lock:
            raise PermissionError(13, "Permission denied")

        runtime = FakeRuntime()
        kwargs = {**env["kwargs"], "acquire_lock": denied}
        assert bootstrap.main([], runner=runtime, **kwargs) == bootstrap.EXIT_REPORTED
        assert runtime.commands == []
        assert env["launched"] == []
        [(_title, text, error)] = env["messages"]
        assert error is True
        assert "Permission denied" in text
        assert os.path.dirname(launcher._LOCK_FILE) in text
        assert "already open" not in text

    def test_does_not_rebuild_the_venv_of_a_running_app(self, env: dict[str, Any]) -> None:
        # The folder moved while the app was running: rebuilding would
        # delete files the running app has loaded. Its lock says it runs.
        kwargs = {key: value for key, value in env["kwargs"].items() if key != "acquire_lock"}
        running = launcher.acquire_instance_lock()
        assert running is not None
        try:
            runtime = FakeRuntime()
            assert bootstrap.main([], runner=runtime, **kwargs) == 0
            assert runtime.commands == []
            assert env["launched"] == []
            assert len(env["messages"]) == 1
        finally:
            running.close()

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
            make_venv(tmp_path, env["expected"])
            lock: _Lock = env["lock"]
            return lock

        runtime = FakeRuntime()
        kwargs = {**env["kwargs"], "acquire_lock": lock_then_ready}
        assert bootstrap.main([], runner=runtime, **kwargs) == 0
        assert runtime.commands == []
        assert len(env["launched"]) == 1


class TestExpectedMarker:
    def test_identifies_the_runtime_folder(self, tmp_path: pathlib.Path) -> None:
        marker = bootstrap.expected_marker(str(tmp_path / "Runtime"))
        assert marker["runtime"] == os.path.normcase(os.path.realpath(tmp_path / "Runtime"))

    def test_a_new_version_of_the_app_refreshes_the_venv(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        # Unpacked over the old one, say: same folder, same Python, but newer
        # wheels, and perhaps ones the old build did not have at all.
        venv = str(make_venv(tmp_path, make_runtime(tmp_path)))
        runtime = str(tmp_path / "runtime")
        assert bootstrap.venv_ready(venv, bootstrap.expected_marker(runtime)) is True
        monkeypatch.setattr(bootstrap, "__version__", "99.0")
        assert bootstrap.venv_ready(venv, bootstrap.expected_marker(runtime)) is False

    def test_a_python_bug_fix_release_keeps_the_venv(self) -> None:
        # 3.14.7 -> 3.14.8 keeps the ABI the venv's compiled packages were
        # built for; only a new minor version needs a new environment.
        marker = bootstrap.expected_marker("rt")
        assert marker["python"] == f"{sys.version_info.major}.{sys.version_info.minor}"

    def test_a_folder_reached_through_a_junction_is_the_same_runtime(
        self, tmp_path: pathlib.Path
    ) -> None:
        # Otherwise every start made through the junction (or a subst drive)
        # would look like a moved folder and rebuild the venv.
        if sys.platform != "win32":
            pytest.skip("NTFS junctions")
        import _winapi

        real = tmp_path / "real"
        (real / "runtime").mkdir(parents=True)
        _winapi.CreateJunction(str(real), str(tmp_path / "link"))
        assert bootstrap.expected_marker(
            str(tmp_path / "link" / "runtime")
        ) == bootstrap.expected_marker(str(real / "runtime"))


class TestExitCodes:
    def test_the_launcher_knows_which_exit_needs_no_message(self) -> None:
        # YT Downloader.exe explains any other exit code itself.
        source = (pathlib.Path(bootstrap.__file__).parent / "launcher.c").read_text(
            encoding="utf-8"
        )
        assert f"#define EXIT_REPORTED {bootstrap.EXIT_REPORTED}\n" in source


class TestDefaultVenvDir:
    def test_lives_in_local_app_data(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        assert bootstrap.default_venv_dir() == str(tmp_path / "YT_Downloader" / "venv")
