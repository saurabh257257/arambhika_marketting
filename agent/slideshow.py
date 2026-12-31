"""Non-AI picture Shorts: turn a few pictures into a bright vertical 1080x1920 video with fast moves, pop-in text,
flashes and slide changes, the brand strips, music and (when given) a voice-over. Pillow draws the frames and
ffmpeg encodes them: no Claude, no HeyGen, no cost.

It runs as its own low-priority process so the dashboard and WhatsApp replies stay quick on the 1 CPU server:
    python -m agent.slideshow job.json
job.json: {"out", "progress", "slides": [{"path", "lines": [3 strings], "length"?, "voice"?: wav, "price"?,
           "premium"?, "hook"?, "sticker"?, "reveal"?, "close"?, "sec"?}],
           "per", "music", "phone", "website", "shift", "lang", "end"?, "voice_end"?: wav, "tempo"?,
           "look"?: a design from looks.py, "flip"?, "bpm"?, "music_from"?}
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
from . import looks
from .looks import decorate, gradient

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


def fit_lengths(per: float | list[float], clips: list[float | None], end_clip: float | None = None,
                limit: float = SAFE_TOTAL) -> tuple[list[float], float, float]:
    """Seconds for each picture and the end card, and how much to speed the voice up (tempo), so every spoken
    sentence fits its picture and the whole video stays under 30 seconds. clips: voice length per picture or None.
    per: the least seconds per picture, one number for all or one for each picture."""
    n = max(1, len(clips))
    pers = [float(x or 4) for x in per] if isinstance(per, list) else [float(per or 4)] * n
    if sum(pers) > limit - END_SECONDS:
        k = (limit - END_SECONDS) / sum(pers)
        pers = [x * k for x in pers]
    pers = [max(MIN_PER, x) for x in pers]
    tempo = 1.0
    while True:
        lengths = [max(p, c / tempo + VOICE_LEAD + 0.3) if c else p for p, c in zip(pers, clips)]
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


def on_beat(lengths: list[float], end: float, bpm: float, limit: float = SAFE_TOTAL) -> list[float]:
    """Make every picture a little longer so the next one arrives exactly on a beat of the music. Unchanged when
    the tempo is not known or it would not fit the limit."""
    if not bpm:
        return lengths
    beat = 60 / bpm
    out, cut = [], 0.0
    for x in lengths:
        want = cut + x
        nxt = math.ceil(want / beat - 0.02) * beat
        out.append(nxt - cut)
        cut = nxt
    return [round(x, 4) for x in out] if cut + end <= limit else lengths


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
CLOSE_CROP = (0.03, 0.17, 0.97, 0.80)   # "close": our site pictures without the logo on top and the name below


def slide_canvas(path: str, look: looks.Look, colours: tuple, seed: int, card_y: float = CARD_Y,
                 box: tuple[int, int] = CARD_BOX, close: bool = False) -> Image.Image:
    """The background and the picture on a white card, a little bigger than the middle area.
    card_y: centre of the card as a part of the height; box: the biggest it gets. close: only the product itself,
    without the logo and name printed on our site pictures (the video shows both already)."""
    cw, ch = round(W * OVERSCAN), round(MID_H * OVERSCAN)
    src = ImageOps.exif_transpose(Image.open(path))
    src.load()
    if src.mode in ("RGBA", "LA", "P"):
        src = src.convert("RGBA")
        bg = Image.new("RGB", src.size, "white")
        bg.paste(src, mask=src.split()[-1])
        src = bg
    src = src.convert("RGB")
    if close:
        src = src.crop(tuple(int(f * n) for f, n in zip(CLOSE_CROP, (src.width, src.height) * 2)))
    canvas = look.paint((cw, ch), colours, seed)
    pad = 26
    box_w, box_h = int(box[0] * OVERSCAN) - 2 * pad, int(box[1] * OVERSCAN) - 2 * pad
    fg = src.copy()
    fg.thumbnail((box_w, box_h), Image.LANCZOS)
    if fg.width < box_w * 0.8 and fg.height < box_h * 0.8:   # small picture: grow it
        k = min(box_w * 0.9 / fg.width, box_h * 0.9 / fg.height)
        fg = fg.resize((max(1, int(fg.width * k)), max(1, int(fg.height * k))), Image.LANCZOS)
    card_w, card_h = fg.width + 2 * pad, fg.height + 2 * pad
    m = 60                                   # room round the card for its shadow and its turn
    mask = Image.new("L", (card_w + 2 * m, card_h + 2 * m), 0)
    area = (m, m, m + card_w - 1, m + card_h - 1)
    ImageDraw.Draw(mask).rounded_rectangle(area, look.radius, fill=255)
    card = Image.new("RGB", mask.size, WHITE)
    card.paste(fg, (m + pad, m + pad))
    line = look.border(colours)
    if line:
        ImageDraw.Draw(card).rounded_rectangle(area, look.radius, outline=line, width=10)
    if look.tilt:
        turn = look.tilt if seed % 2 else -look.tilt
        card = card.rotate(turn, Image.BICUBIC, fillcolor=line or WHITE)
        mask = mask.rotate(turn, Image.BICUBIC)
    shadow = mask.point(lambda v: v * 150 // 255)
    shadow = shadow.resize((shadow.width // 4, shadow.height // 4)).filter(ImageFilter.GaussianBlur(6)).resize(mask.size)
    x, y = (cw - mask.width) // 2, int(ch * card_y - mask.height / 2)
    canvas.paste((0, 0, 0), (x, y + 20), shadow)
    canvas.paste(card, (x, y), mask)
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
    end: float | None = None    # seconds after the slide starts when it goes away (countdown), None = stays
    pulse: bool = False         # keeps growing and shrinking a little once it is there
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
        if p <= 0 or (self.end is not None and local >= self.end):
            return
        if p >= 1 and self.pulse:
            s = 1 + 0.04 * math.sin((local - self.start - self.dur) * 2 * math.pi * 1.6)
            im = self.scaled(s)
            cx = self.left(self.image.width) + self.image.width / 2
            mid.paste(im, (int(cx - im.width / 2), int(self.y + self.image.height / 2 - im.height / 2)), im)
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


def sticker(text: str, bg, fg, size: int = 46) -> Image.Image:
    """A small loud label, a little turned: DID YOU KNOW?, GUESS IT, LAST ONE."""
    face = Face(FONT_BLACK, size)
    im = label(text, face, fg, tuple(bg[:3]) + (255,), pad=(34, 12), radius=18, max_lines=1)
    edge = Image.new("RGBA", (im.width + 14, im.height + 14), (0, 0, 0, 0))
    ImageDraw.Draw(edge).rounded_rectangle((0, 0, edge.width - 1, edge.height - 1), 24, fill=tuple(fg[:3]) + (255,))
    edge.alpha_composite(im, (7, 7))
    return edge.rotate(4, Image.BICUBIC, expand=True)


def count_circle(n: int) -> Image.Image:
    """The big 3, 2, 1 before a price is shown."""
    size = 300
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse((0, 0, size - 1, size - 1), fill=(220, 30, 60, 255))
    d.ellipse((14, 14, size - 15, size - 15), outline=WHITE + (255,), width=10)
    d.text((size / 2, size / 2), str(n), font=font(FONT_BLACK, 190), fill=WHITE, anchor="mm")
    return im


COUNT_FROM, COUNT_STEP = 0.9, 0.6        # seconds: when the countdown starts and how long each number stays
REVEAL_AT = COUNT_FROM + 3 * COUNT_STEP  # the price shows after this
HOOK_TOP = 60


def slide_layout(lines: list[str], code: str = "en", price: str = "", premium: bool = False,
                 look: looks.Look | None = None, colours: tuple | None = None, hook: bool = False, tag: str = "",
                 reveal: bool = False, above: bool = False) -> tuple[list[TextPiece], float, tuple[int, int]]:
    """Everything drawn over one picture, and where the picture card goes: (pieces, card centre, card box).
    Line 1 big headline, line 2 one big spec on a colour label, line 3 a smaller detail, then the price tag when
    there is one. Empty lines are left out. premium: a gold PREMIUM header at the top.
    hook: the opening picture, with the headline very big above the picture. tag: a loud sticker.
    reveal: a 3-2-1 countdown before the price is shown. above: the text above the picture, the price below it."""
    look = look or looks.get(looks.DEFAULT)
    colours = colours or look.palettes[0]
    lines = [" ".join((s or "").split())[:80] for s in (list(lines) + ["", "", ""])[:3]]
    price = " ".join((price or "").split())[:24]
    above = above or hook or reveal      # both need the room: a big headline, a big picture for the countdown
    pieces: list[TextPiece] = []
    if premium:
        pieces.append(TextPiece(premium_header(), W // 2, 34, 0.02, "pop", 0.4, centred=True))
    card_y, box = (CARD_Y_PRICE, CARD_BOX_PRICE) if price else (CARD_Y, CARD_BOX)
    if not any(lines) and not price:
        return pieces, card_y, box
    top = len(pieces)
    spec_fg, spec_bg = look.spec(colours)
    if above:
        y = 170 if premium else HOOK_TOP
    else:
        y = TEXT_TOP_PRICE if price else TEXT_TOP
    if tag and hook:
        im = sticker(tag, spec_bg, spec_fg, 60)
        pieces.append(TextPiece(im, W // 2, y, 0.0, "pop", 0.3, centred=True, pulse=True))
        y += im.height + 16
    width = W - 110
    small = 0.88 if price else 1.0     # a little smaller text when the price tag needs room
    if lines[0]:
        size, least, rows = (128, 64, 3) if hook else (int(84 * small), 54, 2)
        f = fit_face(lines[0], FONT_BLACK, size, width, least, code, max_lines=rows)
        if hook:   # two lines when they can still be big: the picture gets more room
            two = fit_face(lines[0], FONT_BLACK, size, width, 96, code, max_lines=2)
            f = two if len(wrap(two, lines[0], width, 9)) <= 2 else f
        line_w = 5 if look.stroke[3] else 0
        im = text_block(lines[0], f, width, rows, look.ink, stroke=line_w, stroke_fill=look.stroke if line_w else None)
        pieces.append(TextPiece(im, W // 2, y, 0.08, "pop", 0.38, centred=True))
        y += im.height + 22
    if lines[1]:
        big = 72 if hook else 96
        f = fit_face(lines[1], FONT_BLACK, int(big * small), width - 90, 44 if price or hook else 56, code,
                     max_lines=1 if price else 2)
        im = label(lines[1], f, spec_fg, tuple(spec_bg) + (255,), radius=min(26, look.radius))
        pieces.append(TextPiece(im, W // 2, y, 0.38, "slide", 0.42, centred=True))
        y += im.height + 22
    if lines[2]:
        f = fit_face(lines[2], FONT_SEMI, 50, width - 70, 36 if price else 38, code, max_lines=1 if price else 2)
        im = label(lines[2], f, look.detail[0], look.detail[1], pad=(28, 10), radius=min(22, look.radius))
        pieces.append(TextPiece(im, W // 2, y, 0.7, "rise", 0.32, centred=True))
        y += im.height
    bottom = MID_H - 40
    if price:
        im = price_tag(price)
        at = bottom - 20 - im.height if above else y + 24
        if above:
            bottom = at - 10
        price_from = 0.95
        if reveal:
            unknown = price_tag("₹ ? ? ?")
            pieces.append(TextPiece(unknown, W // 2, at, 0.3, "pop", 0.3, centred=True, end=REVEAL_AT))
            price_from = REVEAL_AT
        pieces.append(TextPiece(im, W // 2, at, price_from, "pop", 0.4, centred=True, pulse=reveal))
        y = at + im.height
    if above:   # the picture takes the room between the text and the price (it grows a little while it zooms)
        mid, grow = MID_H / 2, 1 + (OVERSCAN - 1) / 2
        lo = mid + (y_text_end(pieces, price) + 24 - mid) / grow
        hi = mid + (bottom - 10 - mid) / grow
        card_y, box = (lo + hi) / 2 / MID_H, (900, max(320, int(hi - lo)))
    else:
        over = y - (MID_H - 40)
        if over > 0:   # very long lines: move the block up into the picture card's bottom edge
            for p in pieces[top:]:
                p.y -= over
    centre = int(card_y * MID_H)
    if reveal and price:
        for k in range(3):
            im, at = count_circle(3 - k), COUNT_FROM + k * COUNT_STEP
            pieces.append(TextPiece(im, W // 2, centre - im.height // 2, at, "pop", 0.2, centred=True,
                                    end=at + COUNT_STEP))
    if tag and not hook:
        im = sticker(tag, (220, 30, 60), WHITE)
        pieces.append(TextPiece(im, W - 40 - im.width, max(150 if premium else 30, centre - box[1] // 2 - 20), 0.5,
                                "pop", 0.3))
    return pieces, card_y, box


def y_text_end(pieces: list[TextPiece], price: str) -> int:
    """Where the text above the picture ends (the price tag is below the picture and does not count)."""
    return max((p.y + p.image.height for p in pieces if not (price and p.y > MID_H * 0.75)), default=0)


def detail_card(lines: list[str], code: str = "en", price: str = "", premium: bool = False) -> list[TextPiece]:
    """Only the pieces of slide_layout, in the standard look."""
    return slide_layout(lines, code, price, premium)[0]


def end_card(phone: str, website: str, code: str = "en", look: looks.Look | None = None,
             colours: tuple | None = None) -> tuple[Image.Image, list[TextPiece]]:
    """The WhatsApp card at the end: green in the standard look, else in the colours of the video."""
    look = look or looks.get(looks.DEFAULT)
    if look.key == looks.DEFAULT:
        bg, ink, edge = decorate(gradient((W, MID_H), (18, 170, 90), WA_DARK), 3), WHITE, (0, 60, 40, 140)
    else:
        bg, ink, edge = look.paint((W, MID_H), colours or look.palettes[0], 3), look.ink, look.stroke
    line_w = 4 if edge[3] else 0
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
    im = text_block(cta, f, W - 120, 2, ink, stroke=line_w, stroke_fill=edge if line_w else None)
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
    pieces.append(TextPiece(pill, W // 2, y, 0.3, "pop", 0.4, centred=True, pulse=True))
    y += pill.height + 60
    fw = Face(FONT_BOLD, 58)
    im = text_block(website, fw, W - 120, 1, ink)
    pieces.append(TextPiece(im, W // 2, y, 0.5, "rise", 0.3, centred=True))
    y += im.height + 30
    sub = langs.CTA_SUB.get(code, langs.CTA_SUB["en"])
    fs = fit_face(sub, FONT_SEMI, 44, W - 160, 32, code)
    im = label(sub, fs, WHITE, (0, 0, 0, 90 if ink == WHITE else 200), pad=(26, 10), radius=20)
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

    def frame(self, t: float, punch: float = 1.0) -> Image.Image:
        local = t - self.start
        if self.still is not None:
            mid = self.still.copy()
        else:
            mid = view(self.canvas, self.motion, local / self.length, punch)
        for piece in self.pieces:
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


def beat_push(t: float, bpm: float) -> float:
    """The picture jumps a little closer on every second beat, so it moves with the music. 1 = no push."""
    if not bpm:
        return 1.0
    two = 120 / bpm
    return 1 + 0.02 * math.exp(-(t % two) * 9)


def compose(slides: list[Slide], t: float, kinds: tuple = looks.LOOKS[looks.DEFAULT].transitions,
            bpm: float = 0) -> Image.Image:
    """The middle area at time t, with the transition between two slides when t is near a boundary."""
    i = max(0, min(len(slides) - 1, next((k for k, s in enumerate(slides) if t < s.start + s.length), len(slides) - 1)))
    cur = slides[i]
    push = beat_push(t, bpm)
    half = TRANSITION / 2      # no flash at the very start: apps show the first frame as the cover, it must not be white
    if i + 1 < len(slides) and t > cur.start + cur.length - half:
        nxt, kind = slides[i + 1], kinds[i % len(kinds)]
        a_slide, b_slide, p = cur, nxt, (t - (cur.start + cur.length - half)) / TRANSITION
    elif i > 0 and t < cur.start + half:
        kind = kinds[(i - 1) % len(kinds)]
        a_slide, b_slide, p = slides[i - 1], cur, (t - (cur.start - half)) / TRANSITION
    else:
        return cur.frame(t, push)
    if b_slide.still is not None:
        kind = "flash" if "flash" in kinds else "circle"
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
    if kind == "circle":  # the new picture opens in a growing circle
        m = Image.new("L", (W // 4, MID_H // 4), 0)
        R = e * math.hypot(m.width, m.height) / 2
        ImageDraw.Draw(m).ellipse((m.width / 2 - R, m.height / 2 - R, m.width / 2 + R, m.height / 2 + R), fill=255)
        a.paste(b, (0, 0), m.resize((W, MID_H), Image.BILINEAR))
        return a
    out = Image.new("RGB", (W, MID_H))
    if kind in ("slide_up", "slide_down"):
        off = int(round(MID_H * e)) * (1 if kind == "slide_up" else -1)
        out.paste(a, (0, -off))
        out.paste(b, (0, (MID_H if off >= 0 else -MID_H) - off))
    else:
        off = int(round(W * e)) * (-1 if kind == "slide_right" else 1)
        out.paste(a, (-off, 0))
        out.paste(b, ((W if off >= 0 else -W) - off, 0))
    return out


def progress_bar(mid: Image.Image, t: float, total: float, colour=SPEC_BG) -> None:
    d = ImageDraw.Draw(mid)
    d.rectangle((0, 0, W, 9), fill=(0, 0, 0))
    d.rectangle((0, 0, int(W * min(1.0, t / total)), 9), fill=colour)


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
    if any(it.get("sec") for it in items):
        return fit_lengths([float(it.get("sec") or per) for it in items], [None] * len(items))[0], END_SECONDS
    return [per] * len(items), END_SECONDS


def build(job: dict) -> list[Slide]:
    items = job["slides"][:MAX_PICTURES]
    code = langs.valid(job.get("lang") or "en")
    lengths, end = lengths_of(job)
    shift = int(job.get("shift") or 0)      # auto videos start the moves and colours at a different place each time
    look = looks.get(job.get("look") or "")
    n_pal = len(look.palettes)
    slides, at = [], 0.0
    for k, it in enumerate(items):
        colours = look.palettes[(k + shift) % n_pal]
        above = look.above != bool(job.get("flip")) or bool(it.get("reveal"))      # flip: the other text place for this look
        pieces, card_y, box = slide_layout(it.get("lines") or [], code, it.get("price") or "", bool(it.get("premium")),
                                           look, colours, bool(it.get("hook")), it.get("sticker") or "",
                                           bool(it.get("reveal")), above)
        moves = look.motions
        if above or it.get("hook"):   # up and down moves would push the picture into the text
            moves = tuple(m for m in moves if m not in ("pan_up", "zoom_in_up"))
        slides.append(Slide(slide_canvas(it["path"], look, colours, k + shift, card_y, box, bool(it.get("close"))),
                            moves[(k + shift) % len(moves)], pieces, at, lengths[k]))
        if k == 0 and job.get("hook"):   # strong first 2 seconds: quick punch-in, every line up within 0.6 s
            first = slides[-1]
            first.motion = "punch_in"
            for piece in first.pieces:
                if not it.get("reveal"):
                    piece.start = round(piece.start * 0.4, 3)
                piece.dur = min(piece.dur, 0.3)
        at += lengths[k]
    bg, pieces = end_card(job.get("phone") or "93155 45821", job.get("website") or "www.arambhika.com", code, look,
                          look.palettes[(len(items) + shift) % n_pal])
    slides.append(Slide(None, "", pieces, at, end, still=bg))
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
        skip = max(0.0, float(job.get("music_from") or 0))     # start later in the track (another part of the tune)
        cut = f"atrim=start={skip:.4f},asetpts=PTS-STARTPTS," if skip else ""
        filters.append(f"[{n_in}:a]aformat=sample_rates=44100:channel_layouts=stereo,{cut}"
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
    look, bpm = looks.get(job.get("look") or ""), float(job.get("bpm") or 0)
    bar = look.spec(look.palettes[int(job.get("shift") or 0) % len(look.palettes)])[1]
    try:
        for n in range(frames):
            t = n / FPS
            mid = compose(slides, t, look.transitions, bpm)
            progress_bar(mid, t, total, bar)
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
    look = looks.get(job.get("look") or "")
    mid = compose(slides, t, look.transitions, float(job.get("bpm") or 0))
    progress_bar(mid, t, total_of(job), look.spec(look.palettes[int(job.get("shift") or 0) % len(look.palettes)])[1])
    frame.paste(mid, (0, MID_Y))
    return frame


if __name__ == "__main__":
    job_file = Path(sys.argv[1])
    try:
        render(json.loads(job_file.read_text()))
    except Exception as e:   # the parent reads this file for the reason
        (job_file.parent / "error.txt").write_text(str(e)[:500])
        raise
