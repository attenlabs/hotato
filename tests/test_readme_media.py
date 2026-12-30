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
            rgb = im.convert("RGB")
            # the window frame's edge, and the colour that covers the most of the
            # picture: a page may carry a coloured banner, not a light ground
            edge = rgb.getpixel((12, 60))
            most = max(rgb.getcolors(maxcolors=rgb.width * rgb.height))[1]
            assert all(abs(a - b) <= 3 for a, b in zip(edge, GROUND)), (p, frame, edge)
            assert max(most) < 48, (p, frame, most)


def test_readme_panels_are_dark_in_both_themes():
    """No light variant of a README panel: a <picture> that swaps in a light
    image puts a white card between the dark GIFs in GitHub's light theme."""
    text = open(README, encoding="utf-8").read()
    assert "prefers-color-scheme: light" not in text
    for src in re.findall(r'srcset="([^"]+)"', text):
        assert "docs/media/" not in src or "brand/" in src, f"{src}: media panels have one dark version"
    svgs = [p for p in _readme_images()
            if p.lower().endswith(".svg") and p.startswith("docs/media/") and "/brand/" not in p]
    for p in svgs:
        body = open(os.path.join(ROOT, p), encoding="utf-8").read()
        assert 'fill="#0d1117"' in body, f"{p} does not sit on the dark ground #0d1117"


def test_readme_gifs_open_on_a_finished_screen():
    """GitHub shows frame 0 before a GIF loads and to readers with reduced
    motion, so frame 0 is a finished screen, never an empty terminal: it
    differs from the plain ground across a good share of its rows."""
    Image = pytest.importorskip("PIL.Image")
    for p in _gifs():
        im = Image.open(os.path.join(ROOT, p)).convert("RGB")
        w, h = im.size
        inked = 0
        for y in range(60, h - 30, 4):
            row = [im.getpixel((x, y)) for x in range(30, w - 30, 6)]
            if any(sum(abs(a - b) for a, b in zip(px, GROUND)) > 120 for px in row):
                inked += 1
        rows = len(range(60, h - 30, 4))
        assert inked > rows // 3, f"{p} frame 0 is mostly empty ({inked}/{rows} rows inked)"
