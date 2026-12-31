"""Ad-style Shorts: put the HeyGen presenter, the product photo, a few fact tiles, the logo and the contact bar
into one calm, fixed layout with ffmpeg. No extra HeyGen cost.

Layout (1080 x 1920):
  header      logo on white
  product     big product photo on a white card, product name above it, optional size marker under it
  captions    what the presenter is saying, from HeyGen's subtitle file
  presenter   HeyGen video, cropped to head and shoulders, rounded tile on the left
  fact tiles  3 or 4 small cards on the right that fade in when the presenter talks about them
  contact     WhatsApp / call number and website

Style rules from Saurabh: looks like an ad, muted colours, soft fades, no bright colours, no flashes. No prices,
except the price he types himself on the Create page (shown as a small pill under the product name).
Several product photos take turns in the product card.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

log = logging.getLogger("agent.adstyle")

BRAND = Path(__file__).parent / "static" / "brand"
LOGO = BRAND / "logo.png"
FONT_REG = BRAND / "Poppins-Regular.ttf"
FONT_MED = BRAND / "Poppins-Medium.ttf"
FONT_BOLD = BRAND / "Poppins-SemiBold.ttf"

W, H = 1080, 1920
FPS = 30

# Calm palette taken from the logo: charcoal text, one muted blue accent, soft grey page.
PAGE = (242, 243, 245)
CARD = (255, 255, 255)
INK = (38, 42, 46)
MUTED = (107, 114, 122)
ACCENT = (43, 95, 142)
LINE = (222, 225, 229)
BAR = (40, 44, 48)
BAR_SUB = (196, 205, 214)
PRESENTER_BG = "#E6EAEF"   # HeyGen background behind the presenter in ad mode: soft blue grey

# Boxes (x, y, w, h)
HEADER = (0, 0, W, 150)
PRODUCT = (40, 170, 1000, 780)
PHOTO = (90, 330, 900, 470)          # where the product photo goes, inside the card
CAPTION = (40, 960, 1000, 130)
PRESENTER = (40, 1100, 560, 640)
TILES = (630, 1100, 410, 640)
CONTACT = (0, 1760, W, 160)

# Part of the 1080x1920 HeyGen frame that shows head and shoulders.
PRESENTER_CROP = (90, 110, 900, 1029)


@dataclass
class Fact:
    label: str
    value: str
    say: str = ""             # words in the script when this fact is spoken
    measure: str = "none"     # horizontal | vertical | none: draw a size marker on the photo
    at: float = 0.0           # second it appears


@dataclass
class Plan:
    product_name: str
    category: str
    photo: bytes | None
    facts: list[Fact]
    captions: list[tuple[float, float, str]]
    duration: float
    phone: str = "93155 45821"
    website: str = "www.arambhika.com"
    extra: dict = field(default_factory=dict)
    price: str = ""                       # only what Saurabh typed on the Create page
    photos: list = field(default_factory=list)   # more than one: they take turns in the product card
    presenter_crop: tuple = ()            # part of the HeyGen frame to show; () = head and shoulders

    def all_photos(self) -> list[bytes]:
        return [p for p in (self.photos or ([self.photo] if self.photo else [])) if p]


# Presenter holding the product: show down to the waist so the product in his hands stays in the tile.
HOLD_CROP = (0, 40, 1080, 1234)


# ---------- no prices, ever ----------

PRICE_RE = re.compile(
    r"(₹|\brs\.?\s*\d|\binr\b|\brupees?\b|\brupay|\bprices?\b|\bpricing\b|\bcosts?\b|\bdiscount|\bmrp\b|"
    r"\bdaam\b|\bkeemat\b|\bkimat\b|\bsasta\b|\bcheapest\b|\d\s*/-|\brates?\s+(?:is|are|of|from|start|starting|only|just|per)\b|"
    r"\bbest\s+rates?\b|\bper\s+(?:piece|pc|pcs|kg|metre|meter|roll)\b)",
    re.I)


def has_price(text: str) -> bool:
    return bool(PRICE_RE.search(text or ""))


def strip_prices(text: str) -> str:
    """Drop every sentence or line that talks about price, rate, cost or discount."""
    if not has_price(text):
        return text
    lines = []
    for line in (text or "").split("\n"):
        parts = re.split(r"(?<=[.!?])\s+", line)
        lines.append(" ".join(p for p in parts if not has_price(p)).strip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# ---------- timing ----------

def parse_srt(text: str) -> list[tuple[float, float, str]]:
    def secs(t: str) -> float:
        h, m, s = t.replace(",", ".").split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    cues = []
    for block in re.split(r"\n\s*\n", (text or "").replace("\r", "").strip()):
        m = re.search(r"(\d+:\d+:\d+[,.]\d+)\s*-->\s*(\d+:\d+:\d+[,.]\d+)", block)
        if not m:
            continue
        body = " ".join(block[m.end():].split())
        if body:
            cues.append((secs(m.group(1)), secs(m.group(2)), body))
    return cues


def _norm(w: str) -> str:
    return re.sub(r"[^0-9a-z]", "", w.lower())


def word_times(cues: list[tuple[float, float, str]], script: str, duration: float) -> list[tuple[str, float]]:
    """(word, second it is spoken). From subtitle cues when HeyGen gives them, else spread over the video."""
    out: list[tuple[str, float]] = []
    for a, b, text in cues:
        words = text.split()
        for i, w in enumerate(words):
            out.append((_norm(w), a + (b - a) * i / max(1, len(words))))
    if out:
        return out
    words = script.split()
    span = max(1.0, duration - 0.6)
    return [(_norm(w), 0.3 + span * i / max(1, len(words))) for i, w in enumerate(words)]


def find_time(say: str, words: list[tuple[str, float]]) -> float | None:
    want = [w for w in (_norm(x) for x in (say or "").split()) if w]
    if not want or not words:
        return None
    seq = [w for w, _ in words]
    for n in range(min(3, len(want)), 0, -1):
        head = want[:n]
        for i in range(len(seq) - n + 1):
            if seq[i:i + n] == head:
                return words[i][1]
    longest = max(want, key=len)
    if len(longest) >= 3:
        for w, t in words:
            if w == longest:
                return t
    return None


def schedule(facts: list[Fact], words: list[tuple[str, float]], duration: float) -> list[Fact]:
    """Give each fact the second it appears: when it is spoken, at least 1.5 s apart, all shown by 4 s before the end."""
    last = max(1.0, duration - 4.0)
    found = [find_time(f.say, words) for f in facts]
    taken = [t for t in found if t is not None]
    for f, t in zip(facts, found):
        if t is None:   # not heard in the script: put it in the longest quiet stretch
            points = sorted([1.0, last] + taken)
            a, b = max(zip(points, points[1:]), key=lambda p: p[1] - p[0])
            t = (a + b) / 2
            taken.append(t)
        f.at = t
    facts.sort(key=lambda f: f.at)
    prev = None
    for f in facts:          # in order, 1.5 s apart
        f.at = max(f.at, 1.0, prev + 1.5 if prev is not None else 1.0)
        prev = f.at
    nxt = None
    for f in reversed(facts):   # all shown by `last`, still 1.5 s apart
        f.at = min(f.at, last if nxt is None else nxt - 1.5)
        nxt = f.at
    for f in facts:
        f.at = round(max(f.at, 0.5), 2)
    return facts


def caption_chunks(cues: list[tuple[float, float, str]], script: str, duration: float,
                   per: int = 6) -> list[tuple[float, float, str]]:
    """Short caption lines (about 6 words) with their start and end second."""
    words = word_times(cues, script, duration)
    raw = [w for c in cues for w in c[2].split()] if cues else script.split()
    out = []
    for i in range(0, len(raw), per):
        a = words[i][1]
        b = words[i + per][1] if i + per < len(words) else duration
        out.append((round(a, 2), round(max(a + 0.4, b), 2), " ".join(raw[i:i + per])))
    return out


def clean_facts(raw: list[dict]) -> list[Fact]:
    out: list[Fact] = []
    seen_measure = False
    for r in raw or []:
        label = " ".join(str(r.get("label") or "").split())[:22]
        value = " ".join(str(r.get("value") or "").split())[:26]
        if not label or not value or has_price(label + " " + value) or re.search(r"\d+\s*(?:rs|₹)", value, re.I):
            continue
        measure = r.get("measure") if r.get("measure") in ("horizontal", "vertical") else "none"
        if measure != "none":
            if seen_measure:
                measure = "none"
            seen_measure = True
        out.append(Fact(label=label, value=value, say=str(r.get("say") or "")[:80], measure=measure))
        if len(out) == 4:
            break
    return out


# ---------- drawing ----------

def _font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int, max_lines: int) -> list[str]:
    lines: list[str] = []
    cur = ""
    for w in text.split():
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and draw.textlength(lines[-1] + "…", font=font) > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "…"
    return lines


def _fit(draw, text: str, path: Path, sizes: tuple[int, ...], width: int, max_lines: int):
    for s in sizes:
        f = _font(path, s)
        lines = _wrap(draw, text, f, width, 99)
        if len(lines) <= max_lines:
            return f, lines
    f = _font(path, sizes[-1])
    return f, _wrap(draw, text, f, width, max_lines)


def _shadow(base: Image.Image, box: tuple[int, int, int, int], radius: int, strength: int = 34) -> None:
    """Soft drop shadow, drawn at quarter size and scaled up (cheap)."""
    x, y, w, h = box
    q = 4
    sh = Image.new("L", (W // q, H // q), 0)
    ImageDraw.Draw(sh).rounded_rectangle(((x) // q, (y + 10) // q, (x + w) // q, (y + h + 10) // q),
                                         radius // q, fill=strength)
    sh = sh.filter(ImageFilter.GaussianBlur(5)).resize((W, H))
    base.paste(Image.new("RGB", (W, H), (30, 36, 44)), (0, 0), sh)


def trim_photo(data: bytes) -> Image.Image:
    """Open the product photo and cut away its plain background border, so size markers match the product."""
    im = Image.open(io.BytesIO(data))
    im.load()
    im = im.convert("RGBA")
    flat = Image.new("RGBA", im.size, (255, 255, 255, 255))
    flat.alpha_composite(im)
    rgb = flat.convert("RGB")
    bg = Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))
    diff = ImageChops.difference(rgb, bg).convert("L").point(lambda v: 255 if v > 24 else 0)
    box = diff.getbbox()
    if box and (box[2] - box[0]) * (box[3] - box[1]) > 0.05 * rgb.size[0] * rgb.size[1]:
        pad = 6
        box = (max(0, box[0] - pad), max(0, box[1] - pad), min(rgb.width, box[2] + pad), min(rgb.height, box[3] + pad))
        rgb = rgb.crop(box)
    return rgb


def _place_photo(photo: Image.Image, area: tuple[int, int, int, int]) -> tuple[Image.Image, tuple[int, int, int, int]]:
    x, y, w, h = area
    s = min(w / photo.width, h / photo.height)
    pw, ph = max(1, int(photo.width * s)), max(1, int(photo.height * s))
    img = photo.resize((pw, ph), Image.LANCZOS)
    return img, (x + (w - pw) // 2, y + (h - ph) // 2, pw, ph)


def draw_price(d: ImageDraw.ImageDraw, price: str, cy: int) -> int:
    """A calm pill with the price Saurabh typed, centred. Returns the y below it."""
    f = _font(FONT_BOLD, 38)
    text = price.strip()[:30]
    tw = int(d.textlength(text, font=f))
    pw, ph = tw + 56, 64
    x0 = (W - pw) // 2
    d.rounded_rectangle((x0, cy, x0 + pw, cy + ph), 32, fill=(232, 239, 246))
    d.text((W // 2, cy + ph // 2), text, font=f, fill=ACCENT, anchor="mm")
    return cy + ph


def photo_layer(data: bytes, area: tuple[int, int, int, int]) -> Image.Image:
    """One product photo on a white panel the size of the photo area (for photos that take turns)."""
    x, y, w, h = area
    im = Image.new("RGBA", (w, h), CARD + (255,))
    img, (px, py, _, _) = _place_photo(trim_photo(data), (0, 0, w, h))
    im.paste(img.convert("RGB"), (px, py))
    return im


def draw_base(plan: Plan) -> tuple[Image.Image, tuple[int, int, int, int] | None]:
    """Everything that never changes. Returns the frame and where the product photo sits."""
    im, where, _ = draw_base_area(plan)
    return im, where


def draw_base_area(plan: Plan):
    """Like draw_base, also returns the box the product photos may use."""
    im = Image.new("RGB", (W, H), PAGE)
    d = ImageDraw.Draw(im)
    # header
    d.rectangle((0, 0, W, HEADER[3]), fill=CARD)
    d.line((0, HEADER[3], W, HEADER[3]), fill=LINE, width=2)
    logo = Image.open(LOGO).convert("RGBA")
    lh = 92
    logo = logo.resize((int(logo.width * lh / logo.height), lh), Image.LANCZOS)
    im.paste(logo, ((W - logo.width) // 2, (HEADER[3] - lh) // 2), logo)
    # product card
    x, y, w, h = PRODUCT
    _shadow(im, PRODUCT, 32)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((x, y, x + w, y + h), 32, fill=CARD)
    cy = y + 34
    if plan.category:
        f = _font(FONT_MED, 26)
        cat = plan.category.upper()[:40]
        d.text((W // 2, cy), cat, font=f, fill=ACCENT, anchor="mt")
        cy += 44
    f, lines = _fit(d, plan.product_name, FONT_BOLD, (46, 40, 34), w - 100, 2)
    for line in lines:
        d.text((W // 2, cy), line, font=f, fill=INK, anchor="mt")
        cy += int(f.size * 1.25)
    if plan.price:
        cy = draw_price(d, plan.price, cy + 6)
    where = None
    top = max(PHOTO[1], cy + 20)
    area = (PHOTO[0], top, PHOTO[2], PHOTO[1] + PHOTO[3] - top)
    photos = plan.all_photos()
    if photos:
        try:
            photo = trim_photo(photos[0])
            img, where = _place_photo(photo, area)
            im.paste(img, where[:2])
        except Exception as e:  # a broken photo must not stop the video
            log.warning("product photo unusable: %s", e)
            where = None
    # presenter frame shadow
    _shadow(im, PRESENTER, 28)
    # contact bar
    d = ImageDraw.Draw(im)
    bx, by, bw, bh = CONTACT
    d.rectangle((bx, by, bx + bw, by + bh), fill=BAR)
    f1, f2 = _font(FONT_BOLD, 44), _font(FONT_REG, 34)
    d.text((W // 2, by + 32), f"WhatsApp / Call  {plan.phone}", font=f1, fill=(255, 255, 255), anchor="mt")
    d.text((W // 2, by + 96), plan.website, font=f2, fill=BAR_SUB, anchor="mt")
    return im, where, area


def presenter_mask() -> Image.Image:
    m = Image.new("L", PRESENTER[2:], 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, PRESENTER[2] - 1, PRESENTER[3] - 1), 28, fill=255)
    return m


def tile_boxes(n: int) -> list[tuple[int, int, int, int]]:
    x, y, w, h = TILES
    gap = 20
    th = min(170, (h - gap * (n - 1)) // max(1, n))
    top = y + (h - (th * n + gap * (n - 1))) // 2
    return [(x, top + i * (th + gap), w, th) for i in range(n)]


def draw_tile(f: Fact, size: tuple[int, int]) -> Image.Image:
    """One fact card: small grey label, value in charcoal, thin blue line on the left. Transparent around it."""
    w, h = size
    pad = 14   # room for the soft shadow
    sh = Image.new("L", (w + 2 * pad, h + 2 * pad), 0)
    ImageDraw.Draw(sh).rounded_rectangle((pad, pad + 6, pad + w, pad + h + 6), 22, fill=40)
    im = Image.new("RGBA", sh.size, (30, 36, 44, 0))
    im.putalpha(sh.filter(ImageFilter.GaussianBlur(7)))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((pad, pad, pad + w, pad + h), 22, fill=CARD + (255,))
    d.rounded_rectangle((pad, pad + 22, pad + 7, pad + h - 22), 3, fill=ACCENT + (255,))
    fl = _font(FONT_MED, 26)
    d.text((pad + 32, pad + 20), f.label.upper(), font=fl, fill=MUTED + (255,))
    fv, lines = _fit(d, f.value, FONT_BOLD, (44, 38, 34), w - 52, 1)
    if lines[0].endswith("…") and h >= 135:   # long value: two smaller lines
        fv, lines = _fit(d, f.value, FONT_BOLD, (31, 28), w - 52, 2)
    vy = pad + 20 + (40 if len(lines) > 1 else 44)
    for line in lines:
        d.text((pad + 32, vy), line, font=fv, fill=INK + (255,))
        vy += int(fv.size * 1.15)
    return im


def draw_measure(f: Fact, where: tuple[int, int, int, int]) -> tuple[Image.Image, tuple[int, int]]:
    """A thin dimension line with end ticks along the product photo, labelled with the size."""
    x, y, w, h = where
    col = ACCENT + (255,)
    font = _font(FONT_BOLD, 38)
    if f.measure == "horizontal":
        ly = min(y + h + 26, PRODUCT[1] + PRODUCT[3] - 70)
        im = Image.new("RGBA", (w + 40, 90), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.line((20, 14, 20 + w, 14), fill=col, width=4)
        for ex in (20, 20 + w):
            d.line((ex, 0, ex, 28), fill=col, width=4)
        d.text(((w + 40) // 2, 34), f.value, font=font, fill=col, anchor="mt")
        return im, (x - 20, ly - 14)
    # vertical: line on the right side of the photo
    lx = min(x + w + 24, PRODUCT[0] + PRODUCT[2] - 40)
    tw = int(ImageDraw.Draw(Image.new("L", (1, 1))).textlength(f.value, font=font))
    im = Image.new("RGBA", (tw + 60, h + 40), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.line((14, 20, 14, 20 + h), fill=col, width=4)
    for ey in (20, 20 + h):
        d.line((0, ey, 28, ey), fill=col, width=4)
    ox = lx - 14
    if ox + im.width > W - 10:   # no room on the right: put the label on the left of the line
        im = im.transpose(Image.FLIP_LEFT_RIGHT)
        d = ImageDraw.Draw(im)
        d.text((im.width - 40, 20 + h // 2), f.value, font=font, fill=col, anchor="rm")
        return im, (lx - im.width + 14, y - 20)
    d.text((40, 20 + h // 2), f.value, font=font, fill=col, anchor="lm")
    return im, (ox, y - 20)


def draw_caption(text: str) -> Image.Image:
    w, h = CAPTION[2], CAPTION[3]
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    f, lines = _fit(d, text, FONT_BOLD, (46, 40, 36), w - 40, 2)
    lh = int(f.size * 1.25)
    y = (h - lh * len(lines)) // 2
    for line in lines:
        d.text((w // 2, y), line, font=f, fill=INK + (255,), anchor="mt")
        y += lh
    return im


# ---------- ffmpeg ----------

def ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as e:  # pragma: no cover - depends on the machine
        raise RuntimeError("ffmpeg is not installed on the server") from e


async def probe_duration(video: Path) -> float:
    proc = await asyncio.create_subprocess_exec(ffmpeg_exe(), "-hide_banner", "-i", str(video),
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err.decode("utf-8", "replace"))
    if not m:
        raise RuntimeError("Could not read the HeyGen video length")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def build(plan: Plan, video: Path, work: Path, out: Path) -> list[str]:
    """Draw the layers into `work` and return the ffmpeg command that makes `out`."""
    work.mkdir(parents=True, exist_ok=True)
    base, where, area = draw_base_area(plan)
    photos = plan.all_photos()
    base.save(work / "base.png")
    presenter_mask().save(work / "mask.png")
    dur = f"{plan.duration:.2f}"
    inputs = ["-i", str(video),
              "-loop", "1", "-framerate", str(FPS), "-t", dur, "-i", str(work / "base.png"),
              "-loop", "1", "-framerate", str(FPS), "-t", dur, "-i", str(work / "mask.png")]
    px, py, pw, ph = PRESENTER
    cx, cy, cw, ch = plan.presenter_crop or PRESENTER_CROP
    chains = [
        f"[0:v]fps={FPS},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
        f"crop={cw}:{ch}:{cx}:{cy},scale={pw}:{ph},format=rgba[pv]",
        "[2:v]format=gray[mk]",
        "[pv][mk]alphamerge[pm]",
        f"[1:v]format=rgba[b0]",
        f"[b0][pm]overlay={px}:{py}:shortest=1[l0]",
    ]
    last, n = "l0", 3

    def add_layer(img: Image.Image, name: str, x: int, y: int, start: float, end: float | None = None,
                  fade: float = 0.6, rise: int = 0) -> None:
        nonlocal last, n
        path = work / f"{name}.png"
        img.save(path)
        inputs.extend(["-loop", "1", "-framerate", str(FPS), "-t", dur, "-i", str(path)])
        f = f"[{n}:v]format=rgba,fade=t=in:st={start:.2f}:d={fade}:alpha=1"
        if end is not None:
            f += f",fade=t=out:st={max(start, end - 0.15):.2f}:d=0.15:alpha=1"
        chains.append(f + f"[s{n}]")
        ypos = f"{y}+{rise}*clip(({start:.2f}+{fade}-t)/{fade},0,1)" if rise else str(y)
        enable = f":enable='between(t,{start:.2f},{end:.2f})'" if end is not None else ""
        chains.append(f"[{last}][s{n}]overlay=x={x}:y='{ypos}':eval=frame{enable}[l{n}]")
        last = f"l{n}"
        n += 1

    if len(photos) > 1:   # photos take turns, each for an equal part of the video
        slot = plan.duration / len(photos)
        for i, data in enumerate(photos[1:], start=1):
            try:
                img = photo_layer(data, area)
            except Exception as e:
                log.warning("product photo %d unusable: %s", i, e)
                continue
            add_layer(img, f"photo{i}", area[0], area[1], i * slot, fade=0.5)   # each covers the one before
    boxes = tile_boxes(len(plan.facts))
    for i, (f, (x, y, w, h)) in enumerate(zip(plan.facts, boxes)):
        add_layer(draw_tile(f, (w, h)), f"tile{i}", x - 14, y - 14, f.at, rise=24)
        if f.measure != "none" and where and len(photos) == 1:
            img, (mx, my) = draw_measure(f, where)
            add_layer(img, f"measure{i}", mx, my, f.at, fade=0.8)
    for i, (a, b, text) in enumerate(plan.captions):
        add_layer(draw_caption(text), f"cap{i}", CAPTION[0], CAPTION[1], a, b, fade=0.15)
    chains.append(f"[{last}]format=yuv420p[vout]")   # no fade from white: the first frame can become the cover
    graph = ";".join(chains)
    (work / "graph.txt").write_text(graph)   # kept for debugging
    # Inline graph: -filter_complex_script was removed in newer ffmpeg (7.1+), the graph is only a few KB.
    return [ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error", *inputs,
            "-filter_complex", graph, "-map", "[vout]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-r", str(FPS),
            "-c:a", "aac", "-b:a", "160k", "-t", dur, "-movflags", "+faststart", str(out)]


async def render(plan: Plan, video: Path, work: Path, out: Path, timeout: int = 900) -> None:
    cmd = await asyncio.to_thread(build, plan, video, work, out)   # drawing layers is slow; keep pages responsive
    nice = shutil.which("nice")
    if nice:   # keep the dashboard and WhatsApp replies quick while the video encodes
        cmd = [nice, "-n", "10", *cmd]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("Making the ad version took too long")
    if proc.returncode != 0 or not out.exists() or out.stat().st_size < 10000:
        raise RuntimeError("ffmpeg: " + (err.decode("utf-8", "replace").strip()[-400:] or f"exit {proc.returncode}"))
