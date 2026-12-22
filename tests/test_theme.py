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


def _contrast(one: str, other: str) -> float:
    """The contrast ratio of two colours, as WCAG 2 defines it."""

    def luminance(colour: str) -> float:
        parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        red, green, blue = (
            part / 12.92 if part <= 0.04045 else ((part + 0.055) / 1.055) ** 2.4 for part in parts
        )
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    darker, lighter = sorted((luminance(one), luminance(other)))
    return (lighter + 0.05) / (darker + 0.05)


class TestColours:
    WHITE = "#ffffff"

    def test_control_the_measure(self) -> None:
        assert _contrast("#000000", self.WHITE) == pytest.approx(21)
        assert _contrast("#777777", self.WHITE) == pytest.approx(4.48, abs=0.01)

    @pytest.mark.parametrize(
        ("text", "background"),
        [
            (WHITE, theme.ACCENT_BUTTON),  # the Download button
            (WHITE, theme.ACCENT_DARK),  # and under the mouse
            *((theme.TXT_PRIMARY, bg) for bg in (theme.BG, theme.BG_CARD, theme.BG_INPUT)),
            *((theme.TXT_MUTED, bg) for bg in (theme.BG, theme.BG_CARD, theme.BG_INPUT)),
            *((fg, theme.BG) for fg in (theme.TXT_SUCCESS, theme.TXT_WARN, theme.TXT_ERROR)),
            *((fg, theme.BG_CARD) for fg in (theme.TXT_SUCCESS, theme.TXT_WARN, theme.TXT_ERROR)),
        ],
    )
    def test_text_can_be_read(self, text: str, background: str) -> None:
        assert _contrast(text, background) >= 4.5

    @pytest.mark.parametrize("beside", [theme.BG_CARD, theme.BG_INPUT])
    def test_the_edge_of_a_field_can_be_seen(self, beside: str) -> None:
        assert _contrast(theme.BORDER_FIELD, beside) >= 3


class TestScaler:
    @pytest.mark.parametrize(
        ("dots_per_inch", "pixels"),
        [(96.0175, 20), (144, 30), (192, 40), (120, 25), (72, 20)],  # 72: every Mac
    )
    def test_pixels_grow_with_the_screen(self, dots_per_inch: float, pixels: int) -> None:
        class Window:
            def winfo_fpixels(self, distance: str) -> float:
                assert distance == "1i"
                return dots_per_inch

        assert theme.scaler(Window())(20) == pixels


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
