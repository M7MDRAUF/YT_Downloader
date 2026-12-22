"""Tests for config.py — data dir, atomic writes, load/save config."""

import json
import os
import pathlib
from unittest import mock

import pytest

import config


class TestDataDir:
    """_data_dir() returns a platform-appropriate directory."""

    def test_returns_string(self) -> None:
        assert isinstance(config.DATA_DIR, str)

    def test_directory_exists(self) -> None:
        assert os.path.isdir(config.DATA_DIR)


class TestAtomicWriteJson:
    """atomic_write_json() writes JSON atomically via temp + replace."""

    def test_writes_valid_json(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "test.json")
        config.atomic_write_json(path, {"key": "value"})
        with open(path, encoding="utf-8") as f:
            assert json.load(f) == {"key": "value"}

    def test_overwrites_existing(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "test.json")
        config.atomic_write_json(path, {"old": True})
        config.atomic_write_json(path, {"new": True})
        with open(path, encoding="utf-8") as f:
            assert json.load(f) == {"new": True}

    def test_writes_list(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "test.json")
        config.atomic_write_json(path, [1, 2, 3])
        with open(path, encoding="utf-8") as f:
            assert json.load(f) == [1, 2, 3]

    def test_raises_on_bad_dir(self) -> None:
        with pytest.raises(OSError):
            config.atomic_write_json("/nonexistent_dir_xyz/file.json", {})


class TestLoadConfig:
    """load_config() returns defaults or merges stored values."""

    def test_returns_defaults_when_no_file(self) -> None:
        with mock.patch.object(config, "CONFIG_FILE", "/tmp/_nonexistent_config.json"):
            cfg = config.load_config()
        assert cfg == config._DEFAULTS  # pyright: ignore[reportPrivateUsage]

    def test_merges_stored_values(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "cfg.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"format": "720p", "subtitles": True}, f)
        with mock.patch.object(config, "CONFIG_FILE", path):
            cfg = config.load_config()
        assert cfg["format"] == "720p"
        assert cfg["subtitles"] is True
        # Defaults still present for keys not in stored
        assert "output_dir" in cfg

    def test_ignores_wrong_type(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "cfg.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"format": 123}, f)  # wrong type (int, not str)
        with mock.patch.object(config, "CONFIG_FILE", path):
            cfg = config.load_config()
        assert cfg["format"] == config._DEFAULTS["format"]  # pyright: ignore[reportPrivateUsage]

    def test_survives_corrupt_file(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "cfg.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{invalid json")
        with mock.patch.object(config, "CONFIG_FILE", path):
            cfg = config.load_config()
        assert cfg == config._DEFAULTS  # pyright: ignore[reportPrivateUsage]


class TestAutoUpdateSetting:
    """The launcher reads this before the GUI exists, so it must load on its own."""

    def test_on_by_default(self) -> None:
        with mock.patch.object(config, "CONFIG_FILE", "/tmp/_nonexistent_config.json"):
            assert config.load_config()["auto_update"] is True

    def test_stored_choice_is_kept(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "cfg.json"
        path.write_text(json.dumps({"auto_update": False}), encoding="utf-8")
        with mock.patch.object(config, "CONFIG_FILE", str(path)):
            assert config.load_config()["auto_update"] is False

    def test_truthy_non_bool_does_not_count(self, tmp_path: pathlib.Path) -> None:
        # "no" is truthy; a hand-edited config must not read as a choice.
        path = tmp_path / "cfg.json"
        path.write_text(json.dumps({"auto_update": "no"}), encoding="utf-8")
        with mock.patch.object(config, "CONFIG_FILE", str(path)):
            assert config.load_config()["auto_update"] is True


class TestSaveConfig:
    """save_config() writes config and returns success bool."""

    def test_returns_true_on_success(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "cfg.json")
        with mock.patch.object(config, "CONFIG_FILE", path):
            assert config.save_config({"format": "best"}) is True
        with open(path, encoding="utf-8") as f:
            assert json.load(f) == {"format": "best"}

    def test_returns_false_on_failure(self) -> None:
        with mock.patch.object(config, "CONFIG_FILE", "/nonexistent_xyz/cfg.json"):
            assert config.save_config({"format": "best"}) is False


class TestDataDirPlatforms:
    """_data_dir() picks a per-platform location and degrades gracefully."""

    def test_windows_uses_appdata(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(config.sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(tmp_path))
        result = config._data_dir()
        assert result == str(tmp_path / "YT_Downloader")
        assert os.path.isdir(result)

    def test_macos_uses_application_support(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(config.sys, "platform", "darwin")
        monkeypatch.setattr(config.os.path, "expanduser", lambda _p: str(tmp_path))
        result = config._data_dir()
        assert result == str(tmp_path / "Library" / "Application Support" / "YT_Downloader")

    def test_linux_prefers_xdg_config_home(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(config.sys, "platform", "linux")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        assert config._data_dir() == str(tmp_path / "YT_Downloader")

    def test_linux_falls_back_to_dot_config(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(config.sys, "platform", "linux")
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr(config.os.path, "expanduser", lambda _p: str(tmp_path))
        assert config._data_dir() == str(tmp_path / ".config" / "YT_Downloader")

    def test_empty_base_falls_back_to_script_dir(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config.sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", "")
        assert config._data_dir() == config._SCRIPT_DIR

    def test_unwritable_dir_falls_back_to_script_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.setattr(config.sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(tmp_path))

        def _boom(*_a: object, **_k: object) -> None:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(config.os, "makedirs", _boom)
        assert config._data_dir() == config._SCRIPT_DIR


class TestAtomicWriteJsonEdgeCases:
    def test_leaves_no_temp_file_behind_on_failure(self, tmp_path: pathlib.Path) -> None:
        target = tmp_path / "cfg.json"

        class _Unserialisable:
            pass

        with pytest.raises(TypeError):
            config.atomic_write_json(str(target), {"bad": _Unserialisable()})
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    def test_replaces_existing_file_atomically(self, tmp_path: pathlib.Path) -> None:
        target = tmp_path / "cfg.json"
        config.atomic_write_json(str(target), {"a": 1})
        config.atomic_write_json(str(target), {"a": 2})
        assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2}
        assert list(tmp_path.iterdir()) == [target]


class TestAtomicWriteJsonAtomicity:
    """The property the function exists for: a failed write never clobbers.

    A mutant that replaced mkstemp+os.replace with a plain truncating open()
    survived the whole suite, because nothing asserted that the pre-existing
    file is still intact after a write fails part-way through.
    """

    def test_failed_write_leaves_the_previous_file_intact(self, tmp_path: pathlib.Path) -> None:
        target = tmp_path / "cfg.json"
        config.atomic_write_json(str(target), {"good": "original"})

        class _ExplodesHalfwayThrough:
            """json.dump writes incrementally, so this fails mid-serialisation."""

            def __repr__(self) -> str:
                raise RuntimeError("boom")

        with pytest.raises((TypeError, RuntimeError)):
            config.atomic_write_json(
                str(target), {"a": "x" * 5000, "bad": _ExplodesHalfwayThrough()}
            )

        # The original content must survive untouched — this is the whole point.
        assert json.loads(target.read_text(encoding="utf-8")) == {"good": "original"}

    def test_no_temp_files_survive_a_failure(self, tmp_path: pathlib.Path) -> None:
        target = tmp_path / "cfg.json"
        config.atomic_write_json(str(target), {"good": "original"})

        class _Unserialisable:
            pass

        with pytest.raises(TypeError):
            config.atomic_write_json(str(target), {"bad": _Unserialisable()})

        assert [p.name for p in tmp_path.iterdir()] == ["cfg.json"]

    def test_the_content_is_on_disk_before_it_replaces_the_old(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A power cut soon after a rename can leave the new name on a file
        # whose content never got further than memory: empty, or all zeros.
        target = tmp_path / "cfg.json"
        real_fsync, real_replace = os.fsync, os.replace
        steps: list[str] = []

        def fsync(fd: int) -> None:
            steps.append(f"fsync {os.fstat(fd).st_size > 0}")  # flushed out of Python, too
            real_fsync(fd)

        def replace(src: str, dst: str) -> None:
            steps.append("replace")
            real_replace(src, dst)

        monkeypatch.setattr(config.os, "fsync", fsync)
        monkeypatch.setattr(config.os, "replace", replace)
        config.atomic_write_json(str(target), {"a": 1})
        assert steps == ["fsync True", "replace"]

    def test_target_is_never_a_partial_file(self, tmp_path: pathlib.Path) -> None:
        """Concurrent readers must see either the old or new content, never half."""
        target = tmp_path / "cfg.json"
        config.atomic_write_json(str(target), {"n": 1})
        seen: list[dict[str, int]] = []

        for payload in ({"n": 2, "pad": "y" * 20000}, {"n": 3}):
            config.atomic_write_json(str(target), payload)
            seen.append(json.loads(target.read_text(encoding="utf-8")))

        assert [d["n"] for d in seen] == [2, 3]
