"""The icon of the phone control page (and its home-screen icon): the Prodentix fox in magenta #eb1a91 on a white
tile, drawn from the brand mark in unislicer/gui/brand and written to remote_web/icon-*.png.

The Windows programs have rendered pictures of their own since 25.12, which this script never writes: the tooth in
layers (packaging/unislicer.ico, unislicer/gui/brand/app_icon.png) and the hand (marker.ico, marker_icon.png).

    python tools/make_icon.py
"""
from __future__ import annotations

import os

from PIL import Image, ImageDraw, ImageFilter

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = 1024
PINK = (235, 26, 145)
PINK_SOFT = (245, 150, 200)
BLACK = (11, 11, 12)
WHITE = (255, 255, 255)


def _mark(width: int) -> Image.Image:
    mark = Image.open(os.path.join(HERE, "unislicer", "gui", "brand", "prodentix_mark.png")).convert("RGBA")
    mark = mark.crop(mark.getbbox())
    alpha = mark.split()[3].filter(ImageFilter.MaxFilter(11))      # a bolder line, to read at small sizes
    k = width / mark.width
    alpha = alpha.resize((int(mark.width * k), int(mark.height * k)), Image.LANCZOS)
    out = Image.new("RGBA", alpha.size, PINK + (0,))
    out.putalpha(alpha)
    return out


def _art(scale: float = 1.0) -> Image.Image:
    """Only the Prodentix fox, centred on a transparent square - no wordmark, no layers (``scale`` < 1 leaves
    a wider margin, for phones that cut their own shape)."""
    art = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    fox = _mark(int(740 * scale))
    art.alpha_composite(fox, ((S - fox.width) // 2, (S - fox.height) // 2))
    return art


def icon() -> Image.Image:
    """The icon on its rounded white tile, 1024 px."""
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, S - 1, S - 1), 220, fill=255)
    tile = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    tile.paste(Image.new("RGBA", (S, S), WHITE + (255,)), (0, 0), mask)
    tile.alpha_composite(_art())
    return tile


def maskable() -> Image.Image:
    """For phones that cut their own shape out of the icon: white to the edges, the art inside the safe circle."""
    out = Image.new("RGBA", (S, S), WHITE + (255,))
    out.alpha_composite(_art(0.72))
    return out


def main() -> None:
    big = icon()
    web = os.path.join(HERE, "remote_web")
    big.resize((192, 192), Image.LANCZOS).save(os.path.join(web, "icon-192.png"))
    big.resize((512, 512), Image.LANCZOS).save(os.path.join(web, "icon-512.png"))
    maskable().resize((512, 512), Image.LANCZOS).save(os.path.join(web, "icon-maskable-512.png"))
    print("icons written")


if __name__ == "__main__":
    main()
