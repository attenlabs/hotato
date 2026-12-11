"""The README's images: present, small enough, and one consistent look.

Every animation the README shows is rendered by scripts/render_readme_media.sh
through docs/media/src/frame.py, so they share one dark window frame on the
report's ground colour and one width. A light-themed or odd-sized GIF beside
the others is the regression these tests stop.
"""
import os
import re
import struct

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
README = os.path.join(ROOT, "README.md")

GROUND = (0x0D, 0x11, 0x17)   # src/hotato/theme.py GROUND, the report's background
GIF_MAX = 1_500_000
PNG_MAX = 400_000
WIDTH = 1200                  # docs/media/src/frame.py WIDTH


def _readme_images():
    text = open(README, encoding="utf-8").read()
    paths = re.findall(r'<img [^>]*src="([^"]+)"', text)
    paths += re.findall(r'srcset="([^"]+)"', text)
    paths += re.findall(r'!\[[^\]]*\]\(([^)\s]+)\)', text)
    return [p for p in paths if not p.startswith(("http://", "https://"))]


def _gifs():
    return [p for p in _readme_images() if p.lower().endswith(".gif")]


def _gif_header(path):
    with open(path, "rb") as fh:
        head = fh.read(13 + 3 * 256)
    assert head[:6] in (b"GIF87a", b"GIF89a"), path
    width, height, flags = struct.unpack("<HHB", head[6:11])
    palette = []
    if flags & 0x80:
        n = 2 ** ((flags & 0x07) + 1)
        raw = head[13:13 + 3 * n]
        palette = [tuple(raw[i:i + 3]) for i in range(0, len(raw), 3)]
    return width, height, palette


def test_every_readme_image_exists():
    missing = [p for p in _readme_images() if not os.path.isfile(os.path.join(ROOT, p))]
    assert not missing, missing


def test_readme_images_stay_small():
    big = []
    for p in _readme_images():
        size = os.path.getsize(os.path.join(ROOT, p))
        limit = GIF_MAX if p.lower().endswith(".gif") else PNG_MAX
        if size > limit:
            big.append(f"{p}: {size} bytes > {limit}")
    assert not big, big


def test_readme_gifs_share_one_width_and_the_dark_ground():
    gifs = _gifs()
    assert len(gifs) >= 3, gifs
    for p in gifs:
        width, _h, palette = _gif_header(os.path.join(ROOT, p))
        assert width == WIDTH, f"{p} is {width} px wide; every README GIF is {WIDTH}"
        assert GROUND in palette, f"{p} does not carry the dark ground #0d1117"


def test_readme_gifs_are_dark_on_the_first_and_last_frame():
    Image = pytest.importorskip("PIL.Image")
    for p in _gifs():
        im = Image.open(os.path.join(ROOT, p))
        for frame in (0, im.n_frames - 1):
            im.seek(frame)
            px = im.convert("RGB").getpixel((40, 60))
            assert all(abs(a - b) <= 3 for a, b in zip(px, GROUND)), (p, frame, px)
