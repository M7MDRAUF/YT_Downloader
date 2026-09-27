"""Draw the app icon (assets/icon.ico) — a play button over a download tray.

Run it again after changing the drawing; the .ico is committed so neither the
app nor the Windows build needs Pillow just to show an icon:

    python windows/make_icon.py
"""

import os

from PIL import Image, ImageDraw

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICON = os.path.join(REPO, "assets", "icon.ico")

ACCENT = (233, 69, 96)  # theme.ACCENT
ACCENT_DARK = (199, 54, 82)  # theme.ACCENT_DARK
WHITE = (255, 255, 255)
SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def draw(size: int = 1024) -> Image.Image:
    """The icon at *size* px; drawn large and scaled down for smooth edges."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 256  # design units: a 256 x 256 grid

    # Rounded tile with a darker lower half for a little depth.
    d.rounded_rectangle((8 * s, 8 * s, 248 * s, 248 * s), radius=56 * s, fill=ACCENT_DARK)
    d.rounded_rectangle((8 * s, 8 * s, 248 * s, 232 * s), radius=56 * s, fill=ACCENT)

    # Play triangle, optically centred in the upper part of the tile.
    d.polygon([(100 * s, 58 * s), (100 * s, 150 * s), (176 * s, 104 * s)], fill=WHITE)

    # Download tray under it.
    d.rounded_rectangle((64 * s, 178 * s, 192 * s, 198 * s), radius=10 * s, fill=WHITE)
    return img


def main() -> None:
    os.makedirs(os.path.dirname(ICON), exist_ok=True)
    draw().resize((256, 256), Image.Resampling.LANCZOS).save(ICON, format="ICO", sizes=SIZES)
    print(f"wrote {ICON}")


if __name__ == "__main__":
    main()
