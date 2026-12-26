"""The icons of the phone page (UniSlicer Go), written to remote_web from the rendered picture tools/go_icon.png:
a phone standing on the black plate with the tooth in layers on its screen, in the black frame of the family
(Benny 26.12).

The Windows programs have pictures of their own, which this script never writes: the tooth in layers
(packaging/unislicer.ico, unislicer/gui/brand/app_icon.png) and the hand (marker.ico, marker_icon.png).

    python tools/make_icon.py
"""
from __future__ import annotations

import os

import numpy as np
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = 1024
FRAME = 44                      # the black frame's width in the 1024 px picture
BLACK = (17, 17, 20, 255)


def icon() -> Image.Image:
    return Image.open(os.path.join(HERE, "tools", "go_icon.png")).convert("RGBA")


def full(part: float, radius: float, room: float = 0.0) -> Image.Image:
    """For phones that cut their own shape out of the icon: black to the edges, the picture inside it ``part`` of
    the width, its corners rounded by ``radius`` of the width; ``room`` leaves more
    background around the phone, so round corners do not cut the plate."""
    k = S - 2 * FRAME
    pic = np.asarray(icon().crop((FRAME, FRAME, S - FRAME, S - FRAME)).convert("RGB")).copy()
    # the picture's own round corners give way to the background of their row, before new corners are cut
    r = int(k * 0.215)
    y, x = np.mgrid[0:k, 0:k]
    dx, dy = np.maximum(r - np.minimum(x, k - 1 - x), 0), np.maximum(r - np.minimum(y, k - 1 - y), 0)
    out_of = np.hypot(dx, dy) > r - 6
    top, low = pic[4, k // 2].astype(float), pic[k - 5, int(k * 0.23)].astype(float)      # it fades evenly down
    row = top + (low - top) * np.linspace(0, 1, k)[:, None]
    pic[out_of] = np.broadcast_to(row[:, None], pic.shape)[out_of]
    if room:
        m = int(k * room)
        pic = np.pad(pic, ((m // 2, m - m // 2), (m // 5, m - m // 5), (0, 0)), mode="edge")
    pic = Image.fromarray(pic)
    n = int(S * part)
    mask = Image.new("L", (n * 2, n * 2), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 2 * n - 1, 2 * n - 1), 2 * S * radius, fill=255)
    out = Image.new("RGBA", (S, S), BLACK)
    out.paste(pic.resize((n, n), Image.LANCZOS), ((S - n) // 2,) * 2, mask.resize((n, n), Image.LANCZOS))
    return out


def main() -> None:
    web = os.path.join(HERE, "remote_web")
    for size in (192, 512):
        icon().resize((size, size), Image.LANCZOS).save(os.path.join(web, f"icon-{size}.png"), optimize=True)
    full(0.84, 0.30, room=0.2).convert("RGB").resize((512, 512), Image.LANCZOS).save(
        os.path.join(web, "icon-maskable-512.png"), optimize=True)
    full(1 - 2 * FRAME / S, 0.18).convert("RGB").resize((180, 180), Image.LANCZOS).save(
        os.path.join(web, "apple-touch-icon.png"), optimize=True)
    print("icons written")


if __name__ == "__main__":
    main()
