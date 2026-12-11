#!/usr/bin/env python3
"""Put recorded frames into the one window frame every README animation shares.

Every GIF in the README goes through this file, so they share one look: the
report's dark ground, a 1 px border, 12 px corners, a title bar with three
graphite dots and a muted label, 24 px padding, one width (1200 px).
Colours come from src/hotato/theme.py, the palette hotato.dev and the HTML
report use.

    frame.py --gif build/hero.gif --label terminal --poster-last 3500 --out docs/media/hotato-check-demo.gif
    frame.py --frames DIR --label report.html --out docs/media/hotato-report-drawer.gif

--gif FILE   the GIF a vhs tape wrote (lossless for terminal colours)
--frames DIR PNG frames plus DIR/frames.json: [[file, milliseconds], ...]

Identical consecutive frames are merged into one longer frame. The GIF is
encoded with one shared palette; corners are transparent.
Needs Pillow; the label font is Spline Sans Mono when installed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFont

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(REPO, "src"))
from hotato import theme  # noqa: E402

WIDTH = 1200
PAD = 24
BAR = 44
RADIUS = 12


def font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        path = subprocess.run(["fc-match", "-f", "%{file}", "Spline Sans Mono"],
                              capture_output=True, text=True, check=True).stdout
        if "pline" in path.lower():
            return ImageFont.truetype(path, size)
    except (OSError, subprocess.CalledProcessError):
        pass
    return ImageFont.load_default()


def rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def chrome(content_h: int, label: str) -> tuple[Image.Image, Image.Image]:
    """The window (RGBA) and its alpha mask, for content of this height."""
    h = BAR + content_h + PAD
    win = Image.new("RGBA", (WIDTH, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(win)
    d.rounded_rectangle((0, 0, WIDTH - 1, h - 1), RADIUS, fill=rgb(theme.GROUND),
                        outline=rgb(theme.BORDER), width=1)
    for i in range(3):
        cx, cy = PAD + 4 + i * 20, BAR // 2
        d.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=rgb(theme.BORDER))
    f = font(14)
    tw = d.textlength(label, font=f)
    d.text(((WIDTH - tw) / 2, BAR / 2), label, font=f, fill=rgb(theme.MUTED), anchor="lm")
    return win, win.getchannel("A")


def load(args: argparse.Namespace) -> list[tuple[Image.Image, int]]:
    if args.gif:
        gif = Image.open(args.gif)
        out = []
        for i in range(gif.n_frames):
            gif.seek(i)
            out.append((gif.convert("RGB"), int(gif.info.get("duration", 50))))
        return out
    with open(os.path.join(args.frames, "frames.json")) as fh:
        return [(Image.open(os.path.join(args.frames, f)).convert("RGB"), ms)
                for f, ms in json.load(fh)]


def merge(frames: list[tuple[Image.Image, int]]) -> list[tuple[Image.Image, int]]:
    out: list[tuple[Image.Image, int]] = []
    for im, ms in frames:
        if out and out[-1][0].size == im.size and not ImageChops.difference(out[-1][0], im).getbbox():
            out[-1] = (out[-1][0], out[-1][1] + ms)
        else:
            out.append((im, ms))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--gif")
    src.add_argument("--frames")
    ap.add_argument("--label", default="terminal")
    ap.add_argument("--hold", type=int, default=0, help="extra ms on the last frame")
    ap.add_argument("--poster-last", type=int, default=0, metavar="MS",
                    help="open on the finished screen, held MS: GitHub shows frame 0 "
                         "before the GIF loads and to readers who turn motion off")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    frames = merge(load(args))
    if not frames:
        raise SystemExit("no frames")
    if args.hold:
        frames[-1] = (frames[-1][0], frames[-1][1] + args.hold)
    if args.poster_last and len(frames) > 1:
        # The finished screen moves to the front; the loop ends on the frame
        # before it, so it plays once per loop, not twice in a row.
        frames = [(frames[-1][0], args.poster_last)] + frames[:-1]
    cw = WIDTH - 2 * PAD
    first = frames[0][0]
    content_h = round(first.height * cw / first.width)
    win, mask = chrome(content_h, args.label)
    composed = []
    for im, ms in frames:
        if im.width != cw:
            im = im.resize((cw, round(im.height * cw / im.width)), Image.LANCZOS)
        im = im.crop((0, 0, cw, content_h))
        # vhs's own GIF palette lands a shade off the ground; snap those
        # near-ground pixels so content and window read as one surface.
        solid = Image.new("RGB", im.size, rgb(theme.GROUND))
        r, g, b = ImageChops.difference(im, solid).split()
        near = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v <= 4 else 0)
        im.paste(solid, mask=near)
        canvas = win.convert("RGB")
        canvas.paste(im, (PAD, BAR))
        composed.append((canvas, ms))
    # One palette for the whole animation (255 colours + 1 transparent for the
    # corners), so unchanged pixels stay identical and Pillow writes only the
    # changed rectangle of each frame.
    sample = [composed[0][0], composed[len(composed) // 2][0], composed[-1][0]]
    sheet = Image.new("RGB", (WIDTH, sum(c.height for c in sample)))
    y = 0
    for c in sample:
        sheet.paste(c, (0, y))
        y += c.height
    pal = sheet.quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    corners = Image.eval(mask, lambda a: 255 if a < 128 else 0)
    out = []
    for canvas, _ms in composed:
        q = canvas.quantize(palette=pal, dither=Image.Dither.NONE)
        q.paste(255, mask=corners)
        out.append(q)
    # Pillow's palette lookup is approximate; pin the entries the ground and the
    # border land on to their exact values, so every GIF shares one ground.
    entries = out[0].getpalette()[:768]
    entries += [0] * (768 - len(entries))
    for colour in (theme.GROUND, theme.BORDER):
        idx = Image.new("RGB", (1, 1), rgb(colour)).quantize(
            palette=pal, dither=Image.Dither.NONE).getpixel((0, 0))
        entries[3 * idx:3 * idx + 3] = list(rgb(colour))
    for q in out:
        q.putpalette(entries)
    out[0].save(args.out, save_all=True, append_images=out[1:], loop=0,
                duration=[ms for _c, ms in composed], transparency=255,
                disposal=1, optimize=False)
    print(f"{args.out}: {len(frames)} frames, {os.path.getsize(args.out) // 1024} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
