"""Non-AI picture Shorts: turn a few pictures into a bright vertical 1080x1920 video with fast moves, pop-in text,
flashes and slide changes, the brand strips, music and (when given) a voice-over. Pillow draws the frames and
ffmpeg encodes them: no Claude, no HeyGen, no cost.

It runs as its own low-priority process so the dashboard and WhatsApp replies stay quick on the 1 CPU server:
    python -m agent.slideshow job.json
job.json: {"out", "progress", "slides": [{"path", "lines": [3 strings], "length"?, "voice"?: wav}],
           "per", "music", "phone", "website", "shift", "lang", "end"?, "voice_end"?: wav, "tempo"?}
The progress file gets a number from 0 to 100 while it works.

Look (Saurabh, 21 Dec 2026: "a bit dull"): bold colour backgrounds that change every picture, the picture on a
white card, line 1 big and white, line 2 as ONE big spec in a yellow label, line 3 a small detail, quick moves,
a progress bar, and a strong green WhatsApp end card with the number big.
Layout:
  top strip      white: logo left, website right, colour line under it
  middle         colour background + picture card (moving), the 3 lines below the card
  bottom strip   dark: WhatsApp / Call and the number
  end card       last 2 to 4 seconds: "Order on WhatsApp" (in the video's language), the number and the website
Text in Indian languages: Poppins has Hindi/Marathi letters; other scripts use Noto Sans, with English words in
Poppins in the same line (product names and sizes stay in English).
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from . import lang as langs

BRAND = Path(__file__).parent / "static" / "brand"
LOGO = BRAND / "logo.png"
FONT_REG = BRAND / "Poppins-Regular.ttf"
FONT_MED = BRAND / "Poppins-Medium.ttf"
FONT_SEMI = BRAND / "Poppins-SemiBold.ttf"
FONT_BOLD = BRAND / "Poppins-Bold.ttf"
FONT_BLACK = BRAND / "Poppins-ExtraBold.ttf"

W, H = 1080, 1920
FPS = 30
TOP_H = 150
BOTTOM_H = 160
MID_Y = TOP_H
MID_H = H - TOP_H - BOTTOM_H          # 1610
OVERSCAN = 1.16                       # the scene is drawn bigger so it can zoom and pan without going soft
MAX_SECONDS = 30.0                    # Saurabh: no video longer than 30 seconds
SAFE_TOTAL = 29.6                     # what we aim for, so rounding never passes 30
END_SECONDS = 2.0                     # contact card at the end (longer when the closing line is spoken)
END_MAX = 4.0
MIN_PER = 2.0                         # seconds per picture at the least
MAX_PICTURES = 12
TRANSITION = 0.32                     # seconds a slide or flash transition takes (quick)
VOICE_LEAD = 0.2                      # the voice starts this long after its picture appears
MAX_TEMPO = 1.3                       # voice may be sped up this much to fit 30 seconds

INK = (20, 24, 30)
ACCENT = (43, 95, 142)
BAR = (22, 26, 30)
BAR_SUB = (190, 200, 210)
WA_GREEN = (37, 211, 102)
WA_DARK = (7, 94, 84)
SPEC_BG = (255, 214, 0)              # the big spec label
WHITE = (255, 255, 255)

# bold background pairs (top colour, bottom colour); a new one for every picture
PALETTE = [
    ((255, 94, 20), (255, 166, 0)),      # orange
    ((0, 98, 230), (0, 190, 255)),       # blue
    ((122, 40, 220), (224, 40, 140)),    # purple to pink
    ((0, 150, 110), (0, 205, 150)),      # green
    ((220, 30, 60), (255, 110, 70)),     # red
    ((0, 120, 140), (0, 190, 200)),      # teal
]
MOTIONS = ("zoom_in", "pan_right", "zoom_out", "pan_up", "pan_left", "zoom_in_up")
TRANSITIONS = ("slide_left", "flash", "slide_up", "zoom")


def font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return _font(str(path), int(size))


_fonts: dict = {}


def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    key = (path, size)
    if key not in _fonts:
        _fonts[key] = ImageFont.truetype(path, size)
    return _fonts[key]


def timing(n: int, per: float) -> tuple[float, float]:
    """Seconds per picture and total length, never over 30 seconds."""
    n = max(1, n)
    per = max(MIN_PER, min(float(per or 4), (MAX_SECONDS - END_SECONDS) / n))
    return per, round(n * per + END_SECONDS, 2)


def fit_lengths(per: float, clips: list[float | None], end_clip: float | None = None,
                limit: float = SAFE_TOTAL) -> tuple[list[float], float, float]:
    """Seconds for each picture and the end card, and how much to speed the voice up (tempo), so every spoken
    sentence fits its picture and the whole video stays under 30 seconds. clips: voice length per picture or None."""
    n = max(1, len(clips))
    per = max(MIN_PER, min(float(per or 4), (limit - END_SECONDS) / n))
    tempo = 1.0
    while True:
        lengths = [max(per, c / tempo + VOICE_LEAD + 0.3) if c else per for c in clips]
        end = min(END_MAX, max(END_SECONDS, end_clip / tempo + 0.7)) if end_clip else END_SECONDS
        if sum(lengths) + end <= limit or tempo >= MAX_TEMPO:
            break
        tempo = round(min(MAX_TEMPO, tempo + 0.05), 2)
    total = sum(lengths) + end
    if total > limit:   # still too long at the fastest voice: shorten everything evenly (voice is cut at the edge)
        end = END_SECONDS
        k = (limit - end) / sum(lengths)
        lengths = [max(MIN_PER, x * k) for x in lengths]
        if sum(lengths) + end > limit:
            lengths = [(limit - end) / n] * n
    return [round(x, 3) for x in lengths], round(end, 3), tempo


def ease(p: float) -> float:
    p = min(1.0, max(0.0, p))
    return p * p * (3 - 2 * p)


def back_out(p: float) -> float:
    """Overshoots a little and settles: a "pop"."""
    p = min(1.0, max(0.0, p))
    s = 1.9
    p -= 1
    return p * p * ((s + 1) * p + s) + 1


# ---------- text in any of our languages ----------

class Face:
    """A font for one language: Poppins for English (and Hindi/Marathi), Noto Sans for the other Indian scripts,
    switching font inside a line where English words sit between Indian ones."""

    def __init__(self, path: Path, size: int, code: str = "en", bold: bool = True):
        self.latin = font(path, size)
        alt = langs.script_font(code, bold)
        self.indic = font(alt, size) if alt and alt.exists() else None
        self.size = size
        fonts = [self.latin] + ([self.indic] if self.indic else [])
        self.ascent = max(f.getmetrics()[0] for f in fonts)
        self.descent = max(f.getmetrics()[1] for f in fonts)

    def runs(self, text: str) -> list[tuple[str, ImageFont.FreeTypeFont]]:
        if not self.indic:
            return [(text, self.latin)]
        out: list[list] = []
        for ch in text:
            f = self.indic if langs.is_indic_char(ch) else self.latin
            if ch == " " and out:        # a space stays with the run before it
                out[-1][0] += ch
            elif out and out[-1][1] is f:
                out[-1][0] += ch
            else:
                out.append([ch, f])
        return [(t, f) for t, f in out]

    def length(self, text: str) -> float:
        return sum(f.getlength(t) for t, f in self.runs(text))

    @property
    def line_h(self) -> int:
        return int((self.ascent + self.descent) * 1.08)

    def draw(self, d: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, fill, stroke: int = 0,
             stroke_fill=None) -> None:
        """xy = left, top of the line box."""
        x, y = xy
        base = y + self.ascent
        for t, f in self.runs(text):
            d.text((x, base), t, font=f, fill=fill, anchor="ls", stroke_width=stroke, stroke_fill=stroke_fill)
            x += f.getlength(t)


def wrap(face: Face, text: str, width: int, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        test = f"{cur} {w}".strip()
        if face.length(test) <= width or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and face.length(lines[-1] + "…") > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "…"
    return lines


def fit_face(text: str, path: Path, size: int, width: int, smallest: int, code: str = "en",
             max_lines: int = 1) -> Face:
    """The biggest size (down to smallest) where the text fits in max_lines lines of this width."""
    while True:
        f = Face(path, size, code)
        words = text.split()
        longest = max((f.length(w) for w in words), default=0)
        if size <= smallest or (len(wrap(f, text, width, 99)) <= max_lines and longest <= width):
            return f
        size -= 4


def text_block(text: str, face: Face, width: int, max_lines: int, fill, stroke: int = 0, stroke_fill=None,
               align: str = "center") -> Image.Image:
    rows = wrap(face, text, width, max_lines)
    lh = face.line_h
    w = int(max(face.length(r) for r in rows)) + 2 * stroke + 4
    im = Image.new("RGBA", (w, lh * len(rows) + 2 * stroke + 6), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    for i, r in enumerate(rows):
        rw = face.length(r)
        x = stroke + ((w - 2 * stroke - rw) / 2 if align == "center" else 0)
        face.draw(d, (x, stroke + i * lh), r, fill, stroke, stroke_fill)
    return im


# ---------- drawing that happens once ----------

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


def top_strip(website: str) -> Image.Image:
    im = Image.new("RGB", (W, TOP_H), "white")
    d = ImageDraw.Draw(im)
    if LOGO.exists():
        logo = Image.open(LOGO).convert("RGBA")
        logo.thumbnail((500, 98))
        im.paste(logo, (34, (TOP_H - 8 - logo.height) // 2), logo)
    f = Face(FONT_SEMI, 40)
    while f.size > 26 and f.length(website) > 440:
        f = Face(FONT_SEMI, f.size - 2)
    tw = f.length(website)
    f.draw(d, (W - 38 - tw, (TOP_H - 8) / 2 - f.line_h / 2), website, ACCENT)
    stripe = Image.new("RGB", (W, 8))
    for x in range(W):   # left to right: orange, pink, blue
        p = x / (W - 1)
        a, b = ((255, 94, 20), (224, 40, 140)) if p < 0.5 else ((224, 40, 140), (0, 140, 255))
        q = p * 2 if p < 0.5 else p * 2 - 1
        stripe.putpixel((x, 0), tuple(int(u + (v - u) * q) for u, v in zip(a, b)))
    stripe = stripe.crop((0, 0, W, 1)).resize((W, 8))
    im.paste(stripe, (0, TOP_H - 8))
    return im


def wa_badge(size: int) -> Image.Image:
    """A round green badge with a simple phone handset, drawn here (no outside icon)."""
    s = size * 4
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse((0, 0, s - 1, s - 1), fill=WA_GREEN)
    hand = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(hand)
    w = s // 9
    r0 = s * 0.25
    box = (s / 2 - r0, s / 2 - r0, s / 2 + r0, s / 2 + r0)
    d.arc(box, 95, 265, fill="white", width=w)
    for ang in (95, 265):
        a = math.radians(ang)
        cx, cy = s / 2 + (r0 - w / 2) * math.cos(a), s / 2 + (r0 - w / 2) * math.sin(a)
        dx, dy = s * 0.11, s * 0.065
        d.rounded_rectangle((cx - 2, cy - dy, cx + dx, cy + dy), radius=int(dy), fill="white")
    hand = hand.rotate(45, resample=Image.BICUBIC)
    im.alpha_composite(hand)
    return im.resize((size, size), Image.LANCZOS)


def bottom_strip(phone: str) -> Image.Image:
    im = Image.new("RGB", (W, BOTTOM_H), BAR)
    d = ImageDraw.Draw(im)
    badge = wa_badge(96)
    label = "WhatsApp / Call"
    fl = Face(FONT_MED, 34)
    fp = Face(FONT_BOLD, 68)
    while fp.size > 40 and fp.length(phone) > 700:
        fp = Face(FONT_BOLD, fp.size - 2)
    width = badge.width + 28 + max(fl.length(label), fp.length(phone))
    x = int((W - width) / 2)
    im.paste(badge, (x, (BOTTOM_H - badge.height) // 2), badge)
    tx = x + badge.width + 28
    fl.draw(d, (tx, 22), label, BAR_SUB)
    fp.draw(d, (tx, 58), phone, "white")
    return im


CARD_Y = 0.33          # centre of the picture card, as a part of the middle height
CARD_BOX = (900, 820)  # the biggest the picture card gets (before overscan)
TEXT_TOP = 1010        # the lines start here (middle area pixels)


CARD_BOX_PRICE = (860, 640)    # a smaller picture card on slides with a price tag, so the text has room
CARD_Y_PRICE = 0.27
TEXT_TOP_PRICE = 830


def slide_canvas(path: str, colours: tuple, seed: int, compact: bool = False) -> Image.Image:
    """The colour background and the picture on a white card, a little bigger than the middle area.
    compact: the smaller, higher card used when a price tag is shown."""
    box, card_y = (CARD_BOX_PRICE, CARD_Y_PRICE) if compact else (CARD_BOX, CARD_Y)
    cw, ch = round(W * OVERSCAN), round(MID_H * OVERSCAN)
    src = ImageOps.exif_transpose(Image.open(path))
    src.load()
    if src.mode in ("RGBA", "LA", "P"):
        src = src.convert("RGBA")
        bg = Image.new("RGB", src.size, "white")
        bg.paste(src, mask=src.split()[-1])
        src = bg
    src = src.convert("RGB")
    canvas = decorate(gradient((cw, ch), *colours), seed)
    pad = 26
    box_w, box_h = int(box[0] * OVERSCAN) - 2 * pad, int(box[1] * OVERSCAN) - 2 * pad
    fg = src.copy()
    fg.thumbnail((box_w, box_h), Image.LANCZOS)
    if fg.width < box_w * 0.8 and fg.height < box_h * 0.8:   # small picture: grow it
        k = min(box_w * 0.9 / fg.width, box_h * 0.9 / fg.height)
        fg = fg.resize((max(1, int(fg.width * k)), max(1, int(fg.height * k))), Image.LANCZOS)
    card_w, card_h = fg.width + 2 * pad, fg.height + 2 * pad
    x, y = (cw - card_w) // 2, int(ch * card_y - card_h / 2)
    shadow = Image.new("L", (card_w + 100, card_h + 100), 0)
    ImageDraw.Draw(shadow).rounded_rectangle((50, 50, 50 + card_w, 50 + card_h), 40, fill=150)
    shadow = shadow.resize((shadow.width // 4, shadow.height // 4)).filter(ImageFilter.GaussianBlur(6)).resize(shadow.size)
    canvas.paste((0, 0, 0), (x - 50, y - 30), shadow)
    card = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(card).rounded_rectangle((0, 0, card_w - 1, card_h - 1), 40, fill=255)
    canvas.paste(WHITE, (x, y), card)
    canvas.paste(fg, (x + pad, y + pad))
    return canvas


@dataclass
class TextPiece:
    image: Image.Image          # RGBA
    x: int                      # left (centre x when centred)
    y: int
    start: float                # seconds after the slide starts
    anim: str = "rise"          # rise | pop | slide
    dur: float = 0.32
    centred: bool = False
    _cache: dict = field(default_factory=dict)

    def left(self, w: int) -> int:
        return self.x - w // 2 if self.centred else self.x

    def alpha(self, a: float) -> Image.Image:
        key = ("a", round(a, 2))
        if key not in self._cache:
            if len(self._cache) > 60:
                self._cache.clear()
            self._cache[key] = self.image.getchannel("A").point(lambda v: int(v * key[1]))
        return self._cache[key]

    def scaled(self, s: float) -> Image.Image:
        key = ("s", round(s, 2))
        if key not in self._cache:
            if len(self._cache) > 60:
                self._cache.clear()
            w, h = max(1, int(self.image.width * key[1])), max(1, int(self.image.height * key[1]))
            self._cache[key] = self.image.resize((w, h), Image.BILINEAR)
        return self._cache[key]

    def paint(self, mid: Image.Image, local: float) -> None:
        p = (local - self.start) / self.dur
        if p <= 0:
            return
        if p >= 1:
            mid.paste(self.image, (self.left(self.image.width), self.y), self.image)
            return
        if self.anim == "pop":
            s = 0.55 + 0.45 * back_out(p)
            im = self.scaled(s)
            cx = self.left(self.image.width) + self.image.width / 2
            cy = self.y + self.image.height / 2
            a = ease(min(1.0, p * 2.5))
            mask = im.getchannel("A").point(lambda v: int(v * a)) if a < 1 else im
            mid.paste(im, (int(cx - im.width / 2), int(cy - im.height / 2)), mask)
        elif self.anim == "slide":
            e = back_out(p)
            x = int(-self.image.width + (self.left(self.image.width) + self.image.width) * e)
            mid.paste(self.image, (x, self.y), self.image)
        else:
            a = ease(p)
            y = self.y + int(round(40 * (1 - a)))
            mid.paste(self.image, (self.left(self.image.width), y), self.alpha(a))


def label(text: str, face: Face, fg, bg, pad=(34, 14), radius=26, max_w: int = W - 120,
          max_lines: int = 2) -> Image.Image:
    """Text on a rounded colour label."""
    inner = text_block(text, face, max_w - 2 * pad[0], max_lines, fg)
    im = Image.new("RGBA", (inner.width + 2 * pad[0], inner.height + 2 * pad[1]), (0, 0, 0, 0))
    ImageDraw.Draw(im).rounded_rectangle((0, 0, im.width - 1, im.height - 1), radius, fill=bg)
    im.alpha_composite(inner, (pad[0], pad[1]))
    return im


GOLD_TOP, GOLD_BOTTOM, GOLD_INK = (255, 226, 120), (205, 150, 25), (70, 45, 0)
PRICE_INK = (0, 125, 70)


def premium_header() -> Image.Image:
    """A gold PREMIUM banner for the top of a premium product's picture (always in English, like a brand mark)."""
    face = Face(FONT_BLACK, 64)
    text = "PREMIUM"
    tw = int(sum(face.length(ch) for ch in text) + 14 * (len(text) - 1))
    h, side = 112, 58
    im = Image.new("RGBA", (tw + 2 * side + 80, h + 12), (0, 0, 0, 0))
    shadow = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((6, 12, im.width - 1, h + 11), h // 2, fill=(0, 0, 0, 90))
    im.alpha_composite(shadow)
    band = gradient((im.width - 6, h), GOLD_TOP, GOLD_BOTTOM, diagonal=False).convert("RGBA")
    mask = Image.new("L", band.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, band.width - 1, band.height - 1), h // 2, fill=255)
    im.paste(band, (0, 0), mask)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((7, 7, band.width - 8, h - 8), (h - 14) // 2, outline=(255, 248, 215), width=3)
    x = (band.width - tw) // 2
    for ch in text:   # spaced capitals
        face.draw(d, (x, (h - face.line_h) // 2 + 2), ch, GOLD_INK)
        x += int(face.length(ch)) + 14
    for cx in (side - 4, band.width - side + 4):   # a small diamond each side
        cy = h // 2
        d.polygon([(cx, cy - 15), (cx + 13, cy), (cx, cy + 15), (cx - 13, cy)], fill=GOLD_INK)
    return im


def price_tag(price: str) -> Image.Image:
    """'₹183.28 / pc' on a white pill: the amount big and green, the unit smaller."""
    amount, _, unit = price.partition(" / ")
    fa, fu = Face(FONT_BLACK, 92), Face(FONT_BOLD, 52)
    a_img = text_block(amount, fa, W - 300, 1, PRICE_INK)
    u_img = text_block(f"/ {unit}", fu, 300, 1, INK) if unit else None
    gap = 16 if u_img else 0
    inner_w = a_img.width + gap + (u_img.width if u_img else 0)
    im = Image.new("RGBA", (inner_w + 90, a_img.height + 36), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, im.width - 1, im.height - 1), im.height // 2, fill=WHITE + (255,))
    d.rounded_rectangle((6, 6, im.width - 7, im.height - 7), (im.height - 12) // 2, outline=PRICE_INK + (255,), width=4)
    im.alpha_composite(a_img, (45, 18))
    if u_img:
        im.alpha_composite(u_img, (45 + a_img.width + gap, 18 + a_img.height - u_img.height - 8))
    return im


def detail_card(lines: list[str], code: str = "en", price: str = "", premium: bool = False) -> list[TextPiece]:
    """The 3 lines under the picture: line 1 big white headline, line 2 one big spec on a yellow label,
    line 3 a smaller detail, then the price tag when there is one. Empty lines are left out.
    premium: a gold PREMIUM header at the top of the picture."""
    lines = [" ".join((s or "").split())[:80] for s in (list(lines) + ["", "", ""])[:3]]
    price = " ".join((price or "").split())[:24]
    pieces: list[TextPiece] = []
    if premium:
        pieces.append(TextPiece(premium_header(), W // 2, 34, 0.02, "pop", 0.4, centred=True))
    if not any(lines) and not price:
        return pieces
    top = len(pieces)
    y = TEXT_TOP_PRICE if price else TEXT_TOP
    width = W - 110
    small = 0.88 if price else 1.0     # a little smaller text when the price tag needs room
    if lines[0]:
        f = fit_face(lines[0], FONT_BLACK, int(84 * small), width, 54, code, max_lines=2)
        im = text_block(lines[0], f, width, 2, WHITE, stroke=5, stroke_fill=(0, 0, 0, 120))
        pieces.append(TextPiece(im, W // 2, y, 0.08, "pop", 0.38, centred=True))
        y += im.height + 22
    if lines[1]:
        f = fit_face(lines[1], FONT_BLACK, int(96 * small), width - 90, 44 if price else 56, code,
                     max_lines=1 if price else 2)
        im = label(lines[1], f, INK, SPEC_BG + (255,))
        pieces.append(TextPiece(im, W // 2, y, 0.38, "slide", 0.42, centred=True))
        y += im.height + 22
    if lines[2]:
        f = fit_face(lines[2], FONT_SEMI, 50, width - 70, 36 if price else 38, code, max_lines=1 if price else 2)
        im = label(lines[2], f, WHITE, (0, 0, 0, 150), pad=(28, 10), radius=22)
        pieces.append(TextPiece(im, W // 2, y, 0.7, "rise", 0.32, centred=True))
        y += im.height
    if price:
        y += 24
        im = price_tag(price)
        pieces.append(TextPiece(im, W // 2, y, 0.95, "pop", 0.4, centred=True))
        y += im.height
    over = y - (MID_H - 40)
    if over > 0:   # very long lines: move the block up into the picture card's bottom edge
        for p in pieces[top:]:
            p.y -= over
    return pieces


def end_card(phone: str, website: str, code: str = "en") -> tuple[Image.Image, list[TextPiece]]:
    bg = decorate(gradient((W, MID_H), (18, 170, 90), WA_DARK), 3)
    pieces = []
    y = 250
    if LOGO.exists():
        logo = Image.open(LOGO).convert("RGBA")
        logo.thumbnail((620, 170))
        card = Image.new("RGBA", (logo.width + 90, logo.height + 60), (0, 0, 0, 0))
        ImageDraw.Draw(card).rounded_rectangle((0, 0, card.width - 1, card.height - 1), 36, fill=WHITE + (255,))
        card.alpha_composite(logo, (45, 30))
        pieces.append(TextPiece(card, W // 2, y, 0.0, "pop", 0.35, centred=True))
        y += card.height + 120
    cta = langs.CTA.get(code, langs.CTA["en"])
    f = fit_face(cta, FONT_BLACK, 92, W - 120, 56, code, max_lines=2)
    im = text_block(cta, f, W - 120, 2, WHITE, stroke=4, stroke_fill=(0, 60, 40, 140))
    pieces.append(TextPiece(im, W // 2, y, 0.12, "pop", 0.35, centred=True))
    y += im.height + 50
    badge = wa_badge(104)
    fp = Face(FONT_BLACK, 112)
    while fp.size > 60 and fp.length(phone) + 150 > W - 120:
        fp = Face(FONT_BLACK, fp.size - 4)
    num = text_block(phone, fp, W, 1, WA_DARK)
    pill = Image.new("RGBA", (num.width + badge.width + 110, max(num.height, badge.height) + 50), (0, 0, 0, 0))
    ImageDraw.Draw(pill).rounded_rectangle((0, 0, pill.width - 1, pill.height - 1), pill.height // 2, fill=WHITE + (255,))
    pill.alpha_composite(badge, (34, (pill.height - badge.height) // 2))
    pill.alpha_composite(num, (34 + badge.width + 24, (pill.height - num.height) // 2 + 4))
    pieces.append(TextPiece(pill, W // 2, y, 0.3, "pop", 0.4, centred=True))
    y += pill.height + 60
    fw = Face(FONT_BOLD, 58)
    im = text_block(website, fw, W - 120, 1, WHITE)
    pieces.append(TextPiece(im, W // 2, y, 0.5, "rise", 0.3, centred=True))
    y += im.height + 30
    sub = langs.CTA_SUB.get(code, langs.CTA_SUB["en"])
    fs = fit_face(sub, FONT_SEMI, 44, W - 160, 32, code)
    im = label(sub, fs, WHITE, (0, 0, 0, 90), pad=(26, 10), radius=20)
    pieces.append(TextPiece(im, W // 2, y, 0.65, "rise", 0.3, centred=True))
    return bg, pieces


# ---------- per frame ----------

def motion_window(kind: str, p: float) -> tuple[float, float, float]:
    """Centre (0..1 of the canvas) and zoom for one moment of a slide. zoom 1 = whole canvas, OVERSCAN = 1:1."""
    p = ease(p) * 0.6 + p * 0.4          # keeps moving all the time (no slow ease at the ends)
    z0, z1 = 1.0, OVERSCAN
    if kind == "punch_in":   # the opening: most of the zoom in the first moment, then a slow push
        q = ease(min(1.0, p * 4)) * 0.7 + p * 0.3
        return 0.5, 0.5, z0 + (z1 - z0) * q
    if kind == "zoom_in":
        return 0.5, 0.5, z0 + (z1 - z0) * p
    if kind == "zoom_out":
        return 0.5, 0.45, z1 - (z1 - z0) * p
    if kind == "zoom_in_up":
        return 0.5, 0.5 - 0.06 * p, z0 + (z1 - z0) * p
    z = OVERSCAN
    span = (1 - 1 / z) / 2
    if kind == "pan_right":
        return 0.5 - span + 2 * span * p, 0.5, z
    if kind == "pan_left":
        return 0.5 + span - 2 * span * p, 0.5, z
    if kind == "pan_up":
        return 0.5, 0.5 + span - 2 * span * p, z
    return 0.5, 0.5, 1.0


def view(canvas: Image.Image, kind: str, p: float, extra: float = 1.0) -> Image.Image:
    cx, cy, z = motion_window(kind, p)
    z = min(OVERSCAN * 1.2, z * extra)
    cw, ch = canvas.size
    ww, wh = cw / z, ch / z
    x0 = min(max(cx * cw - ww / 2, 0), cw - ww)
    y0 = min(max(cy * ch - wh / 2, 0), ch - wh)
    return canvas.transform((W, MID_H), Image.AFFINE, (ww / W, 0, x0, 0, wh / MID_H, y0), resample=Image.BILINEAR)


@dataclass
class Slide:
    canvas: Image.Image | None
    motion: str
    pieces: list[TextPiece]
    start: float
    length: float
    still: Image.Image | None = None     # end card background (does not move)
    pulse: TextPiece | None = None       # end card: the number gently pulses

    def frame(self, t: float, punch: float = 1.0) -> Image.Image:
        local = t - self.start
        if self.still is not None:
            mid = self.still.copy()
        else:
            mid = view(self.canvas, self.motion, local / self.length, punch)
        for piece in self.pieces:
            if piece is self.pulse and local > piece.start + piece.dur:
                s = 1 + 0.04 * math.sin((local - piece.start - piece.dur) * 2 * math.pi * 1.6)
                im = piece.scaled(s)
                cx = piece.left(piece.image.width) + piece.image.width / 2
                mid.paste(im, (int(cx - im.width / 2), int(piece.y + piece.image.height / 2 - im.height / 2)), im)
            else:
                piece.paint(mid, local)
        return mid


WHITE_MID = None


def flash(mid: Image.Image, a: float) -> Image.Image:
    global WHITE_MID
    if a <= 0.01:
        return mid
    if WHITE_MID is None:
        WHITE_MID = Image.new("RGB", (W, MID_H), "white")
    return Image.blend(mid, WHITE_MID, min(1.0, a))


def compose(slides: list[Slide], t: float) -> Image.Image:
    """The middle area at time t, with the transition between two slides when t is near a boundary."""
    i = max(0, min(len(slides) - 1, next((k for k, s in enumerate(slides) if t < s.start + s.length), len(slides) - 1)))
    cur = slides[i]
    half = TRANSITION / 2
    if i == 0 and t < 0.3:                                 # opening flash
        return flash(cur.frame(t), 1 - t / 0.3)
    if i + 1 < len(slides) and t > cur.start + cur.length - half:
        nxt, kind = slides[i + 1], TRANSITIONS[i % len(TRANSITIONS)]
        a_slide, b_slide, p = cur, nxt, (t - (cur.start + cur.length - half)) / TRANSITION
    elif i > 0 and t < cur.start + half:
        kind = TRANSITIONS[(i - 1) % len(TRANSITIONS)]
        a_slide, b_slide, p = slides[i - 1], cur, (t - (cur.start - half)) / TRANSITION
    else:
        return cur.frame(t)
    if b_slide.still is not None:
        kind = "flash"
    if kind == "flash":   # quick white flash: out to white, in from white
        if p < 0.5:
            return flash(a_slide.frame(t), p / 0.5)
        return flash(b_slide.frame(t), (1 - p) / 0.5)
    if kind == "zoom":    # punch: the old one zooms in fast, the new one lands from a little zoomed
        if p < 0.5:
            return flash(a_slide.frame(t, 1 + 0.25 * ease(p / 0.5)), 0.5 * p)
        return b_slide.frame(t, 1 + 0.12 * (1 - ease((p - 0.5) / 0.5)))
    e = ease(p)
    a, b = a_slide.frame(t), b_slide.frame(t)
    out = Image.new("RGB", (W, MID_H))
    if kind == "slide_up":
        off = int(round(MID_H * e))
        out.paste(a, (0, -off))
        out.paste(b, (0, MID_H - off))
    else:
        off = int(round(W * e))
        out.paste(a, (-off, 0))
        out.paste(b, (W - off, 0))
    return out


def progress_bar(mid: Image.Image, t: float, total: float) -> None:
    d = ImageDraw.Draw(mid)
    d.rectangle((0, 0, W, 9), fill=(0, 0, 0))
    d.rectangle((0, 0, int(W * min(1.0, t / total)), 9), fill=SPEC_BG)


def ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def lengths_of(job: dict) -> tuple[list[float], float]:
    items = job["slides"][:MAX_PICTURES]
    if all(it.get("length") for it in items):
        return [float(it["length"]) for it in items], float(job.get("end") or END_SECONDS)
    per, _ = timing(len(items), job.get("per", 4))
    return [per] * len(items), END_SECONDS


def build(job: dict) -> list[Slide]:
    items = job["slides"][:MAX_PICTURES]
    code = langs.valid(job.get("lang") or "en")
    lengths, end = lengths_of(job)
    shift = int(job.get("shift") or 0)      # auto videos start the moves and colours at a different place each time
    slides, at = [], 0.0
    for k, it in enumerate(items):
        colours = PALETTE[(k + shift) % len(PALETTE)]
        slides.append(Slide(slide_canvas(it["path"], colours, k + shift, compact=bool(it.get("price"))),
                            MOTIONS[(k + shift) % len(MOTIONS)],
                            detail_card(it.get("lines") or [], code, it.get("price") or "", bool(it.get("premium"))),
                            at, lengths[k]))
        if k == 0 and job.get("hook"):   # strong first 2 seconds: quick punch-in, every line up within 0.6 s
            first = slides[-1]
            first.motion = "punch_in"
            for piece in first.pieces:
                piece.start = round(piece.start * 0.4, 3)
                piece.dur = min(piece.dur, 0.3)
        at += lengths[k]
    bg, pieces = end_card(job.get("phone") or "93155 45821", job.get("website") or "www.arambhika.com", code)
    slides.append(Slide(None, "", pieces, at, end, still=bg, pulse=pieces[-3] if len(pieces) >= 3 else None))
    return slides


def total_of(job: dict) -> float:
    lengths, end = lengths_of(job)
    return round(sum(lengths) + end, 2)


def audio_args(job: dict, slides: list[Slide], total: float) -> list[str]:
    """ffmpeg inputs and filters for the music and the voice-over (music gets quieter while the voice speaks)."""
    args: list[str] = []
    filters: list[str] = []
    n_in = 1
    music = job.get("music") or ""
    m_label = ""
    if music and Path(music).exists():
        args += ["-stream_loop", "-1", "-i", music]
        fade = max(0.0, total - 1.5)
        filters.append(f"[{n_in}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                       f"afade=t=in:d=0.3,afade=t=out:st={fade:.2f}:d=1.5,volume=0.9[m]")
        m_label = "[m]"
        n_in += 1
    tempo = max(1.0, min(MAX_TEMPO, float(job.get("tempo") or 1.0)))
    clips = []   # (path, start seconds, longest seconds)
    for s, it in zip(slides, job["slides"][:MAX_PICTURES]):
        if it.get("voice") and Path(it["voice"]).exists():
            clips.append((it["voice"], s.start + VOICE_LEAD, s.length - VOICE_LEAD - 0.08))
    end_voice = job.get("voice_end")
    if end_voice and Path(end_voice).exists():
        clips.append((end_voice, slides[-1].start + 0.25, slides[-1].length - 0.3))
    v_labels = []
    for k, (path, at, longest) in enumerate(clips):
        args += ["-i", path]
        ms = int(at * 1000)
        tempo_f = f"atempo={tempo:.3f}," if tempo > 1.001 else ""
        filters.append(f"[{n_in}:a]aformat=sample_rates=44100:channel_layouts=stereo,{tempo_f}"
                       f"atrim=0:{max(0.3, longest):.3f},afade=t=out:st={max(0.0, longest - 0.12):.3f}:d=0.12,"
                       f"adelay={ms}:all=1,volume=1.5[v{k}]")
        v_labels.append(f"[v{k}]")
        n_in += 1
    if not m_label and not v_labels:
        return []
    if v_labels:
        filters.append("".join(v_labels) + f"amix=inputs={len(v_labels)}:normalize=0:duration=longest[vo]")
        if m_label:
            filters.append("[vo]asplit=2[vo1][vo2]")
            filters.append("[m][vo1]sidechaincompress=threshold=0.015:ratio=8:attack=15:release=400:makeup=1[md]")
            filters.append("[md][vo2]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.95[a]")
        else:
            filters.append("[vo]apad,alimiter=limit=0.95[a]")
    else:
        filters.append("[m]anull[a]")
    return args + ["-filter_complex", ";".join(filters), "-map", "0:v", "-map", "[a]", "-c:a", "aac", "-b:a", "160k"]


def render(job: dict) -> None:
    progress = Path(job["progress"]) if job.get("progress") else None

    def say(pct: float) -> None:
        if progress:
            progress.write_text(str(int(pct)))

    say(1)
    if not job.get("slides"):
        raise ValueError("No pictures")
    total = total_of(job)
    slides = build(job)
    say(5)
    frame = Image.new("RGB", (W, H))
    frame.paste(top_strip(job.get("website") or "www.arambhika.com"), (0, 0))
    frame.paste(bottom_strip(job.get("phone") or "93155 45821"), (0, H - BOTTOM_H))
    out = Path(job["out"])
    tmp = out.with_suffix(".part.mp4")
    cmd = [ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-"]
    cmd += audio_args(job, slides, total)
    cmd += ["-t", f"{total:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
            "-r", str(FPS), "-movflags", "+faststart", str(tmp)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    frames = int(round(total * FPS))
    try:
        for n in range(frames):
            t = n / FPS
            mid = compose(slides, t)
            progress_bar(mid, t, total)
            frame.paste(mid, (0, MID_Y))
            proc.stdin.write(frame.tobytes())
            if n % 15 == 0:
                say(5 + 93 * n / frames)
        proc.stdin.close()
    except BrokenPipeError:
        pass
    err = proc.stderr.read().decode("utf-8", "replace")
    if proc.wait() != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg: " + (err.strip()[-400:] or f"exit {proc.returncode}"))
    tmp.replace(out)
    say(100)


def still(job: dict, t: float) -> Image.Image:
    """One frame at time t (for tests and checks)."""
    slides = build(job)
    frame = Image.new("RGB", (W, H))
    frame.paste(top_strip(job.get("website") or "www.arambhika.com"), (0, 0))
    frame.paste(bottom_strip(job.get("phone") or "93155 45821"), (0, H - BOTTOM_H))
    mid = compose(slides, t)
    progress_bar(mid, t, total_of(job))
    frame.paste(mid, (0, MID_Y))
    return frame


if __name__ == "__main__":
    job_file = Path(sys.argv[1])
    try:
        render(json.loads(job_file.read_text()))
    except Exception as e:   # the parent reads this file for the reason
        (job_file.parent / "error.txt").write_text(str(e)[:500])
        raise
