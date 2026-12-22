"""Tests for updater.py — the dependency upgrade that runs before the GUI loads.

pip itself is never run here: ``FakePip`` (tests/helpers.py) plays its part on
a fake environment and index, so these tests assert on what ends up installed
rather than on command text. ``run_command`` is the one seam that talks to a
real process, and its tests use short-lived ``python -c`` children.
"""

# pyright: reportPrivateUsage=false

import base64
import errno
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Sequence
from typing import Any

import pytest

import config
import updater
from tests.helpers import (
    CONNECT_TIMEOUT,
    NO_DNS,
    FakePip,
    PipCall,
    canonical,
    pip_report,
    wheel_name,
)
from updater import CommandResult, Outcome, PackageChange, UpdateResult

# Before the fixtures in conftest.py put something else in their place.
REAL_RELEASE_FILE = updater.RELEASE_FILE
real_fetch = updater._fetch_latest_release


def versions(mapping: dict[str, str]) -> Callable[[str], str | None]:
    """An installed-version lookup over *mapping*, matching names like pip does."""
    normalised = {canonical(name): version for name, version in mapping.items()}
    return lambda name: normalised.get(canonical(name))


def run_update(
    pip: FakePip,
    progress: updater.Progress | None = None,
    cancel: threading.Event | None = None,
    state_path: str | None = None,
    now: float = 1_000_000.0,
    runner: updater.Runner | None = None,
    files: updater.PackageFiles | None = None,
    log_path: str | None = None,
) -> UpdateResult:
    """An update of *pip*'s environment. *runner* stands between the two."""
    return updater.update_dependencies(
        progress,
        cancel,
        runner=runner or pip,
        version_of=pip.version_of,
        files=files or pip,  # never this Python's: a repair removes what it finds damaged
        now=lambda: now,
        log_path=log_path,
        state_path=state_path,
    )


def _offline_from(pip: FakePip, stage: str) -> updater.Progress:
    """A progress callback that cuts *pip*'s connection when *stage* begins."""

    def progress(message: str, _skippable: bool) -> None:
        if message.startswith(stage):
            pip.offline = NO_DNS

    return progress


# ---------------------------------------------------------------------------
# Switching it on and off
# ---------------------------------------------------------------------------


class TestAutoUpdateEnabled:
    def test_on_by_default(self) -> None:
        assert updater.auto_update_enabled({}, [], {}) is True

    def test_config_switches_it_off(self) -> None:
        assert updater.auto_update_enabled({"auto_update": False}, [], {}) is False

    def test_flag_wins_over_config(self) -> None:
        assert updater.auto_update_enabled({"auto_update": True}, ["--no-update"], {}) is False

    @pytest.mark.parametrize(
        ("value", "enabled"),
        [("1", False), ("true", False), ("yes", False), ("0", True), ("", True), ("false", True)],
    )
    def test_environment_variable(self, value: str, enabled: bool) -> None:
        env = {"YT_DOWNLOADER_NO_UPDATE": value}
        assert updater.auto_update_enabled({}, [], env) is enabled


# ---------------------------------------------------------------------------
# What gets upgraded
# ---------------------------------------------------------------------------


class TestIsPrerelease:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("2026.9.16.232951.dev0", True),  # yt-dlp nightly
            ("2026.8.19", False),  # yt-dlp stable
            ("12.3.0", False),
            ("1.0a1", True),
            ("1.0b2", True),
            ("1.0rc1", True),
            ("1.0.0-beta.1", True),
            ("2.0.post1", False),  # a post-release is a final release...
            ("1.0.post1.dev2", True),  # ...but its dev release is not
            ("1.0+abc", False),  # letters in a local label mean nothing
            ("1.0+ubuntu1.dev2", False),  # ...even ones that look like a dev release
        ],
    )
    def test_classifies(self, version: str, expected: bool) -> None:
        assert updater.is_prerelease(version) is expected


class TestRuntimeRequirements:
    def test_stable_user_follows_stable_releases(self) -> None:
        # From the installed version up: see TestPinnedDependencies.
        assert updater.runtime_requirements(versions({"yt-dlp": "2026.8.19"})) == [
            "yt-dlp[default,pin]>=2026.8.19"
        ]

    def test_nightly_user_stays_on_nightly(self) -> None:
        reqs = updater.runtime_requirements(versions({"yt-dlp": "2026.4.10.235301.dev0"}))
        assert reqs == ["yt-dlp[default,pin]>=2026.4.10.235301.dev0"]

    def test_nightly_channel_for_a_final_release(self) -> None:
        # A stable release that outranked the nightlies still follows
        # nightly: .dev0 below it admits pre-releases and never goes lower.
        reqs = updater.runtime_requirements(versions({"yt-dlp": "2026.9.20"}), nightly=True)
        assert reqs == ["yt-dlp[default,pin]>=2026.9.20.dev0"]

    def test_installed_optional_package_is_kept_current(self) -> None:
        reqs = updater.runtime_requirements(versions({"yt-dlp": "2026.8.19", "pillow": "12.2.0"}))
        assert reqs == ["yt-dlp[default,pin]>=2026.8.19", "Pillow"]

    def test_installed_yt_dlp_extras_are_upgraded_through_the_extra(self) -> None:
        # Through the extra, so yt-dlp's own caps apply (curl-cffi<0.17 etc.);
        # naming curl_cffi on its own would let eager upgrade break it.
        reqs = updater.runtime_requirements(
            versions({"yt-dlp": "2026.8.19", "curl_cffi": "0.15.0", "deno": "2.7.8"})
        )
        assert reqs == ["yt-dlp[default,curl-cffi,deno,pin,pin-curl-cffi,pin-deno]>=2026.8.19"]

    def test_without_the_pins(self) -> None:
        reqs = updater.runtime_requirements(
            versions({"yt-dlp": "2026.8.19", "deno": "2.7.8"}), pinned=False
        )
        assert reqs == ["yt-dlp[default,deno]>=2026.8.19"]

    def test_a_local_build_s_label_stays_out_of_the_floor(self) -> None:
        # ">=1.0+label" is not a valid specifier: pip would reject the command.
        reqs = updater.runtime_requirements(versions({"yt-dlp": "2026.8.19+mine.1"}))
        assert reqs == ["yt-dlp[default,pin]>=2026.8.19"]

    def test_missing_yt_dlp_gets_installed(self) -> None:
        assert updater.runtime_requirements(versions({})) == ["yt-dlp[default,pin]"]


class TestCommands:
    """The contract with pip: what the two phases are allowed to do."""

    def test_check_uses_this_interpreters_pip(self) -> None:
        cmd = updater.build_check_command(["yt-dlp[default]"], "r.json")
        assert cmd[:5] == [sys.executable, "-P", "-m", "pip", "install"]

    @pytest.mark.parametrize(("flags", "planted"), [(["-P"], False), ([], True)])
    def test_dash_p_keeps_the_current_directory_out(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        flags: list[str],
        planted: bool,
    ) -> None:
        # The app is often started from a download folder. Without -P (the
        # second case), "python -m pip" runs a pip.py lying there.
        (tmp_path / "pip.py").write_text("print('planted')", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        result = updater.run_command([sys.executable, *flags, "-m", "pip", "--version"])
        assert result.ok, result.stderr
        assert ("planted" in result.stdout) is planted

    def test_check_never_installs(self) -> None:
        cmd = updater.build_check_command(["yt-dlp[default]"], "r.json")
        assert "--dry-run" in cmd
        assert cmd[cmd.index("--report") + 1] == "r.json"

    def test_check_upgrades_the_whole_tree_without_global_prereleases(self) -> None:
        cmd = updater.build_check_command(["yt-dlp[default]"], "r.json")
        assert "--upgrade" in cmd
        assert cmd[cmd.index("--upgrade-strategy") + 1] == "eager"
        assert "--pre" not in cmd

    def test_check_passes_every_requirement(self) -> None:
        cmd = updater.build_check_command(["yt-dlp[default]", "Pillow"], "r.json")
        assert cmd[-2:] == ["yt-dlp[default]", "Pillow"]

    def test_check_and_install_take_wheels_only(self) -> None:
        # Resolving a source-only release runs its build code, unattended.
        assert "--only-binary=:all:" in updater.build_check_command(["yt-dlp"], "r.json")
        assert "--only-binary=:all:" in updater.build_install_command([("yt-dlp", "1")])

    def test_download_fetches_exactly_the_checked_wheels(self) -> None:
        cmd = updater.build_download_command([("yt-dlp", "2026.8.19"), ("idna", "3.21")], "W")
        assert cmd[:5] == [sys.executable, "-P", "-m", "pip", "download"]
        assert cmd[cmd.index("--dest") + 1] == "W"
        assert "--no-deps" in cmd
        assert "--only-binary=:all:" in cmd
        assert cmd[-2:] == ["yt-dlp==2026.8.19", "idna==3.21"]

    def test_install_can_be_kept_off_the_network(self) -> None:
        cmd = updater.build_install_command([("idna", "3.21")], find_links=["A", "B"], index=False)
        assert "--no-index" in cmd
        assert [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--find-links"] == ["A", "B"]

    def test_rollback_may_reinstall_a_source_release(self) -> None:
        # The version being restored may exist only as a source release.
        cmd = updater.build_install_command([("brotli", "1.1.0")], wheels_only=False)
        assert "--only-binary=:all:" not in cmd

    def test_install_applies_exactly_the_checked_versions(self) -> None:
        cmd = updater.build_install_command([("yt-dlp", "2026.8.19"), ("certifi", "2026.7.22")])
        assert cmd[:5] == [sys.executable, "-P", "-m", "pip", "install"]
        assert cmd[-2:] == ["yt-dlp==2026.8.19", "certifi==2026.7.22"]
        assert "--no-deps" in cmd  # no second resolution between check and install


class TestParseReport:
    def test_lists_each_install(self) -> None:
        text = json.dumps(pip_report([("yt-dlp", "2026.8.19"), ("certifi", "2026.7.22")]))
        assert updater.parse_report(text) == [("yt-dlp", "2026.8.19"), ("certifi", "2026.7.22")]

    def test_nothing_to_install(self) -> None:
        assert updater.parse_report(json.dumps(pip_report([]))) == []

    @pytest.mark.parametrize(
        "text",
        ["", "{", "[]", '{"version": "1"}', '{"install": [{"metadata": {}}]}', '{"install": [1]}'],
    )
    def test_malformed_report_raises_value_error(self, text: str) -> None:
        with pytest.raises(ValueError):
            updater.parse_report(text)


# ---------------------------------------------------------------------------
# Running pip
# ---------------------------------------------------------------------------


class TestRunCommand:
    """The only code that starts a real process — exercised with real ones."""

    def test_captures_output_and_exit_code(self) -> None:
        result = updater.run_command(
            [
                sys.executable,
                "-c",
                "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)",
            ]
        )
        assert (result.returncode, result.stdout.strip(), result.stderr.strip()) == (
            3,
            "out",
            "err",
        )
        assert not result.ok

    def test_success_is_ok(self) -> None:
        assert updater.run_command([sys.executable, "-c", "pass"]).ok

    def test_decodes_output_as_utf8(self) -> None:
        # pip is told to write UTF-8; decoding with the Windows locale instead
        # turns a package summary into mojibake or a UnicodeDecodeError.
        code = "import sys; sys.stdout.buffer.write(b'\\xe2\\x9c\\x93 \\xc3\\x81')"
        assert updater.run_command([sys.executable, "-c", code]).stdout == "\u2713 \u00c1"

    def test_timeout_kills_the_process(self) -> None:
        result = updater.run_command(
            [sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.3
        )
        assert result.timed_out
        assert not result.cancelled
        assert not result.ok

    def test_cancel_kills_the_process(self) -> None:
        cancel = threading.Event()
        cancel.set()
        result = updater.run_command(
            [sys.executable, "-c", "import time; time.sleep(30)"], cancel=cancel
        )
        assert result.cancelled
        assert not result.timed_out
        assert not result.ok

    def test_child_cannot_wait_on_stdin(self) -> None:
        # Started from a terminal, pip would inherit the console and a prompt
        # (credentials, keyring) would wait on it while the splash sits there.
        # Stand in for that console with a stdin pipe that stays open and is
        # never written to — pytest's own stdin is already at EOF, which
        # would let an inherited stdin pass unnoticed.
        probe = (
            "import sys, updater\n"
            "r = updater.run_command([sys.executable, '-c', 'input()'], timeout=5)\n"
            "print(r.timed_out, r.returncode, 'EOFError' in r.stderr)\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", probe],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=pathlib.Path(updater.__file__).parent,
        ) as proc:
            proc.wait(timeout=60)  # not communicate(): that would close stdin
            assert proc.stdout is not None
            assert proc.stdout.read().split() == ["False", "1", "True"]

    def test_stop_when_ends_the_process_as_soon_as_output_matches(self) -> None:
        code = (
            "import sys, time; print('WARNING: connection broken', file=sys.stderr, flush=True);"
            " time.sleep(30)"
        )
        started = time.monotonic()
        result = updater.run_command(
            [sys.executable, "-c", code], timeout=20, stop_when=lambda line: "broken" in line
        )
        assert time.monotonic() - started < 10
        assert "connection broken" in result.stderr
        assert not result.timed_out
        assert not result.cancelled
        assert not result.ok

    def test_pip_cannot_be_redirected_by_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # PIP_TARGET / PIP_USER would install somewhere this app never imports from.
        monkeypatch.setenv("PIP_TARGET", "somewhere-else")
        monkeypatch.setenv("PIP_PREFIX", "somewhere-else")
        monkeypatch.setenv("PIP_USER", "1")
        code = (
            "import os; print(os.environ.get('PIP_TARGET'), os.environ.get('PIP_PREFIX'),"
            " os.environ.get('PIP_USER'))"
        )
        result = updater.run_command([sys.executable, "-c", code])
        assert result.stdout.split() == ["None", "None", "0"]

    def test_a_python_started_with_dash_e_passes_it_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The Windows app runs with -E so PYTHONHOME/PYTHONPATH meant for
        # another Python cannot break it; pip and the self-test are its
        # children and must not pick them up either.
        monkeypatch.setattr(updater, "_ignores_environment", lambda: True)
        monkeypatch.setenv("PYTHONHOME", "C:\\Other\\Python")
        monkeypatch.setenv("PYTHONPATH", "C:\\Other\\site-packages")
        code = (
            "import os; print(os.environ.get('PYTHONHOME'), os.environ.get('PYTHONPATH'),"
            " os.environ.get('PYTHONIOENCODING'))"
        )
        result = updater.run_command([sys.executable, "-E", "-c", code])
        assert result.stdout.split() == ["None", "None", "utf-8"]

    @pytest.mark.parametrize(("flags", "expected"), [(["-E"], "True"), ([], "False")])
    def test_knows_whether_python_ignores_the_environment(
        self, tmp_path: pathlib.Path, flags: list[str], expected: str
    ) -> None:
        code = "import updater; print(updater._ignores_environment())"
        result = subprocess.run(
            [sys.executable, *flags, "-c", code],
            cwd=pathlib.Path(updater.__file__).parent,
            env=dict(os.environ, APPDATA=str(tmp_path)),  # config.py makes its data folder
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        assert result.stdout.strip() == expected

    def test_otherwise_python_settings_are_left_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(updater, "_ignores_environment", lambda: False)
        monkeypatch.setenv("PYTHONPATH", "somewhere")
        code = "import os; print(os.environ.get('PYTHONPATH'))"
        result = updater.run_command([sys.executable, "-c", code])
        assert result.stdout.split() == ["somewhere"]

    def test_missing_program_is_a_result_not_an_exception(self, tmp_path: pathlib.Path) -> None:
        result = updater.run_command([str(tmp_path / "no-such-program")])
        assert result.returncode is None
        assert not result.ok
        assert result.stderr


# ---------------------------------------------------------------------------
# The whole update
# ---------------------------------------------------------------------------


class TestUpdateDependencies:
    def test_does_nothing_when_everything_is_current(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.8.19", "certifi": "2026.7.22"},
            latest={"yt-dlp": "2026.8.19", "certifi": "2026.7.22"},
        )
        result = run_update(pip)
        assert result.outcome is Outcome.CURRENT
        assert pip.kinds() == ["check"]

    def test_upgrades_every_outdated_package_including_dependencies(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9", "certifi": "2026.2.25", "brotli": "1.2.0"},
            latest={"yt-dlp": "2026.8.19", "certifi": "2026.7.22", "brotli": "1.2.0"},
        )
        result = run_update(pip)
        assert result.outcome is Outcome.UPDATED
        assert pip.installed == {"yt-dlp": "2026.8.19", "certifi": "2026.7.22", "brotli": "1.2.0"}
        assert result.changes == (
            PackageChange("yt-dlp", "2026.6.9", "2026.8.19"),
            PackageChange("certifi", "2026.2.25", "2026.7.22"),
        )

    def test_optional_package_is_upgraded_but_never_added(self) -> None:
        with_pillow = FakePip(
            installed={"yt-dlp": "2026.8.19", "pillow": "12.2.0"},
            latest={"yt-dlp": "2026.8.19", "pillow": "12.3.0"},
        )
        run_update(with_pillow)
        assert with_pillow.installed["pillow"] == "12.3.0"

        without = FakePip(installed={"yt-dlp": "2026.8.19"}, latest={"yt-dlp": "2026.8.19"})
        assert run_update(without).outcome is Outcome.CURRENT
        assert "pillow" not in without.installed

    def test_nightly_user_gets_the_newest_nightly_and_stable_everything_else(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.4.10.235301.dev0", "urllib3": "2.7.0"},
            latest={"yt-dlp": "2026.8.19", "urllib3": "2.8.0"},
            prereleases={"yt-dlp": "2026.9.16.232951.dev0", "urllib3": "3.0.0a1"},
        )
        run_update(pip)
        assert pip.installed == {"yt-dlp": "2026.9.16.232951.dev0", "urllib3": "2.8.0"}

    def test_stable_user_is_not_moved_to_nightly(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            prereleases={"yt-dlp": "2026.9.16.232951.dev0"},
        )
        run_update(pip)
        assert pip.installed == {"yt-dlp": "2026.8.19"}

    def test_updated_message_leads_with_yt_dlp(self) -> None:
        pip = FakePip(
            installed={"certifi": "1", "idna": "1", "yt-dlp": "1", "urllib3": "1", "requests": "1"},
            latest={"certifi": "2", "idna": "2", "yt-dlp": "2", "urllib3": "2", "requests": "2"},
        )
        result = run_update(pip)
        assert result.message == "Updated yt-dlp 2, certifi 2, idna 2 and 2 more"

    def test_source_only_release_is_never_built(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.8.19", "brotli": "1.2.0"},
            latest={"yt-dlp": "2026.8.19", "brotli": "1.2.0"},
            sdist_only={"brotli": "1.3.0"},  # its wheels are not uploaded yet
        )
        assert run_update(pip).outcome is Outcome.CURRENT
        assert pip.builds == []
        assert pip.installed["brotli"] == "1.2.0"

    def test_report_is_read_as_utf8(self) -> None:
        # pip writes the report as UTF-8 whatever the locale. Opening it with
        # Windows' default cp1252 raised UnicodeDecodeError on real metadata.
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        assert run_update(pip).outcome is Outcome.UPDATED

    # -- the check ----------------------------------------------------------

    def test_offline_is_not_reported_as_up_to_date(self) -> None:
        # Real pip exits 0 with an empty report when the index is unreachable
        # but the installed versions satisfy the requirements.
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"}, offline=NO_DNS
        )
        result = run_update(pip)
        assert result.outcome is Outcome.CHECK_FAILED
        assert "no connection" in result.message
        assert pip.installed == {"yt-dlp": "2026.6.9"}

    def test_offline_check_gives_up_at_the_first_connection_failure(self) -> None:
        # Each failed request costs seconds and pip tries every package in
        # turn: a real offline launch sat on the splash for 51 seconds.
        latest = dict.fromkeys(("yt-dlp", "brotli", "certifi", "idna"), "2")
        pip = FakePip(installed=dict.fromkeys(latest, "1"), latest=latest, offline=NO_DNS)
        result = run_update(pip)
        assert result.outcome is Outcome.CHECK_FAILED
        assert "no connection" in result.message
        assert pip.index_requests == 1

    @pytest.mark.parametrize(
        "cause",
        [
            NO_DNS,
            # Older pips: urllib3 1.x has no error of its own for this.
            "NewConnectionError('<HTTPSConnection>: Failed to establish a new connection: "
            "[Errno 11001] getaddrinfo failed')",
            "NewConnectionError('<HTTPSConnection>: Failed to establish a new connection: "
            "[Errno -3] Temporary failure in name resolution')",
            "NewConnectionError('<HTTPSConnection>: Failed to establish a new connection: "
            "[WinError 10051] A socket operation was attempted to an unreachable network')",
            CONNECT_TIMEOUT,
        ],
        ids=["dns", "dns-urllib3-1", "dns-linux", "no-network", "no-answer"],
    )
    def test_offline_start_is_not_checked_twice(self, cause: str) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"}, offline=cause
        )
        assert run_update(pip).outcome is Outcome.CHECK_FAILED
        assert pip.kinds() == ["check"]

    def test_one_dropped_connection_does_not_cost_the_update(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"}, dropped_checks=1
        )
        assert run_update(pip).outcome is Outcome.UPDATED
        assert pip.kinds()[:2] == ["check", "check"]

    def test_a_connection_that_keeps_dropping_is_given_up(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"}, dropped_checks=9
        )
        result = run_update(pip)
        assert result.outcome is Outcome.CHECK_FAILED
        assert "no connection" in result.message
        assert pip.kinds() == ["check", "check"]
        # The second attempt is the same check, not the one without the pins.
        assert pip.calls[0].cmd[-1] == pip.calls[1].cmd[-1]

    def test_connection_failures_count_even_if_pip_exits_cleanly(self) -> None:
        # The stop can lose the race with pip's own exit: after its last
        # failed request pip exits 0 with an empty report straight away.
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"}, offline=NO_DNS
        )

        def pip_outruns_the_stop(
            cmd: Sequence[str],
            timeout: float | None,
            cancel: threading.Event | None,
            _stop_when: object = None,
        ) -> CommandResult:
            return pip(cmd, timeout, cancel)

        result = run_update(pip, runner=pip_outruns_the_stop)
        assert result.outcome is Outcome.CHECK_FAILED
        assert "no connection" in result.message

    def test_check_error_is_reported(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            check_error=(
                "ERROR: Could not find a version that satisfies the requirement yt-dlp[default]\n"
                "ERROR: No matching distribution found for yt-dlp[default]"
            ),
        )
        result = run_update(pip)
        assert result.outcome is Outcome.CHECK_FAILED
        assert "Could not find a version that satisfies the requirement" in result.message
        assert pip.kinds() == ["check", "check"]  # with yt-dlp's pins, then without

    def test_other_check_errors_are_not_retried(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            check_error="ERROR: Exception: something inside pip",
        )
        assert run_update(pip).outcome is Outcome.CHECK_FAILED
        assert pip.kinds() == ["check"]

    def test_check_timeout_is_reported(self) -> None:
        pip = FakePip(installed={}, latest={"yt-dlp": "2026.8.19"}, check_times_out=True)
        result = run_update(pip)
        assert result.outcome is Outcome.CHECK_FAILED
        assert "timed out" in result.message
        assert pip.kinds() == ["check"]

    def test_skipping_the_check_changes_nothing(self) -> None:
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        cancel = threading.Event()
        cancel.set()
        result = run_update(pip, cancel=cancel)
        assert result.outcome is Outcome.SKIPPED
        assert pip.installed == {"yt-dlp": "2026.6.9"}

    def test_skip_pressed_as_the_check_finishes_is_honoured(self) -> None:
        # The splash already says "Skipping"; pip exiting 0 a moment later
        # must not start an install that can no longer be skipped.
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        cancel = threading.Event()

        def check_then_skip(
            cmd: Sequence[str],
            timeout: float | None,
            cancel_event: threading.Event | None,
            stop_when: Callable[[str], bool] | None = None,
        ) -> CommandResult:
            result = pip(cmd, timeout, cancel_event, stop_when)
            cancel.set()
            return result

        result = run_update(pip, cancel=cancel, runner=check_then_skip)
        assert result.outcome is Outcome.SKIPPED
        assert pip.kinds() == ["check"]
        assert pip.installed == {"yt-dlp": "2026.6.9"}

    # -- installing ---------------------------------------------------------

    def test_skip_is_ignored_once_pip_is_installing(self) -> None:
        # Killing pip part-way through an install can leave a package half
        # removed, so only the check and the download may be abandoned.
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        cancel = threading.Event()

        def press_skip_when_installing(_message: str, cancellable: bool) -> None:
            if not cancellable:
                cancel.set()

        result = run_update(pip, progress=press_skip_when_installing, cancel=cancel)
        assert result.outcome is Outcome.UPDATED
        assert pip.installed == {"yt-dlp": "2026.8.19"}
        assert pip.kinds() == ["check", "download", "install", "self-test"]
        assert [call.cancel for call in pip.calls] == [cancel, cancel, None, None]

    def test_install_progress_names_a_few_packages_not_all(self) -> None:
        # The splash label must not grow a line per package.
        latest = {f"pkg{i}": "2" for i in range(8)} | {"yt-dlp": "2"}
        pip = FakePip(installed=dict.fromkeys(latest, "1"), latest=latest)
        messages: list[str] = []
        run_update(pip, progress=lambda message, _skippable: messages.append(message))
        _checking, downloading, installing, _verifying = messages
        assert downloading.startswith("Downloading 9 updates: yt-dlp, ")
        assert installing.startswith("Installing 9 updates: yt-dlp, ")
        assert installing.endswith(" and 5 more\u2026")

    def test_progress_marks_what_changes_nothing_as_skippable(self) -> None:
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        seen: list[bool] = []
        run_update(pip, progress=lambda _message, cancellable: seen.append(cancellable))
        assert seen == [True, True, False, False]  # check, download, install, verify

    def test_skipping_the_download_changes_nothing(self, tmp_path: pathlib.Path) -> None:
        # Used to be out of reach: the download was part of the install, up to
        # 15 minutes on a slow connection with nothing to press.
        state = tmp_path / "state.json"
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        cancel = threading.Event()

        def press_skip_when_downloading(message: str, skippable: bool) -> None:
            if message.startswith("Downloading"):
                assert skippable
                cancel.set()

        result = run_update(
            pip, progress=press_skip_when_downloading, cancel=cancel, state_path=str(state)
        )
        assert result == UpdateResult(Outcome.SKIPPED, "Update skipped")
        assert pip.kinds() == ["check", "download"]
        assert pip.installed == {"yt-dlp": "2026.6.9"}
        assert list(tmp_path.iterdir()) == []

    def test_skip_pressed_as_the_download_finishes_is_honoured(self) -> None:
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        cancel = threading.Event()

        def download_then_skip(
            cmd: Sequence[str],
            timeout: float | None,
            cancel_event: threading.Event | None,
            stop_when: Callable[[str], bool] | None = None,
        ) -> CommandResult:
            result = pip(cmd, timeout, cancel_event, stop_when)
            if pip.kinds()[-1] == "download":
                cancel.set()
            return result

        result = run_update(pip, cancel=cancel, runner=download_then_skip)
        assert result.outcome is Outcome.SKIPPED
        assert pip.kinds() == ["check", "download"]

    def test_a_download_that_never_ends_is_given_up(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            download_times_out=True,
        )
        result = run_update(pip)
        assert result.outcome is Outcome.FAILED
        assert result.message == "Could not download the updates: timed out"
        assert pip.calls[-1].timeout == updater.DOWNLOAD_TIMEOUT
        assert pip.kinds() == ["check", "download"]
        assert pip.installed == {"yt-dlp": "2026.6.9"}

    def test_the_connection_is_lost_before_the_download(self) -> None:
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        result = run_update(pip, progress=_offline_from(pip, "Downloading"))
        assert result.outcome is Outcome.FAILED
        assert "no connection" in result.message
        assert pip.kinds() == ["check", "download"]
        assert pip.installed == {"yt-dlp": "2026.6.9"}

    def test_the_install_needs_no_connection(self) -> None:
        # The part that cannot be skipped never waits for the network.
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        assert run_update(pip, progress=_offline_from(pip, "Installing")).outcome is Outcome.UPDATED
        assert "--no-index" in pip.calls[2].cmd

    def test_failed_install_is_undone_completely(self) -> None:
        # pip picks the install order (yt-dlp comes first) and keeps what it
        # already installed when a later package fails. A new yt-dlp beside
        # the old versions of its exact pins (yt-dlp-ejs==...) can break
        # every download, so the whole set goes back.
        pip = FakePip(
            installed={"certifi": "2026.2.25", "yt-dlp": "2026.6.9"},
            latest={"certifi": "2026.7.22", "yt-dlp": "2026.8.19"},
            failing_pins={"certifi==2026.7.22"},  # e.g. a file held open by another program
        )
        result = run_update(pip)
        assert result.outcome is Outcome.FAILED
        assert "being used by another process" in result.message
        assert pip.installed == {"certifi": "2026.2.25", "yt-dlp": "2026.6.9"}
        assert result.changes == ()

    def test_undo_that_fails_reports_what_is_left_changed(self) -> None:
        pip = FakePip(
            installed={"certifi": "2026.2.25", "yt-dlp": "2026.6.9"},
            latest={"certifi": "2026.7.22", "yt-dlp": "2026.8.19"},
            failing_pins={"certifi==2026.7.22", "yt-dlp==2026.6.9"},
        )
        result = run_update(pip)
        assert result.outcome is Outcome.FAILED
        assert "partly" in result.message
        assert pip.installed == {"certifi": "2026.2.25", "yt-dlp": "2026.8.19"}
        assert result.changes == (PackageChange("yt-dlp", "2026.6.9", "2026.8.19"),)

    def test_install_that_lands_outside_this_python_is_not_reported_as_updated(
        self,
    ) -> None:
        # pip configured with target/prefix in pip.ini reports success, but
        # the app keeps importing the old versions.
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            redirect_installs=True,
        )
        result = run_update(pip)
        assert result.outcome is Outcome.FAILED
        assert "target" in result.message
        assert result.changes == ()

    def test_self_test_failure_with_a_partial_rollback(self) -> None:
        pip = FakePip(
            installed={"certifi": "2026.2.25", "yt-dlp": "2026.6.9"},
            latest={"certifi": "2026.7.22", "yt-dlp": "2026.8.19"},
            broken={("yt-dlp", "2026.8.19")},
            failing_pins={"certifi==2026.2.25"},
        )
        result = run_update(pip)
        assert result.outcome is Outcome.FAILED
        assert "partly rolled back" in result.message
        assert pip.installed == {"certifi": "2026.7.22", "yt-dlp": "2026.6.9"}
        assert result.changes == (PackageChange("certifi", "2026.2.25", "2026.7.22"),)

    def test_broken_release_is_rolled_back(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9", "certifi": "2026.2.25"},
            latest={"yt-dlp": "2026.8.19", "certifi": "2026.7.22"},
            broken={("yt-dlp", "2026.8.19")},
        )
        result = run_update(pip)
        assert result.outcome is Outcome.ROLLED_BACK
        assert pip.installed == {"yt-dlp": "2026.6.9", "certifi": "2026.2.25"}

    def test_rollback_restores_a_version_that_exists_only_as_source(self) -> None:
        # The brotli being replaced was built here from its source release;
        # wheels-only would make it impossible to put back.
        pip = FakePip(
            installed={"brotli": "1.1.0", "yt-dlp": "2026.6.9"},
            latest={"brotli": "1.2.0", "yt-dlp": "2026.8.19"},
            sdist_only={"brotli": "1.1.0"},
            broken={("yt-dlp", "2026.8.19")},
        )
        assert run_update(pip).outcome is Outcome.ROLLED_BACK
        assert pip.installed == {"brotli": "1.1.0", "yt-dlp": "2026.6.9"}

    def test_failed_rollback_is_reported_as_broken(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            broken={("yt-dlp", "2026.8.19")},
            failing_pins={"yt-dlp==2026.6.9"},
        )
        result = run_update(pip)
        assert result.outcome is Outcome.BROKEN
        assert '"yt-dlp[default,pin]==2026.6.9"' in result.message

    def test_unexpected_error_never_escapes(self) -> None:
        def exploding_runner(*_args: object, **_kwargs: object) -> CommandResult:
            raise RuntimeError("boom")

        result = updater.update_dependencies(
            runner=exploding_runner, version_of=versions({}), log_path=None
        )
        assert result.outcome is Outcome.FAILED
        assert "boom" in result.message

    # -- the log ------------------------------------------------------------

    def test_writes_what_pip_did_to_the_log(self, tmp_path: pathlib.Path) -> None:
        log = tmp_path / "update.log"
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            failing_pins={"yt-dlp==2026.8.19"},
        )
        run_update(pip, log_path=str(log))
        text = log.read_text(encoding="utf-8")
        assert "--dry-run" in text  # the check command
        assert "yt-dlp==2026.8.19" in text  # the install command
        assert "being used by another process" in text  # pip's own error output
        assert "failed" in text  # the outcome

    def test_unwritable_log_does_not_fail_the_update(self, tmp_path: pathlib.Path) -> None:
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        result = run_update(pip, log_path=str(tmp_path / "no-such-dir" / "update.log"))
        assert result.outcome is Outcome.UPDATED


class TestPinnedDependencies:
    """yt-dlp's ``pin`` extra names the exact dependency versions its team
    tested; the app follows those rather than whatever is newest."""

    def test_dependencies_follow_the_versions_yt_dlp_pins(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9", "urllib3": "2.7.0", "idna": "3.22"},
            latest={"yt-dlp": "2026.8.19", "urllib3": "2.9.0", "idna": "3.22"},
            pins={"2026.8.19": {"urllib3": "2.8.0", "idna": "3.21"}},
        )
        assert run_update(pip).outcome is Outcome.UPDATED
        assert pip.installed == {"yt-dlp": "2026.8.19", "urllib3": "2.8.0", "idna": "3.21"}

    @staticmethod
    def _pins_cannot_be_met() -> FakePip:
        """No wheel here of a version that both the installed yt-dlp and the
        newest one pin (the installed one came in without its pins)."""
        return FakePip(
            installed={"yt-dlp": "2026.8.19", "brotli": "1.1.0"},
            latest={"yt-dlp": "2026.9.20", "brotli": "1.2.0"},
            unpinnable={"2026.8.19", "2026.9.20"},
            older=("2026.6.9",),
        )

    @staticmethod
    def _new_pins_cannot_be_met() -> FakePip:
        """No wheel here of a version that the newest yt-dlp pins, only."""
        return FakePip(
            installed={"yt-dlp": "2026.8.19", "brotli": "1.1.0"},
            latest={"yt-dlp": "2026.9.20", "brotli": "1.2.0"},
            pins={"2026.8.19": {"brotli": "1.1.0"}},
            unpinnable={"2026.9.20"},
            older=("2026.6.9",),
        )

    def test_pins_that_cannot_be_met_are_dropped(self) -> None:
        pip = self._pins_cannot_be_met()
        assert run_update(pip).outcome is Outcome.UPDATED
        assert pip.installed == {"yt-dlp": "2026.9.20", "brotli": "1.2.0"}
        assert pip.kinds()[:2] == ["check", "check"]

    def test_a_release_whose_pins_cannot_be_met_is_not_passed_over(
        self, tmp_path: pathlib.Path
    ) -> None:
        # pip keeps the installed yt-dlp and reports nothing to do (exit code
        # 0, seen with real pip 26.3): it would never be updated again.
        pip = self._new_pins_cannot_be_met()
        assert run_update(pip, state_path=str(tmp_path / "s.json")).outcome is Outcome.UPDATED
        assert pip.installed == {"yt-dlp": "2026.9.20", "brotli": "1.2.0"}
        assert pip.kinds()[:4] == ["check", "ask", "check", "download"]

    def test_asks_for_a_newer_yt_dlp_once_a_day(self, tmp_path: pathlib.Path) -> None:
        # Nearly every start finds nothing to do; it must not take longer.
        state, day = str(tmp_path / "s.json"), 24 * 60 * 60.0
        pip = FakePip(installed={"yt-dlp": "2026.8.19"}, latest={"yt-dlp": "2026.8.19"})
        for now, kinds in [
            (0.0, ["check", "ask"]),
            (1.0, ["check"]),
            (day - 1, ["check"]),
            (day, ["check", "ask"]),
        ]:
            pip.calls.clear()
            assert run_update(pip, state_path=state, now=now).outcome is Outcome.CURRENT
            assert pip.kinds() == kinds

    def test_does_not_keep_asking_about_a_release_that_is_held_back(
        self, tmp_path: pathlib.Path
    ) -> None:
        state = str(tmp_path / "s.json")
        pip = self._new_pins_cannot_be_met()
        pip.broken = {("yt-dlp", "2026.9.20")}
        assert run_update(pip, state_path=state).outcome is Outcome.ROLLED_BACK
        for kinds in (["check", "ask"], ["check"]):
            pip.calls.clear()
            run_update(pip, state_path=state)
            assert pip.kinds() == kinds
        assert pip.installed["yt-dlp"] == "2026.8.19"

    def test_a_skipped_update_is_offered_again_at_the_next_start(
        self, tmp_path: pathlib.Path
    ) -> None:
        # Having asked today is no reason to call yt-dlp up to date.
        state = str(tmp_path / "s.json")
        pip = self._new_pins_cannot_be_met()
        cancel = threading.Event()

        def skip_the_download(message: str, _skippable: bool) -> None:
            if message.startswith("Downloading"):
                cancel.set()

        assert run_update(pip, skip_the_download, cancel, state).outcome is Outcome.SKIPPED
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed["yt-dlp"] == "2026.9.20"

    def test_a_skip_during_that_question_is_honoured(self, tmp_path: pathlib.Path) -> None:
        pip = self._new_pins_cannot_be_met()
        cancel = threading.Event()

        def skip_while_asking(
            cmd: Sequence[str],
            timeout: float | None,
            cancel_event: threading.Event | None,
            stop_when: Callable[[str], bool] | None = None,
        ) -> CommandResult:
            if "--no-deps" in cmd:
                cancel.set()
            return pip(cmd, timeout, cancel_event, stop_when)

        result = run_update(
            pip, cancel=cancel, state_path=str(tmp_path / "s.json"), runner=skip_while_asking
        )
        assert result.outcome is Outcome.SKIPPED
        assert pip.kinds() == ["check", "ask"]

    def test_pip_would_otherwise_pick_an_older_yt_dlp(self, tmp_path: pathlib.Path) -> None:
        # The control for the test above, seen with real pip 26.3 too: without
        # the floor, an old release whose pins can be met wins.
        report = tmp_path / "r.json"
        pip = self._pins_cannot_be_met()
        assert pip(updater.build_check_command(["yt-dlp[default,pin]"], str(report))).ok
        assert ("yt-dlp", "2026.6.9") in updater.parse_report(report.read_text(encoding="utf-8"))

    def test_skip_is_not_answered_with_another_check(self) -> None:
        pip = self._pins_cannot_be_met()
        cancel = threading.Event()

        def skip_as_the_check_fails(
            cmd: Sequence[str],
            timeout: float | None,
            cancel_event: threading.Event | None,
            stop_when: Callable[[str], bool] | None = None,
        ) -> CommandResult:
            result = pip(cmd, timeout, cancel_event, stop_when)
            cancel.set()
            return result

        result = run_update(pip, cancel=cancel, runner=skip_as_the_check_fails)
        assert result.outcome is Outcome.SKIPPED
        assert pip.kinds() == ["check"]


class TestNightlyChannel:
    def test_survives_a_stable_release_that_outranks_the_nightlies(
        self, tmp_path: pathlib.Path
    ) -> None:
        # pip takes the highest allowed version, so a stable release made
        # after the last nightly gets installed. The next nightly must still
        # be picked up afterwards.
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.9.16.232951.dev0"},
            latest={"yt-dlp": "2026.9.20"},
            prereleases={"yt-dlp": "2026.9.16.232951.dev0"},
        )
        run_update(pip, state_path=state)
        assert pip.installed["yt-dlp"] == "2026.9.20"
        pip.prereleases["yt-dlp"] = "2026.9.21.232951.dev0"  # the next night's build
        run_update(pip, state_path=state)
        assert pip.installed["yt-dlp"] == "2026.9.21.232951.dev0"

    def test_survives_a_damaged_yt_dlp_that_cannot_go_back(self, tmp_path: pathlib.Path) -> None:
        # Its metadata is gone, and the index no longer has the old nightly:
        # nothing installed says any more which channel this is.
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.9.16.232951.dev0"},
            latest={"yt-dlp": "2026.9.20"},
            prereleases={"yt-dlp": "2026.9.25.232951.dev0"},
        )
        _cut_off(pip, state, damaged="yt-dlp")
        pip.failing_pins = {"yt-dlp==2026.9.16.232951.dev0"}
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed["yt-dlp"] == "2026.9.25.232951.dev0"

    @pytest.mark.parametrize("offline", [False, True])
    def test_survives_an_interrupted_move_to_a_stable_release(
        self, tmp_path: pathlib.Path, offline: bool
    ) -> None:
        # Complete, but cut off before the holdover was noted down.
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.9.16.232951.dev0"},
            latest={"yt-dlp": "2026.9.20"},
            prereleases={"yt-dlp": "2026.9.16.232951.dev0"},
        )
        _cut_off(pip, state)
        if offline:
            pip.offline = NO_DNS
            assert run_update(pip, state_path=state).outcome is Outcome.CHECK_FAILED
            pip.offline = ""
        pip.prereleases["yt-dlp"] = "2026.9.21.232951.dev0"
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed["yt-dlp"] == "2026.9.21.232951.dev0"

    def test_installing_stable_by_hand_leaves_the_nightly_channel(
        self, tmp_path: pathlib.Path
    ) -> None:
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.9.16.232951.dev0"},
            latest={"yt-dlp": "2026.9.20"},
            prereleases={"yt-dlp": "2026.9.16.232951.dev0"},
        )
        run_update(pip, state_path=state)
        pip.installed["yt-dlp"] = "2026.9.22"  # the user's own pip install
        pip.latest["yt-dlp"] = "2026.9.22"
        pip.prereleases["yt-dlp"] = "2026.9.23.232951.dev0"
        run_update(pip, state_path=state)
        assert pip.installed["yt-dlp"] == "2026.9.22"
        pip.prereleases["yt-dlp"] = "2026.9.24.232951.dev0"
        run_update(pip, state_path=state)  # and it stays on stable afterwards
        assert pip.installed["yt-dlp"] == "2026.9.22"

    def test_unreadable_state_is_ignored(self, tmp_path: pathlib.Path) -> None:
        state = tmp_path / "state.json"
        state.write_text("{corrupt", encoding="utf-8")
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        assert run_update(pip, state_path=str(state)).outcome is Outcome.UPDATED


class TestBrokenUpdateIsNotRetried:
    """A release that fails its self-test would otherwise cost an install,
    a rollback and two self-tests on every start until the next release."""

    @staticmethod
    def _broken_once(state: str) -> FakePip:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            broken={("yt-dlp", "2026.8.19")},
        )
        assert run_update(pip, state_path=state).outcome is Outcome.ROLLED_BACK
        pip.calls.clear()
        return pip

    def test_the_same_update_is_held_back(self, tmp_path: pathlib.Path) -> None:
        pip = self._broken_once(str(tmp_path / "state.json"))
        for kinds in (["check", "check"], ["check"], ["check"]):
            # The second check, for the other packages, is not worth its time
            # again until pip offers something else.
            pip.calls.clear()
            result = run_update(pip, state_path=str(tmp_path / "state.json"))
            assert result.outcome is Outcome.HELD_BACK
            assert "yt-dlp 2026.8.19" in result.message
            assert pip.kinds() == kinds
            assert pip.installed == {"yt-dlp": "2026.6.9"}

    def test_a_newer_release_is_tried(self, tmp_path: pathlib.Path) -> None:
        pip = self._broken_once(str(tmp_path / "state.json"))
        pip.latest["yt-dlp"] = "2026.8.20"  # the fix
        result = run_update(pip, state_path=str(tmp_path / "state.json"))
        assert result.outcome is Outcome.UPDATED
        assert pip.installed == {"yt-dlp": "2026.8.20"}

    def test_a_new_version_of_the_app_tries_it_again(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # What failed may have been an option of the app that it no longer passes.
        state = str(tmp_path / "state.json")
        pip = self._broken_once(state)
        pip.broken.clear()
        monkeypatch.setattr(updater, "__version__", "99.0")
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED

    def test_a_record_without_the_app_s_version_does_not_count(
        self, tmp_path: pathlib.Path
    ) -> None:
        # A plain list, as it was written before the version was recorded. The
        # self-test of that time gave a slow PC two minutes, and no second try.
        state = tmp_path / "state.json"
        state.write_text('{"held_back": [["yt-dlp", "2026.8.19"]]}', encoding="utf-8")
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        assert run_update(pip, state_path=str(state)).outcome is Outcome.UPDATED

    @staticmethod
    def _held_with_other_updates(state: str) -> FakePip:
        """yt-dlp 2026.8.19 failed together with idna 3.21; since then there is
        a new Pillow as well."""
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9", "idna": "3.20", "pillow": "12.0.0"},
            latest={"yt-dlp": "2026.8.19", "idna": "3.22", "pillow": "12.0.0"},
            pins={"2026.6.9": {"idna": "3.20"}, "2026.8.19": {"idna": "3.21"}},
            broken={("yt-dlp", "2026.8.19")},
        )
        assert run_update(pip, state_path=state).outcome is Outcome.ROLLED_BACK
        pip.latest["pillow"] = "12.3.0"
        pip.calls.clear()
        return pip

    def test_an_unrelated_release_does_not_bring_it_back(self, tmp_path: pathlib.Path) -> None:
        state = str(tmp_path / "state.json")
        pip = self._held_with_other_updates(state)
        result = run_update(pip, state_path=state)
        assert result.outcome is Outcome.UPDATED
        assert result.message == "Updated pillow 12.3.0"
        # The rest stays as the yt-dlp that stays wants it.
        assert pip.installed == {"yt-dlp": "2026.6.9", "idna": "3.20", "pillow": "12.3.0"}
        assert run_update(pip, state_path=state).outcome is Outcome.HELD_BACK
        pip.latest["yt-dlp"] = "2026.8.20"  # the fix
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed["yt-dlp"] == "2026.8.20"

    def test_a_release_that_was_only_partly_undone_is_held_back_too(
        self, tmp_path: pathlib.Path
    ) -> None:
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"certifi": "2026.2.25", "yt-dlp": "2026.6.9"},
            latest={"certifi": "2026.7.22", "yt-dlp": "2026.8.19"},
            broken={("yt-dlp", "2026.8.19")},
            failing_pins={"certifi==2026.2.25"},
        )
        assert run_update(pip, state_path=state).outcome is Outcome.FAILED
        assert run_update(pip, state_path=state).outcome is Outcome.HELD_BACK
        assert pip.installed == {"certifi": "2026.7.22", "yt-dlp": "2026.6.9"}

    def test_neither_does_another_bad_release_beside_it(self, tmp_path: pathlib.Path) -> None:
        state = str(tmp_path / "state.json")
        pip = self._held_with_other_updates(state)
        pip.broken.add(("pillow", "12.3.0"))
        assert run_update(pip, state_path=state).outcome is Outcome.ROLLED_BACK
        for _start in range(2):  # now both are held back
            assert run_update(pip, state_path=state).outcome is Outcome.HELD_BACK
        assert pip.installed == {"yt-dlp": "2026.6.9", "idna": "3.20", "pillow": "12.0.0"}

    def test_a_failed_install_is_retried(self, tmp_path: pathlib.Path) -> None:
        # Unlike a broken release, a locked file is usually gone next time.
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            failing_pins={"yt-dlp==2026.8.19"},
        )
        assert run_update(pip, state_path=state).outcome is Outcome.FAILED
        pip.failing_pins.clear()
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED


class PowerCutError(BaseException):
    """Ends the update where it is: nothing after it runs, as in a power cut."""


def _cut_off(pip: FakePip, state: str, damaged: str = "") -> None:
    """An update that pip had carried out, except for the files of *damaged*,
    when the power went: nothing after it ran."""

    def runner(
        cmd: Sequence[str],
        timeout: float | None,
        cancel: threading.Event | None,
        stop_when: Callable[[str], bool] | None = None,
    ) -> CommandResult:
        result = pip(cmd, timeout, cancel, stop_when)
        if pip.kinds()[-1] == "install":
            raise PowerCutError
        return result

    with pytest.raises(PowerCutError):
        run_update(pip, state_path=state, runner=runner)
    pip.damaged = {damaged} if damaged else set()
    pip.calls.clear()


def _write_package(site: pathlib.Path, name: str, version: str) -> pathlib.Path:
    """*name* in the site-packages folder *site*, as pip leaves it. Returns its
    script, the last file pip writes."""
    info = f"{name}-{version}.dist-info"
    files = {
        f"{name}/__init__.py": b"x = 1\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\n".encode(),
        f"{info}/INSTALLER": b"pip\n",
        f"../../Scripts/{name}.exe": b"MZ" * 50,
    }
    lines = []
    for path, content in files.items():
        target = site / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest())
        lines.append(f"{path},sha256={digest.rstrip(b'=').decode()},{len(content)}")
    # Neither has a hash; compiled files may go at any time.
    lines += [f"{info}/RECORD,,", f"{name}/__pycache__/x.pyc,,"]
    (site / info / "RECORD").write_text("\n".join(lines) + "\n")
    return site / f"../../Scripts/{name}.exe"


def _hold_open(monkeypatch: pytest.MonkeyPatch, held: pathlib.Path) -> None:
    """Another program has *held* open and lets nobody else read it."""

    def open_unless_held(path: Any, *args: Any, **kwargs: Any) -> Any:
        if os.path.realpath(path) == os.path.realpath(held):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return open(path, *args, **kwargs)

    monkeypatch.setattr(updater, "open", open_unless_held, raising=False)


class _CertifiOnDisk:
    """The files of a FakePip environment, except that certifi's are real."""

    def __init__(self, pip: FakePip, site: pathlib.Path) -> None:
        self._pip = pip
        self._site = site
        self._disk = updater.InstalledFiles(str(site))

    def intact(self, name: str) -> bool:
        return (self._disk if name == "certifi" else self._pip).intact(name)

    def forget(self, name: str) -> None:
        had_metadata = any(self._site.glob(f"{name}-*.dist-info"))
        self._disk.forget(name)
        if name != "certifi" or had_metadata:
            self._pip.forget(name)


class TestAHealthyPackageThatPipCannotReplace:
    """pip fails, and puts the package back itself. Nothing is broken then."""

    @staticmethod
    def _blocked() -> FakePip:
        return FakePip(
            installed={"certifi": "2026.2.25", "yt-dlp": "2026.6.9"},
            latest={"certifi": "2026.7.22", "yt-dlp": "2026.8.19"},
            failing_pins={"certifi==2026.7.22", "certifi==2026.2.25"},
        )

    @pytest.mark.parametrize("where", ["held open", "outside the environment"])
    def test_is_neither_repaired_nor_held_against_yt_dlp(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, where: str
    ) -> None:
        # The same program that keeps pip from replacing a file may keep the
        # updater from reading it; and with --system-site-packages the package
        # may be one that has no files in this environment.
        site = tmp_path / "Lib" / "site-packages"
        site.mkdir(parents=True)
        if where == "held open":
            _hold_open(monkeypatch, _write_package(site, "certifi", "2026.2.25"))
        state, pip = str(tmp_path / "state.json"), self._blocked()
        files = _CertifiOnDisk(pip, site)
        for _start in range(2):
            result = run_update(pip, state_path=state, files=files)
            assert result.outcome is Outcome.FAILED
            assert "being used by another process" in result.message
            assert pip.installed == {"certifi": "2026.2.25", "yt-dlp": "2026.6.9"}
            assert updater.read_state(state) == {}
        pip.failing_pins.clear()
        assert run_update(pip, state_path=state, files=files).outcome is Outcome.UPDATED
        assert pip.installed == pip.latest

    def test_a_broken_install_that_was_never_tested_is_tried_again(
        self, tmp_path: pathlib.Path
    ) -> None:
        # pip was stopped half-way through certifi, which then would not go
        # back either. That says nothing about the new yt-dlp.
        state, pip = str(tmp_path / "state.json"), self._blocked()

        def damaging(
            cmd: Sequence[str],
            timeout: float | None,
            cancel: threading.Event | None,
            stop_when: Callable[[str], bool] | None = None,
        ) -> CommandResult:
            result = pip(cmd, timeout, cancel, stop_when)
            if pip.kinds()[-1] == "install":
                pip.damaged.add("certifi")
            return result

        assert run_update(pip, state_path=state, runner=damaging).outcome is Outcome.BROKEN
        pip.failing_pins.clear()
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed == pip.latest


class TestInterruptedInstall:
    def test_is_on_record_only_while_it_runs(self, tmp_path: pathlib.Path) -> None:
        state = tmp_path / "state.json"
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        recorded: dict[str, bool] = {}

        def progress(message: str, _skippable: bool) -> None:
            recorded[message.split()[0]] = bool(updater.read_state(str(state)).get("installing"))

        assert run_update(pip, progress, state_path=str(state)).outcome is Outcome.UPDATED
        assert recorded == {
            "Checking": False,
            "Downloading": False,
            "Installing": True,
            "Verifying": True,
        }
        assert updater.read_state(str(state)) == {}

    def test_that_did_no_harm_is_forgotten(self, tmp_path: pathlib.Path) -> None:
        state = str(tmp_path / "state.json")
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        _cut_off(pip, state)
        assert run_update(pip, state_path=state).outcome is Outcome.CURRENT
        assert pip.kinds() == ["self-test", "check", "ask"]
        pip.calls.clear()
        run_update(pip, state_path=state)
        assert pip.kinds() == ["check"]

    @pytest.mark.parametrize("damaged", ["yt-dlp", "deno", "pillow"])
    def test_files_that_never_arrived_are_noticed(
        self, tmp_path: pathlib.Path, damaged: str
    ) -> None:
        # pip writes a package's metadata first and its scripts (deno.exe) last:
        # to pip and to the self-test, all but yt-dlp itself looks fine.
        state = str(tmp_path / "state.json")
        old = {"yt-dlp": "2026.6.9", "deno": "2.9.8", "pillow": "12.2.0"}
        new = {"yt-dlp": "2026.8.19", "deno": "2.9.9", "pillow": "12.3.0"}
        pip = FakePip(installed=dict(old), latest=new)
        _cut_off(pip, state, damaged=damaged)
        # Back to the versions before it, and from there up again.
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed == new
        assert pip.damaged == set()

    def test_a_package_damaged_at_the_version_it_goes_back_to(self, tmp_path: pathlib.Path) -> None:
        # Cut while pip was removing the old one. To pip that is "already
        # satisfied", so it has to forget the package first.
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.8.19", "deno": "2.9.8"},
            latest={"yt-dlp": "2026.8.19", "deno": "2.9.9"},
        )
        _cut_off(pip, state, damaged="deno")
        pip.installed["deno"] = pip.latest["deno"] = "2.9.8"
        assert run_update(pip, state_path=state).outcome is Outcome.CURRENT
        assert pip.installed["deno"] == "2.9.8"
        assert pip.damaged == set()

    @pytest.mark.parametrize("lost", ["yt-dlp", "deno", "pillow"])
    def test_a_package_that_is_gone_altogether_is_noticed(
        self, tmp_path: pathlib.Path, lost: str
    ) -> None:
        # Cut between removing the old version and writing the new one. Without
        # its metadata an optional package would never be asked for again.
        state = str(tmp_path / "state.json")
        new = {"yt-dlp": "2026.8.19", "deno": "2.9.9", "pillow": "12.3.0"}
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9", "deno": "2.9.8", "pillow": "12.2.0"}, latest=new
        )
        _cut_off(pip, state)
        pip.forget(lost)
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed == new

    def test_half_the_packages_are_not_left_as_they_are(self, tmp_path: pathlib.Path) -> None:
        # A new yt-dlp beside the old version of its exact pin passes the
        # self-test. Offline, the old set comes back from the kept wheels.
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "1", "yt-dlp-ejs": "0.7.0"},
            latest={"yt-dlp": "2026.6.9", "yt-dlp-ejs": "0.8.0"},
        )
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        pip.latest = {"yt-dlp": "2026.8.19", "yt-dlp-ejs": "0.9.0"}
        _cut_off(pip, state)
        pip.installed["yt-dlp-ejs"] = "0.8.0"
        pip.offline = NO_DNS
        assert run_update(pip, state_path=state).outcome is Outcome.CHECK_FAILED
        assert pip.installed == {"yt-dlp": "2026.6.9", "yt-dlp-ejs": "0.8.0"}

    def test_versions_the_user_has_installed_since_are_kept(self, tmp_path: pathlib.Path) -> None:
        state = str(tmp_path / "state.json")
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        _cut_off(pip, state)
        pip.installed["yt-dlp"] = pip.latest["yt-dlp"] = "2026.9.20"  # their own pip install
        assert run_update(pip, state_path=state).outcome is Outcome.CURRENT
        assert pip.installed == {"yt-dlp": "2026.9.20"}

    @pytest.mark.parametrize(
        "record", [[["yt-dlp", "2026.8.19"]], "x", 1, [1], {}, {"new": 1, "old": {}}]
    )
    def test_a_record_without_the_old_versions(self, tmp_path: pathlib.Path, record: Any) -> None:
        # The list is what the first version of this wrote.
        state = tmp_path / "state.json"
        state.write_text(json.dumps({"installing": record}), encoding="utf-8")
        pip = FakePip(installed={"yt-dlp": "2026.8.19"}, latest={"yt-dlp": "2026.8.19"})
        assert run_update(pip, state_path=str(state)).outcome is Outcome.CURRENT
        assert "installing" not in updater.read_state(str(state))

    def test_an_error_during_the_install_counts_as_one(self, tmp_path: pathlib.Path) -> None:
        # The update never raises, but then nobody knows what is installed.
        state = tmp_path / "state.json"
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})

        def fail_at_the_install(message: str, _skippable: bool) -> None:
            if message.startswith("Installing"):
                raise RuntimeError("boom")

        assert run_update(pip, fail_at_the_install, state_path=str(state)).outcome is Outcome.FAILED
        assert "installing" in updater.read_state(str(state))


class TestTheWayOutOfABrokenUpdate:
    """Every start after a BROKEN one tries to put things right. The user of a
    source install has no setup to fall back on, unlike the Windows app's
    (tests/test_bootstrap.py)."""

    @staticmethod
    def _bad_release() -> FakePip:
        return FakePip(
            installed={"yt-dlp": "2026.6.9", "idna": "3.20"},
            latest={"yt-dlp": "2026.8.19", "idna": "3.21"},
            pins={"2026.6.9": {"idna": "3.20"}},
            broken={("yt-dlp", "2026.8.19")},
        )

    def _could_not_be_undone(self, state: str) -> FakePip:
        """The rollback needed the network, and that was gone."""
        pip = self._bad_release()
        result = run_update(pip, _offline_from(pip, "Installing"), state_path=state)
        assert result.outcome is Outcome.BROKEN
        assert pip.installed == {"yt-dlp": "2026.8.19", "idna": "3.21"}
        return pip

    def _was_interrupted(self, state: str) -> FakePip:
        pip = self._bad_release()
        _cut_off(pip, state)
        pip.offline = NO_DNS
        return pip

    @pytest.mark.parametrize("how", ["_could_not_be_undone", "_was_interrupted"])
    def test_goes_back_as_soon_as_it_can(self, tmp_path: pathlib.Path, how: str) -> None:
        state = str(tmp_path / "state.json")
        pip: FakePip = getattr(self, how)(state)
        for _start in range(2):  # still offline
            result = run_update(pip, state_path=state)
            assert result.outcome is Outcome.BROKEN  # never "up to date"
        pip.offline = ""
        outcomes = [run_update(pip, state_path=state).outcome for _start in range(2)]
        # Interrupted, nobody knew yet that the release itself is bad.
        first = Outcome.HELD_BACK if how == "_could_not_be_undone" else Outcome.ROLLED_BACK
        assert outcomes == [first, Outcome.HELD_BACK]
        assert pip.installed == {"yt-dlp": "2026.6.9", "idna": "3.20"}
        assert "installing" not in updater.read_state(state)

    @pytest.mark.parametrize("how", ["_could_not_be_undone", "_was_interrupted"])
    def test_a_newer_release_repairs_it(self, tmp_path: pathlib.Path, how: str) -> None:
        # The old version is gone from the index, as old nightlies are.
        state = str(tmp_path / "state.json")
        pip: FakePip = getattr(self, how)(state)
        pip.offline, pip.failing_pins = "", {"yt-dlp==2026.6.9"}
        for _start in range(2):  # nothing newer yet
            assert run_update(pip, state_path=state).outcome is Outcome.BROKEN
        pip.latest["yt-dlp"] = "2026.8.20"
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed["yt-dlp"] == "2026.8.20"
        assert "installing" not in updater.read_state(state)
        assert run_update(pip, state_path=state).outcome is Outcome.CURRENT

    def test_a_newer_release_that_fails_too_does_not_replace_the_way_back(
        self, tmp_path: pathlib.Path
    ) -> None:
        state = str(tmp_path / "state.json")
        pip = self._could_not_be_undone(state)
        pip.offline, pip.failing_pins = "", {"yt-dlp==2026.6.9"}
        pip.latest["yt-dlp"] = "2026.8.20"
        pip.broken.add(("yt-dlp", "2026.8.20"))
        assert run_update(pip, state_path=state).outcome is Outcome.BROKEN
        pip.failing_pins.clear()
        assert run_update(pip, state_path=state).outcome is Outcome.HELD_BACK
        # Not to the 2026.8.19 that was installed when 2026.8.20 came.
        assert pip.installed == {"yt-dlp": "2026.6.9", "idna": "3.20"}

    def test_skipping_the_check_does_not_hide_it(self, tmp_path: pathlib.Path) -> None:
        state = str(tmp_path / "state.json")
        pip = self._could_not_be_undone(state)
        cancel = threading.Event()
        cancel.set()
        assert run_update(pip, cancel=cancel, state_path=state).outcome is Outcome.BROKEN

    def test_a_damaged_extra_that_cannot_be_fixed_is_not_called_up_to_date(
        self, tmp_path: pathlib.Path
    ) -> None:
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.8.19", "deno": "2.9.8"},
            latest={"yt-dlp": "2026.8.19", "deno": "2.9.9"},
        )
        _cut_off(pip, state, damaged="deno")
        pip.offline = NO_DNS
        assert run_update(pip, state_path=state).outcome is Outcome.BROKEN
        pip.offline = ""
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed == pip.latest
        assert pip.damaged == set()

    def test_a_lost_extra_whose_old_version_is_gone_is_still_asked_for(
        self, tmp_path: pathlib.Path
    ) -> None:
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.8.19", "deno": "2.9.8"},
            latest={"yt-dlp": "2026.8.19", "deno": "2.9.9"},
        )
        _cut_off(pip, state, damaged="deno")
        pip.failing_pins = {"deno==2.9.8"}
        assert run_update(pip, state_path=state).outcome is Outcome.UPDATED
        assert pip.installed == pip.latest

    @pytest.mark.parametrize("how", ["_could_not_be_undone", "_was_interrupted"])
    def test_the_advice_goes_back_to_the_version_that_worked(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, how: str
    ) -> None:
        # "pip install -U" would do nothing: the bad release is the newest.
        # And "python" may well be another Python than the app's.
        folder = tmp_path / "my env" / "Scripts"
        monkeypatch.setattr(sys, "executable", str(folder / "pythonw.exe"))
        state = str(tmp_path / "state.json")
        pip: FakePip = getattr(self, how)(state)
        message = run_update(pip, state_path=state).message
        assert message.endswith(
            f'un: "{folder / "python.exe"}" -m pip install --force-reinstall'
            ' "yt-dlp[default,pin]==2026.6.9"'
        )

    @pytest.mark.parametrize(
        ("platform", "python", "start"),
        [
            # PowerShell takes a quoted program for a piece of text.
            ("win32", "C:\\env\\python.exe", "In Command Prompt, run: C:\\env\\python.exe -m"),
            ("win32", "C:\\my env\\p.exe", 'In Command Prompt, run: "C:\\my env\\p.exe" -m'),
            ("win32", "C:\\R&D\\p.exe", 'In Command Prompt, run: "C:\\R&D\\p.exe" -m'),
            ("win32", "C:\\apps(x86)\\p.exe", 'In Command Prompt, run: "C:\\apps(x86)\\p.exe" -m'),
            ("linux", "/home/me/.venv/bin/python", "Run: /home/me/.venv/bin/python -m"),
            ("linux", "/home/me/my env/python", 'Run: "/home/me/my env/python" -m'),
        ],
    )
    def test_the_advice_can_be_pasted(
        self, monkeypatch: pytest.MonkeyPatch, platform: str, python: str, start: str
    ) -> None:
        here = types.SimpleNamespace(platform=platform, executable=python)
        monkeypatch.setattr(updater, "sys", here)
        assert updater.repair_advice().startswith(start)
        assert updater.repair_advice().endswith('--force-reinstall "yt-dlp[default,pin]"')

    def test_the_advice_covers_the_optional_packages(self, tmp_path: pathlib.Path) -> None:
        state = str(tmp_path / "state.json")
        pip = FakePip(
            installed={"yt-dlp": "2026.8.19", "deno": "2.9.8", "pillow": "12.2.0"},
            latest={"yt-dlp": "2026.8.19", "deno": "2.9.9", "pillow": "12.3.0"},
        )
        _cut_off(pip, state, damaged="deno")
        pip.offline = NO_DNS
        assert run_update(pip, state_path=state).message.endswith(
            '"yt-dlp[default,deno,pin,pin-deno]==2026.8.19" Pillow'
        )


class TestInstalledFiles:
    """What pip recorded of a package, compared with what is on the disk."""

    @pytest.fixture
    def site(self, tmp_path: pathlib.Path) -> pathlib.Path:
        """site-packages with a complete "Some.Tool" 2.0."""
        site = tmp_path / "Lib" / "site-packages"
        _write_package(site, "some_tool", "2.0")
        (site / "some_tool_extras-1.0.dist-info").mkdir()  # another package
        return site

    def test_a_complete_package(self, site: pathlib.Path) -> None:
        files = updater.InstalledFiles(str(site))
        assert files.intact("some-tool") is True
        assert files.intact("Some_Tool") is True

    def test_real_packages_are_complete(self) -> None:
        # Of this Python, by default. (yt-dlp has 2000 files; these do as well.)
        assert updater.InstalledFiles().intact("yt-dlp-ejs") is True

    def test_a_package_outside_this_environment(self, site: pathlib.Path) -> None:
        # Seen through --system-site-packages: not pip's to repair from here.
        assert updater.InstalledFiles(str(site)).intact("numpy") is True

    @pytest.mark.parametrize("held", ["some_tool.exe", "RECORD"])
    def test_a_file_that_cannot_be_read_is_no_damage(
        self, site: pathlib.Path, monkeypatch: pytest.MonkeyPatch, held: str
    ) -> None:
        [path] = site.parent.parent.rglob(held)
        _hold_open(monkeypatch, path)
        files = updater.InstalledFiles(str(site))
        assert files.intact("some-tool") is True
        if held != "RECORD":  # and it does not hide what is
            (site / "some_tool" / "__init__.py").unlink()
            assert files.intact("some-tool") is False

    @pytest.mark.parametrize(
        "damage",
        ["missing", "cut short", "zeroed", "no record", "record zeroed", "record empty", "twice"],
    )
    def test_a_package_that_is_not(self, site: pathlib.Path, damage: str) -> None:
        exe = site / "../../Scripts/some_tool.exe"
        info = site / "some_tool-2.0.dist-info"
        record = info / "RECORD"
        if damage == "missing":
            exe.unlink()
        elif damage == "cut short":
            exe.write_bytes(b"MZ")
        elif damage == "zeroed":  # the right size: what a power cut leaves on NTFS
            exe.write_bytes(bytes(100))
        elif damage == "no record":
            record.unlink()
        elif damage == "record zeroed":
            record.write_bytes(bytes(record.stat().st_size))
        elif damage == "record empty":
            record.write_bytes(b"")
        else:  # pip, reinstalling a package whose record it could not read
            shutil.copytree(info, site / "some_tool-1.0.dist-info")
        files = updater.InstalledFiles(str(site))
        assert files.intact("some-tool") is False
        # Forgotten, pip installs it afresh, over whatever is there.
        files.forget("some-tool")
        assert sorted(path.name for path in site.iterdir()) == [
            "some_tool",
            "some_tool_extras-1.0.dist-info",
        ]

    def test_an_environment_that_cannot_be_read(self, tmp_path: pathlib.Path) -> None:
        files = updater.InstalledFiles(str(tmp_path / "missing"))
        assert files.intact("some-tool") is False
        files.forget("some-tool")


class TestRollbackWithoutTheNetwork:
    """The connection that brought a bad update may be gone when it has to be
    undone, and then the app would be left broken."""

    @staticmethod
    def _bad_update_then_offline(pip: FakePip, state: pathlib.Path) -> UpdateResult:
        pip.calls.clear()
        return run_update(pip, _offline_from(pip, "Installing"), state_path=str(state))

    def test_uses_the_wheels_of_the_last_update(self, tmp_path: pathlib.Path) -> None:
        state = tmp_path / "state.json"
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9", "yt-dlp-ejs": "0.8.0"},
            latest={"yt-dlp": "2026.8.19", "yt-dlp-ejs": "0.9.0"},
            broken={("yt-dlp", "2026.9.20")},
        )
        assert run_update(pip, state_path=str(state)).outcome is Outcome.UPDATED
        pip.latest = {"yt-dlp": "2026.9.20", "yt-dlp-ejs": "0.9.1"}
        assert self._bad_update_then_offline(pip, state).outcome is Outcome.ROLLED_BACK
        assert pip.installed == {"yt-dlp": "2026.8.19", "yt-dlp-ejs": "0.9.0"}
        assert pip.kinds().count("install") == 2  # no attempt over the network

    def test_uses_the_wheels_bundled_with_the_windows_app(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bundled = tmp_path / "wheels"
        bundled.mkdir()
        (bundled / wheel_name("yt-dlp", "2026.6.9")).write_bytes(b"PK")
        monkeypatch.setenv(updater.BUNDLED_WHEELS_ENV, str(bundled))
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            broken={("yt-dlp", "2026.8.19")},
        )
        result = self._bad_update_then_offline(pip, tmp_path / "venv" / "state.json")
        assert result.outcome is Outcome.ROLLED_BACK
        assert pip.installed == {"yt-dlp": "2026.6.9"}

    def test_without_any_local_wheel_it_fails(self, tmp_path: pathlib.Path) -> None:
        # The control for the two above.
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            broken={("yt-dlp", "2026.8.19")},
        )
        result = self._bad_update_then_offline(pip, tmp_path / "state.json")
        assert result.outcome is Outcome.BROKEN

    def test_falls_back_to_the_index(self, tmp_path: pathlib.Path) -> None:
        # certifi has no kept wheel: it was never updated by the app.
        state = tmp_path / "state.json"
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9", "certifi": "2026.2.25"},
            latest={"yt-dlp": "2026.8.19", "certifi": "2026.2.25"},
            broken={("yt-dlp", "2026.9.20")},
        )
        assert run_update(pip, state_path=str(state)).outcome is Outcome.UPDATED
        pip.latest = {"yt-dlp": "2026.9.20", "certifi": "2026.7.22"}
        pip.calls.clear()
        assert run_update(pip, state_path=str(state)).outcome is Outcome.ROLLED_BACK
        assert pip.installed == {"yt-dlp": "2026.8.19", "certifi": "2026.2.25"}
        _new, offline, online = [call.cmd for call in pip.calls if call.kind == "install"]
        assert "--no-index" in offline
        assert "--no-index" not in online

    def test_keeps_one_wheel_per_package(self, tmp_path: pathlib.Path) -> None:
        # In the environment, beside the state file; the versions now installed.
        state = tmp_path / "state.json"
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9", "yt-dlp-ejs": "0.8.0"},
            latest={"yt-dlp": "2026.8.19", "yt-dlp-ejs": "0.9.0"},
        )
        run_update(pip, state_path=str(state))
        pip.latest["yt-dlp"] = "2026.9.20"
        run_update(pip, state_path=str(state))
        assert sorted(path.name for path in (tmp_path / updater.KEPT_WHEELS).iterdir()) == [
            wheel_name("yt-dlp", "2026.9.20"),
            wheel_name("yt-dlp-ejs", "0.9.0"),
        ]

    def test_an_update_that_was_undone_keeps_the_old_wheels(self, tmp_path: pathlib.Path) -> None:
        state = tmp_path / "state.json"
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            broken={("yt-dlp", "2026.9.20")},
        )
        run_update(pip, state_path=str(state))
        pip.latest["yt-dlp"] = "2026.9.20"
        assert run_update(pip, state_path=str(state)).outcome is Outcome.ROLLED_BACK
        kept = [path.name for path in (tmp_path / updater.KEPT_WHEELS).iterdir()]
        assert kept == [wheel_name("yt-dlp", "2026.8.19")]

    def test_wheels_that_cannot_be_kept_do_not_fail_the_update(
        self, tmp_path: pathlib.Path
    ) -> None:
        (tmp_path / updater.KEPT_WHEELS).write_text("a file is in the way", encoding="utf-8")
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        result = run_update(pip, state_path=str(tmp_path / "state.json"))
        assert result.outcome is Outcome.UPDATED


_BROKEN_APP_OPTIONS = {
    "unknown extractor": "{'extractor_args': {'no-such-extractor': {'x': ['1']}}}",
    "malformed extractor args": "{'extractor_args': {'youtube': {'player_js_variant': 'main'}}}",
    "options cannot be built": "__import__('yt_dlp').no_such_name",
}


def _sabotaged_app(root: pathlib.Path, setup: str) -> str:
    """The app itself, in an interpreter where *setup* has changed yt-dlp."""
    for name in ("download.py", "engine.py"):
        source = (pathlib.Path(updater._APP_DIR) / name).read_text(encoding="utf-8")
        (root / name).write_text(source, encoding="utf-8")
    (root / "yt_dlp_changes.py").write_text(setup, encoding="utf-8")
    path = root / "download.py"
    path.write_text(f"import yt_dlp_changes\n{path.read_text('utf-8')}", encoding="utf-8")
    return str(root)


def _fake_app(root: pathlib.Path, options: str, setup: str = "") -> str:
    """An app directory whose download.py builds *options*, after running *setup*."""
    (root / "engine.py").write_text("def self_test():\n    pass\n", encoding="utf-8")
    (root / "download.py").write_text(
        f"{setup}\ndef build_ydl_opts(quiet=False):\n    return {options}\n",
        encoding="utf-8",
    )
    return str(root)


class TestSelfTest:
    """Importing yt-dlp proved nothing when an option the app passes stopped
    working (a pinned player_js_variant broke every download); the self-test
    builds the app's real options and the YouTube extractor, offline."""

    def test_runs_the_script_in_a_fresh_interpreter(self) -> None:
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        run_update(pip)
        tests = [call.cmd for call in pip.calls if call.kind == "self-test"]
        assert tests == [[sys.executable, "-P", "-c", updater._SELF_TEST]]

    @pytest.mark.parametrize(
        ("timeouts", "outcome", "version"),
        [(1, Outcome.UPDATED, "2026.8.19"), (2, Outcome.ROLLED_BACK, "2026.6.9")],
    )
    def test_one_that_timed_out_is_run_once_more(
        self, timeouts: int, outcome: Outcome, version: str
    ) -> None:
        # The first run after an update compiles everything it imports, which
        # can take a slow PC longer than the time there is. The second does not.
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        left = [True] * timeouts

        def runner(
            cmd: Sequence[str],
            timeout: float | None,
            cancel: threading.Event | None,
            stop_when: Callable[[str], bool] | None = None,
        ) -> CommandResult:
            result = pip(cmd, timeout, cancel, stop_when)
            if pip.calls[-1].kind == "self-test" and left:
                left.pop()
                return CommandResult(returncode=1, stdout="", stderr="", timed_out=True)
            return result

        assert run_update(pip, runner=runner).outcome is outcome
        assert pip.installed == {"yt-dlp": version}

    def test_one_that_failed_is_not_run_again(self) -> None:
        pip = FakePip(
            installed={"yt-dlp": "2026.6.9"},
            latest={"yt-dlp": "2026.8.19"},
            broken={("yt-dlp", "2026.8.19")},
        )
        assert run_update(pip).outcome is Outcome.ROLLED_BACK
        assert pip.kinds()[-4:] == ["install", "self-test", "install", "self-test"]

    def test_script_uses_the_apps_own_options(self) -> None:
        assert (pathlib.Path(updater._APP_DIR) / "download.py").is_file()
        assert repr(updater._APP_DIR) in updater._SELF_TEST
        assert "download.build_ydl_opts(quiet=True)" in updater._SELF_TEST
        assert "get_info_extractor('Youtube')" in updater._SELF_TEST

    def test_passes_with_the_installed_yt_dlp(self) -> None:
        result = updater.run_command(
            [sys.executable, "-c", updater._SELF_TEST], timeout=updater.SELF_TEST_TIMEOUT
        )
        assert result.ok, result.stderr
        assert result.stdout.strip()  # the yt-dlp version

    def test_passes_with_valid_extractor_args(self, tmp_path: pathlib.Path) -> None:
        app = _fake_app(tmp_path, "{'extractor_args': {'youtube': {'lang': ['en']}}}")
        result = updater.run_command(
            [sys.executable, "-c", updater._self_test_script(app)],
            timeout=updater.SELF_TEST_TIMEOUT,
        )
        assert result.ok, result.stderr

    @pytest.mark.parametrize("options", _BROKEN_APP_OPTIONS.values(), ids=_BROKEN_APP_OPTIONS)
    def test_fails_on_options_yt_dlp_cannot_use(self, tmp_path: pathlib.Path, options: str) -> None:
        app = _fake_app(tmp_path, options)
        result = updater.run_command(
            [sys.executable, "-c", updater._self_test_script(app)],
            timeout=updater.SELF_TEST_TIMEOUT,
        )
        assert not result.ok

    @staticmethod
    def _run_with_variant(
        root: pathlib.Path, variant: str, setup: str = ""
    ) -> updater.CommandResult:
        options = f"{{'extractor_args': {{'youtube': {{'player_js_variant': ['{variant}']}}}}}}"
        script = updater._self_test_script(_fake_app(root, options, setup))
        return updater.run_command(
            [sys.executable, "-P", "-c", script], timeout=updater.SELF_TEST_TIMEOUT
        )

    @pytest.mark.parametrize(("variant", "player"), [("main", "tcl"), ("tcl", "main")])
    def test_a_player_variant_that_breaks_every_download_fails(
        self, tmp_path: pathlib.Path, variant: str, player: str
    ) -> None:
        # The original incident: 'main' was a valid name that built fine, and
        # then raised KeyError for the one player yt-dlp wanted as "tcl". yt-dlp
        # has mended that since (2026.12.12), so the fault is put back here.
        setup = (
            "from yt_dlp.extractor.youtube import YoutubeIE\n"
            "real = YoutubeIE._construct_player_url\n"
            "def faulty(self, *args, **kwargs):\n"
            "    asked = self._configuration_arg('player_js_variant', [''])[0]\n"
            f"    if (asked, kwargs.get('variant')) == ({variant!r}, {player!r}):\n"
            "        raise KeyError(asked)\n"
            "    return real(self, *args, **kwargs)\n"
            "YoutubeIE._construct_player_url = faulty\n"
        )
        result = self._run_with_variant(tmp_path, variant, setup)
        assert not result.ok
        assert f"KeyError: '{variant}'" in result.stderr

    def test_a_player_variant_that_works_passes(self, tmp_path: pathlib.Path) -> None:
        result = self._run_with_variant(tmp_path, "actual")
        assert result.ok, result.stderr
        assert "not checked" not in result.stderr

    @pytest.mark.parametrize(
        "change",
        [
            "del YoutubeIE._construct_player_url",
            "YoutubeIE._construct_player_url = lambda self, url: url",
            "del YoutubeIE._PLAYER_JS_VARIANT_MAP",
        ],
        ids=["method gone", "signature changed", "variant names gone"],
    )
    def test_a_yt_dlp_changed_inside_is_no_failure(
        self, tmp_path: pathlib.Path, change: str
    ) -> None:
        # The player URL is built by a private method: a yt-dlp that renamed it
        # is not broken, and must not be held back. ('main' would fail above.)
        setup = f"from yt_dlp.extractor.youtube import YoutubeIE\n{change}\n"
        result = self._run_with_variant(tmp_path, "main", setup)
        assert result.ok, result.stderr
        assert "player URLs not checked" in result.stderr
        assert result.stdout.strip()  # still reports the yt-dlp version

    def test_a_failure_with_yt_dlp_s_own_defaults_is_one(self, tmp_path: pathlib.Path) -> None:
        # yt-dlp cannot place its own player: every download fails, whatever
        # the app passes.
        setup = (
            "from yt_dlp.extractor.youtube import YoutubeIE\n"
            "def faulty(self, *args, **kwargs):\n"
            "    raise KeyError('tv')\n"
            "YoutubeIE._construct_player_url = faulty\n"
        )
        result = self._run_with_variant(tmp_path, "actual", setup)
        assert not result.ok
        assert "KeyError: 'tv'" in result.stderr

    @pytest.mark.parametrize(
        ("change", "complaint"),
        [
            (
                "import yt_dlp.postprocessor.modify_chapters as module\n"
                "module.EditChaptersPP = module.__dict__.pop('ModifyChaptersPP')\n",
                "ModifyChaptersPP",
            ),
            (
                "from yt_dlp import YoutubeDL\n"
                "YoutubeDL.handle_trouble = YoutubeDL.trouble\n"
                "YoutubeDL.report_error = YoutubeDL.handle_trouble\n"
                "del YoutubeDL.trouble\n",
                "trouble",
            ),
            (
                "from yt_dlp import YoutubeDL\n"
                "YoutubeDL.process_info = lambda self, info_dict: None\n",
                "without a file",
            ),
            (
                "from yt_dlp import YoutubeDL\n"
                "real = YoutubeDL.process_ie_result\n"
                "YoutubeDL.process_ie_result = lambda self, result, download: real(\n"
                "    self, result, download)\n",
                "takes 3 positional arguments",
            ),
        ],
        ids=["import gone", "method renamed", "nothing saved", "argument gone"],
    )
    def test_a_yt_dlp_the_engine_cannot_use_fails(
        self, tmp_path: pathlib.Path, change: str, complaint: str
    ) -> None:
        """Importing download.py alone let all of these through, and the app
        could not start or download again, at every start from then on."""
        script = updater._self_test_script(_sabotaged_app(tmp_path, change))
        result = updater.run_command(
            [sys.executable, "-P", "-c", script], timeout=updater.SELF_TEST_TIMEOUT
        )
        assert not result.ok
        assert complaint in result.stderr

    def test_the_engine_gets_a_download_through(self, tmp_path: pathlib.Path) -> None:
        script = updater._self_test_script(_sabotaged_app(tmp_path, ""))
        result = updater.run_command(
            [sys.executable, "-P", "-c", script], timeout=updater.SELF_TEST_TIMEOUT
        )
        assert result.ok, result.stderr
        assert "not checked" not in result.stderr
        assert "engine.self_test()" in script

    def test_failing_app_options_roll_the_update_back(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The real script, run against options the new yt-dlp rejects, flows
        # through the same rollback and held-back path as a failed import.
        app = _fake_app(tmp_path, _BROKEN_APP_OPTIONS["unknown extractor"])
        monkeypatch.setattr(updater, "_SELF_TEST", updater._self_test_script(app))
        pip = FakePip(installed={"yt-dlp": "2026.6.9"}, latest={"yt-dlp": "2026.8.19"})
        real: list[CommandResult] = []

        def runner(
            cmd: Sequence[str],
            timeout: float | None,
            cancel: threading.Event | None,
            stop_when: Callable[[str], bool] | None = None,
        ) -> CommandResult:
            if "-c" in cmd[1:3] and pip.installed["yt-dlp"] == "2026.8.19":
                pip.calls.append(PipCall("self-test", list(cmd), timeout, cancel, stop_when))
                real.append(updater.run_command(cmd, timeout))
                return real[-1]
            return pip(cmd, timeout, cancel, stop_when)

        state = str(tmp_path / "state.json")
        result = run_update(pip, state_path=state, runner=runner)
        assert [r.ok for r in real] == [False]
        assert "unknown extractor" in real[0].stderr
        assert result.outcome is Outcome.ROLLED_BACK
        assert pip.installed == {"yt-dlp": "2026.6.9"}
        assert pip.kinds() == [
            "check",
            "download",
            "install",
            "self-test",
            "install",
            "self-test",
        ]
        held = run_update(pip, state_path=state, runner=runner)
        assert held.outcome is Outcome.HELD_BACK


class TestStateBelongsToTheEnvironment:
    def test_state_file_lives_in_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The Windows app's venv and a pip-installed copy share the data
        # folder, but a nightly holdover or a held-back release describes
        # one environment. (A private copy of the module: the conftest points
        # this one's STATE_FILE at a scratch folder.)
        spec = importlib.util.spec_from_file_location("updater_copy", updater.__file__)
        assert spec is not None
        assert spec.loader is not None
        copy = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "updater_copy", copy)  # dataclasses look there
        spec.loader.exec_module(copy)
        assert pathlib.Path(copy.STATE_FILE).parent == pathlib.Path(sys.prefix)


class TestNewerAppRelease:
    PAGE = "https://github.com/M7MDRAUF/YT_Downloader/releases/tag/"
    DAY = 24 * 60 * 60.0

    @pytest.fixture(autouse=True)
    def _version(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        monkeypatch.setattr(updater, "__version__", "1.2.0")
        self.record = tmp_path / "app-release.json"
        self.asked = 0

    def ask(self, answer: Any = None, now: float = 1_000_000.0) -> tuple[str, str] | None:
        """newer_app_release() at *now*, with *answer* played by GitHub: a tag,
        a whole response, or an exception to raise."""

        def fetch() -> Any:
            self.asked += 1
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, str):
                return {"tag_name": answer, "html_url": self.PAGE + answer}
            return answer

        return updater.newer_app_release(str(self.record), fetch=fetch, now=lambda: now)

    @pytest.mark.parametrize(
        ("tag", "newer"),
        [
            ("v1.2.1", True),
            ("1.10.0", True),  # by number, not by text: "1.10" < "1.2"
            ("v2", True),
            ("v1.2.0.1", True),
            ("v1.2.0", False),
            ("v1.2", False),
            ("v1.1.9", False),
            ("nightly", False),
            ("v1.3.0-rc1", False),
            ("", False),
        ],
    )
    def test_only_a_strictly_newer_version(self, tag: str, newer: bool) -> None:
        expected = (tag.removeprefix("v"), self.PAGE + tag) if newer else None
        assert self.ask(tag) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/M7MDRAUF/YT_Downloader.evil/releases/tag/v9",
            "https://github.com/someone/YT_Downloader/releases/tag/v9",
            "https://github.com.example.org/M7MDRAUF/YT_Downloader/releases",
            "https://github.com/M7MDRAUF/YT_Downloader/../../someone/else",
            "https://github.com/M7MDRAUF/YT_Downloader/%2e%2e/%2e%2e/someone/else",
            "http://github.com/M7MDRAUF/YT_Downloader/releases/tag/v9",
            "https://github.com/M7MDRAUF/YT_Downloader/releases\n",
            "javascript:alert(1)//https://github.com/M7MDRAUF/YT_Downloader/",
            None,
        ],
    )
    def test_only_a_page_of_this_project(self, url: str | None) -> None:
        # The app opens this address in the browser.
        assert self.ask({"tag_name": "v9", "html_url": url}) is None
        # Nor from the record, which anything on this machine can edit.
        record = {"checked": 1_000_000.0, "version": "9", "url": url}
        self.record.write_text(json.dumps(record), encoding="utf-8")
        assert self.ask() is None

    def test_asks_once_a_day_and_remembers_the_answer(self) -> None:
        newer = ("1.3.0", self.PAGE + "v1.3.0")
        assert self.ask("v1.3.0") == newer
        assert self.ask("v1.4.0", now=1_000_000.0 + self.DAY - 1) == newer
        assert self.asked == 1
        assert self.ask("v1.4.0", now=1_000_000.0 + self.DAY) == ("1.4.0", self.PAGE + "v1.4.0")
        assert self.asked == 2

    def test_a_clock_set_back_does_not_stop_it(self) -> None:
        self.ask("v1.3.0", now=9_000_000.0)
        assert self.ask("v1.4.0", now=1_000_000.0) == ("1.4.0", self.PAGE + "v1.4.0")

    def test_the_answer_is_forgotten_once_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self.ask("v1.3.0") is not None
        monkeypatch.setattr(updater, "__version__", "1.3.0")
        assert self.ask() is None
        assert self.asked == 1

    @pytest.mark.parametrize(
        "answer",
        [OSError("offline"), ValueError("not JSON"), None, [], {}, {"tag_name": 3, "html_url": 4}],
        ids=repr,
    )
    def test_any_failure_is_no_news_until_tomorrow(self, answer: Any) -> None:
        assert self.ask(answer) is None
        assert self.ask("v1.3.0") is None
        assert self.asked == 1

    @pytest.mark.parametrize(
        "record", ["x", [], {"checked": "yesterday"}, {"version": 1}, {"checked": None}]
    )
    def test_a_damaged_record_is_replaced(self, record: Any) -> None:
        self.record.write_text(json.dumps(record), encoding="utf-8")
        assert self.ask("v1.3.0") is not None

    def test_does_not_ask_when_it_cannot_remember_having_asked(
        self, tmp_path: pathlib.Path
    ) -> None:
        # Otherwise a read-only data folder would ask at every start.
        self.record = tmp_path / "missing" / "app-release.json"
        assert self.ask("v1.3.0") is None
        assert self.asked == 0

    def test_writes_nothing_into_this_python(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # It also runs from a Python shared with other programs, where the
        # update itself never does. That one is not the app's to write in.
        monkeypatch.setattr(updater, "RELEASE_FILE", str(self.record))
        assert updater.newer_app_release(fetch=lambda: None) is None
        assert updater.read_state(str(self.record)).keys() == {"checked"}
        assert not os.path.exists(updater.STATE_FILE)

    def test_the_record_lives_in_the_data_folder(self) -> None:
        assert os.path.dirname(REAL_RELEASE_FILE) == os.path.dirname(config.CONFIG_FILE)

    def test_the_request_says_nothing_about_the_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[tuple[Any, float]] = []

        def urlopen(request: Any, timeout: float) -> io.BytesIO:
            seen.append((request, timeout))
            return io.BytesIO(b'{"tag_name": "v1.3.0"}')

        monkeypatch.setattr(updater.urllib.request, "urlopen", urlopen)
        assert real_fetch() == {"tag_name": "v1.3.0"}
        [(request, timeout)] = seen
        assert request.full_url == (
            "https://api.github.com/repos/M7MDRAUF/YT_Downloader/releases/latest"
        )
        assert timeout == 5
        assert request.data is None
        assert dict(request.header_items()) == {
            "User-agent": "YT-Downloader",
            "Accept": "application/vnd.github+json",
        }


class TestSeverity:
    """How loudly the GUI reports each outcome."""

    @pytest.mark.parametrize(
        ("outcome", "severity"),
        [
            (Outcome.UPDATED, "success"),
            (Outcome.CURRENT, "idle"),
            (Outcome.SKIPPED, "idle"),
            (Outcome.UNAVAILABLE, "idle"),
            (Outcome.CHECK_FAILED, "warn"),
            (Outcome.FAILED, "warn"),
            (Outcome.ROLLED_BACK, "warn"),
            (Outcome.HELD_BACK, "warn"),
            (Outcome.BROKEN, "error"),
        ],
    )
    def test_severity(self, outcome: Outcome, severity: str) -> None:
        assert UpdateResult(outcome, "").severity == severity


# ---------------------------------------------------------------------------
# Environments that must not be touched
# ---------------------------------------------------------------------------


class TestUnavailableReason:
    @pytest.fixture(autouse=True)
    def _updatable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Start from an environment that can be updated; each test breaks one thing."""
        monkeypatch.delitem(sys.modules, "yt_dlp", raising=False)
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.setattr(updater, "_pip_available", lambda: True)
        monkeypatch.setattr(updater, "_in_virtualenv", lambda: True)
        monkeypatch.setattr(updater, "_installed_from_source", lambda _name: False)

    def test_normal_environment_can_be_updated(self) -> None:
        assert updater.unavailable_reason() is None

    def test_packaged_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        assert "packaged" in (updater.unavailable_reason() or "")

    def test_yt_dlp_already_loaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Replacing files under a running import mixes old and new modules,
        # and Windows refuses to replace a loaded .pyd at all.
        # It only happens when something imported gui first -- a launcher
        # script from before the entry point moved -- so say how to fix that.
        monkeypatch.setitem(sys.modules, "yt_dlp", object())
        assert "reinstall" in (updater.unavailable_reason() or "")

    def test_no_pip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(updater, "_pip_available", lambda: False)
        assert "pip" in (updater.unavailable_reason() or "")

    def test_shared_python(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Eagerly upgrading requests, urllib3 and the rest would change
        # packages other programs use, and pip checks no other package's
        # requirements for these commands.
        monkeypatch.setattr(updater, "_in_virtualenv", lambda: False)
        assert "virtual environment" in (updater.unavailable_reason() or "")

    def test_yt_dlp_installed_from_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(updater, "_installed_from_source", lambda name: name == "yt-dlp")
        assert "source" in (updater.unavailable_reason() or "")


class TestEnvironmentProbes:
    def test_virtual_environment_is_recognised(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
        assert updater._in_virtualenv() is True

    def test_base_interpreter_is_not_a_virtual_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "prefix", sys.base_prefix)
        assert updater._in_virtualenv() is False

    def test_index_install_is_not_from_source(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        _fake_distribution(tmp_path, "fakepkg", direct_url=None)
        monkeypatch.syspath_prepend(str(tmp_path))
        assert updater._installed_from_source("fakepkg") is False

    def test_vcs_or_local_install_is_from_source(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        url = {"url": "https://github.com/yt-dlp/yt-dlp.git", "vcs_info": {"vcs": "git"}}
        _fake_distribution(tmp_path, "fakepkg", direct_url=json.dumps(url))
        monkeypatch.syspath_prepend(str(tmp_path))
        assert updater._installed_from_source("fakepkg") is True

    def test_missing_package_is_not_from_source(self) -> None:
        assert updater._installed_from_source("no-such-distribution-xyz") is False

    def test_installed_version_of_a_real_package(self) -> None:
        assert updater.installed_version("pytest") == pytest.__version__

    def test_installed_version_of_a_missing_package(self) -> None:
        assert updater.installed_version("no-such-distribution-xyz") is None

    def test_installed_version_survives_unreadable_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A failed install can leave a half-written dist-info behind; the
        # rollback that follows must still get to run.
        def unreadable(_name: str) -> str:
            raise OSError("half-written dist-info")

        monkeypatch.setattr(updater.importlib.metadata, "version", unreadable)
        assert updater.installed_version("yt-dlp") is None


def _fake_distribution(root: pathlib.Path, name: str, direct_url: str | None) -> None:
    """Write a minimal .dist-info that importlib.metadata will find on *root*."""
    info = root / f"{name}-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n", encoding="utf-8"
    )
    if direct_url is not None:
        (info / "direct_url.json").write_text(direct_url, encoding="utf-8")
