"""The designs ("looks") of the Non-AI picture Shorts: background, colours, picture card, label colours and moves.

Saurabh (31 Dec 2026): the videos "look the same, add variation". Every auto video takes one of these looks in
turn, so videos next to each other never share a design. "bold" is the look of 21 Dec 2026 and stays the one the
Non-AI Video tab uses. Everything is drawn here with Pillow: no outside pictures, no cost.
The brand strips (logo, website, WhatsApp number) are the same in every look; slideshow.py draws them.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable

from PIL import Image, ImageDraw, ImageFilter

INK = (20, 24, 30)
WHITE = (255, 255, 255)
YELLOW = (255, 214, 0)
RGB = tuple[int, int, int]


@dataclass(frozen=True)
class Look:
    key: str
    name: str
    palettes: tuple                       # (top, bottom, accent) per picture, used in turn
    paint: Callable                       # (size, (top, bottom, accent), seed) -> background picture
    ink: RGB = WHITE                      # headline
    stroke: tuple = (0, 0, 0, 120)        # headline outline; alpha 0 = none
    spec: Callable = lambda pal: (INK, YELLOW)            # label of line 2: (text, background)
    detail: tuple = (WHITE, (0, 0, 0, 150))               # label of line 3: (text, background)
    border: Callable = lambda pal: None   # colour of the line round the picture card, None = no line
    radius: int = 40                      # corners of the picture card
    tilt: float = 0.0                     # picture card turned by this many degrees, left and right in turn
    above: bool = False                   # text above the picture (else below)
    motions: tuple = ("zoom_in", "pan_right", "zoom_out", "pan_left")
    transitions: tuple = ("slide_left", "flash", "slide_up", "zoom")


def gradient(size: tuple[int, int], top, bottom, diagonal: bool = True) -> Image.Image:
    """A smooth colour gradient, made small and stretched (cheap)."""
    w, h = max(2, size[0] // 8), max(2, size[1] // 8)
    g = Image.new("RGB", (w, h))
    px = g.load()
    for y in range(h):
        for x in range(w):
            p = (y / (h - 1)) * 0.8 + (x / (w - 1)) * 0.2 if diagonal else y / (h - 1)
            px[x, y] = tuple(int(a + (b - a) * p) for a, b in zip(top, bottom))
    return g.resize(size, Image.BILINEAR)


def decorate(bg: Image.Image, seed: int) -> Image.Image:
    """Big soft light circles and a few diagonal stripes, so the colour is not flat."""
    w, h = bg.size
    layer = Image.new("L", (w // 4, h // 4), 0)
    d = ImageDraw.Draw(layer)
    spots = [(0.85, 0.12, 0.38), (0.1, 0.55, 0.3), (0.9, 0.9, 0.42), (0.2, 0.05, 0.2)]
    for k, (cx, cy, r) in enumerate(spots):
        cx = (cx + 0.13 * seed * (k + 1)) % 1.0
        R = r * w / 4
        d.ellipse((cx * w / 4 - R, cy * h / 4 - R, cx * w / 4 + R, cy * h / 4 + R), fill=70 - k * 10)
    layer = layer.filter(ImageFilter.GaussianBlur(10)).resize((w, h), Image.BILINEAR)
    out = Image.composite(Image.new("RGB", (w, h), WHITE), bg, layer.point(lambda v: v // 2))
    stripes = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(stripes)
    for k in range(-2, 9):
        x = k * 220 + (seed % 3) * 60
        d.polygon([(x, h), (x + 90, h), (x + 90 + h * 0.45, 0), (x + h * 0.45, 0)], fill=22)
    return Image.composite(Image.new("RGB", (w, h), WHITE), out, stripes)


def _bold(size, pal, seed):
    return decorate(gradient(size, pal[0], pal[1]), seed)


def _glow(size, spots, blur: int = 14) -> Image.Image:
    """A soft light mask: spots are (x, y, radius, strength) as parts of the width and height."""
    w, h = size[0] // 8, size[1] // 8
    m = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(m)
    for x, y, r, v in spots:
        R = r * w
        d.ellipse((x * w - R, y * h - R, x * w + R, y * h + R), fill=v)
    return m.filter(ImageFilter.GaussianBlur(blur)).resize(size, Image.BILINEAR)


def _grid(im: Image.Image, colour, step: int, width: int, strength: int) -> Image.Image:
    m = Image.new("L", im.size, 0)
    d = ImageDraw.Draw(m)
    for x in range(step // 2, im.width, step):
        d.line((x, 0, x, im.height), fill=strength, width=width)
    for y in range(step // 2, im.height, step):
        d.line((0, y, im.width, y), fill=strength, width=width)
    im.paste(colour, (0, 0), m)
    return im


def _neon(size, pal, seed):
    im = gradient(size, pal[0], pal[1])
    side = 0.12 if seed % 2 else 0.88
    im.paste(pal[2], (0, 0), _glow(size, [(side, 0.2, 0.42, 120), (1 - side, 0.85, 0.5, 90)], 22))
    return _grid(im, pal[2], 116, 2, 46)


def _clean(size, pal, seed):
    im = gradient(size, pal[0], pal[1], diagonal=False)
    w, h = size
    d = ImageDraw.Draw(im)
    left = seed % 2 == 0
    cx = w * (0.18 if left else 0.82)
    R = w * 0.62
    d.ellipse((cx - R, h * 0.3 - R, cx + R, h * 0.3 + R), fill=tuple(int(c + (255 - c) * 0.5) for c in pal[2]))   # pale: dark text stays easy to read
    soft = tuple(int(c + (255 - c) * 0.72) for c in pal[2])
    R2 = w * 0.2
    cx2, cy2 = w * (0.92 if left else 0.08), h * 0.93
    d.ellipse((cx2 - R2, cy2 - R2, cx2 + R2, cy2 + R2), fill=soft)
    return im


def _blueprint(size, pal, seed):
    im = gradient(size, pal[0], pal[1])
    _grid(im, WHITE, 44, 1, 34)
    _grid(im, WHITE, 220, 3, 46)
    d = ImageDraw.Draw(im)
    w, h = size
    m = 74
    for x, y, sx, sy in ((m, m, 1, 1), (w - m, m, -1, 1), (m, h - m, 1, -1), (w - m, h - m, -1, -1)):   # corner marks
        d.line((x, y, x + sx * 90, y), fill=pal[2], width=6)
        d.line((x, y, x, y + sy * 90), fill=pal[2], width=6)
    return im


def _poster(size, pal, seed):
    w, h = size
    im = Image.new("RGB", size, pal[0])
    rays = Image.new("RGB", size, pal[1])
    m = Image.new("L", size, 0)
    d = ImageDraw.Draw(m)
    cx, cy, far = w / 2, h * 0.36, w + h
    for k in range(0, 24, 2):   # sun rays behind the picture
        a, b = (math.radians(15 * (k + j) + (seed % 2) * 7) for j in (0, 1))
        d.polygon([(cx, cy), (cx + far * math.cos(a), cy + far * math.sin(a)),
                   (cx + far * math.cos(b), cy + far * math.sin(b))], fill=255)
    im.paste(rays, (0, 0), m)
    d = ImageDraw.Draw(im)
    for y0 in (h - 96,):   # warning tape along the bottom edge
        d.rectangle((0, y0, w, y0 + 96), fill=INK)
        for x in range(-100, w + 100, 120):
            d.polygon([(x, y0 + 96), (x + 60, y0 + 96), (x + 124, y0), (x + 64, y0)], fill=pal[2])
    return im


def _split(size, pal, seed):
    w, h = size
    im = Image.new("RGB", size, pal[0])
    d = ImageDraw.Draw(im)
    a, b = (0.62, 0.40) if seed % 2 else (0.40, 0.62)
    d.polygon([(0, h * a), (w, h * b), (w, h), (0, h)], fill=pal[1])
    d.polygon([(0, h * a - 26), (w, h * b - 26), (w, h * b), (0, h * a)], fill=pal[2])
    dots = Image.new("L", size, 0)
    dd = ImageDraw.Draw(dots)
    for y in range(40, int(h * 0.3), 52):
        for x in range(40, w, 52):
            dd.ellipse((x - 6, y - 6, x + 6, y + 6), fill=50)
    im.paste(WHITE, (0, 0), dots)
    return im


LOOKS: dict[str, Look] = {x.key: x for x in (
    Look("bold", "Bright colours", (
        ((255, 94, 20), (255, 166, 0), YELLOW), ((0, 98, 230), (0, 190, 255), YELLOW),
        ((122, 40, 220), (224, 40, 140), YELLOW), ((0, 150, 110), (0, 205, 150), YELLOW),
        ((220, 30, 60), (255, 110, 70), YELLOW), ((0, 120, 140), (0, 190, 200), YELLOW)),
        _bold, motions=("zoom_in", "pan_right", "zoom_out", "pan_up", "pan_left", "zoom_in_up")),
    Look("neon", "Dark neon", (
        ((8, 10, 28), (22, 18, 56), (0, 229, 255)), ((16, 8, 30), (44, 12, 52), (255, 64, 180)),
        ((6, 18, 20), (10, 38, 36), (120, 255, 90)), ((20, 12, 6), (48, 24, 10), (255, 150, 30))),
        _neon, stroke=(0, 0, 0, 160), spec=lambda p: (INK, p[2]), detail=(WHITE, (255, 255, 255, 40)),
        border=lambda p: p[2], above=True, transitions=("circle", "zoom", "slide_right", "slide_up")),
    Look("clean", "Clean white", (
        ((250, 251, 253), (232, 238, 246), (255, 122, 60)), ((250, 253, 251), (228, 243, 236), (0, 166, 125)),
        ((251, 250, 255), (236, 232, 250), (104, 82, 230)), ((255, 251, 246), (248, 236, 222), (0, 122, 204))),
        _clean, ink=INK, stroke=(0, 0, 0, 0), spec=lambda p: (WHITE, tuple(int(c * 0.72) for c in p[2])),
        detail=(INK, (20, 24, 30, 24)), radius=70, transitions=("slide_right", "circle", "slide_left", "slide_down")),
    Look("blueprint", "Blueprint", (
        ((6, 44, 104), (12, 84, 168), (255, 214, 0)), ((10, 60, 74), (12, 108, 122), (255, 176, 60)),
        ((34, 36, 92), (62, 64, 150), (110, 236, 255))),
        _blueprint, stroke=(0, 0, 0, 90), spec=lambda p: (INK, p[2]), detail=(WHITE, (0, 0, 0, 120)),
        border=lambda p: WHITE, radius=6, transitions=("slide_up", "slide_left", "slide_down", "slide_right"),
        motions=("zoom_out", "pan_left", "zoom_in", "pan_right")),
    Look("poster", "Yellow poster", (
        ((255, 206, 0), (255, 186, 0), (255, 206, 0)), ((255, 138, 30), (255, 118, 10), (255, 206, 0)),
        ((250, 246, 236), (240, 232, 212), (255, 206, 0))),
        _poster, ink=INK, stroke=(0, 0, 0, 0), spec=lambda p: (YELLOW, INK), detail=(INK, (255, 255, 255, 215)),
        border=lambda p: INK, radius=14, tilt=3.0, transitions=("zoom", "slide_left", "zoom", "slide_up"),
        motions=("zoom_in", "zoom_out", "pan_right", "pan_left")),
    Look("split", "Two colours", (
        ((226, 33, 78), (28, 32, 66), WHITE), ((0, 128, 120), (18, 38, 54), (255, 214, 0)),
        ((88, 56, 214), (24, 20, 60), (255, 120, 180)), ((0, 92, 200), (12, 26, 58), (255, 150, 30))),
        _split, spec=lambda p: (p[0], WHITE), detail=(WHITE, (0, 0, 0, 110)), radius=60, above=True,
        transitions=("slide_left", "circle", "slide_right", "zoom")),
)}
KEYS = list(LOOKS)
DEFAULT = "bold"


def get(key: str) -> Look:
    return LOOKS.get(key or "", LOOKS[DEFAULT])
