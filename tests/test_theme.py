"""Tests for theme.py — the shared window icon."""

import pathlib

import pytest

import theme


class _Window:
    """Records icon calls the way a Tk window receives them."""

    def __init__(self, fails: bool = False) -> None:
        self.fails = fails
        self.icons: list[str] = []

    def iconbitmap(self, default: str) -> None:
        if self.fails:
            raise RuntimeError('bitmap "icon.ico" not defined')
        self.icons.append(default)


class TestApplyIcon:
    def test_sets_the_icon_for_the_window_and_its_dialogs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        icon = tmp_path / "icon.ico"
        icon.write_bytes(b"\x00\x00\x01\x00")
        monkeypatch.setattr(theme, "ICON_FILE", str(icon))
        window = _Window()
        theme.apply_icon(window)
        assert window.icons == [str(icon)]

    def test_missing_icon_file_is_skipped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        # A plain `pip install .` does not ship assets/, and that is fine.
        monkeypatch.setattr(theme, "ICON_FILE", str(tmp_path / "missing.ico"))
        window = _Window()
        theme.apply_icon(window)
        assert window.icons == []

    def test_a_platform_that_rejects_the_icon_does_not_crash(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        # Tk on X11 cannot load a .ico; the icon is decoration, never fatal.
        icon = tmp_path / "icon.ico"
        icon.write_bytes(b"\x00\x00\x01\x00")
        monkeypatch.setattr(theme, "ICON_FILE", str(icon))
        theme.apply_icon(_Window(fails=True))

    def test_the_icon_ships_with_the_repository(self) -> None:
        assert pathlib.Path(theme.ICON_FILE).is_file()
