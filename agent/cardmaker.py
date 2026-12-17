"""Product image maker: a clean product card (logo on top, the product photo, title and details at the bottom,
an optional teal or gold frame) drawn with Pillow on the server. No AI, no cost.

The layout follows Saurabh's own design (product-card.html on his laptop, kept as tools/product-card-design.html):
  sizes    portrait 1080x1350, square 1080x1080, shorts 1080x1920
  frames   teal (#0e8f7e) or gold (#c08f0c, with a PREMIUM ribbon) double line, or none
  text     title bold 58 px dark grey, up to 2 lines; details 36 px grey, up to 2 lines; centred, at the bottom
  photo    fitted into the space left between logo and text, never stretched
Products come from the knowledge base (the same table the Products page shows).
"""
from __future__ import annotations

import html
import io
import re
import time
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import db, library

BRAND = Path(__file__).parent / "static" / "brand"
LOGO = BRAND / "logo.png"
FONT_REG = BRAND / "Poppins-Regular.ttf"
FONT_BOLD = BRAND / "Poppins-SemiBold.ttf"

W = 1080
FORMATS = {"portrait": ("Portrait 4:5 (1080 x 1350)", 1350), "square": ("Square 1:1 (1080 x 1080)", 1080),
           "shorts": ("YouTube Shorts 9:16 (1080 x 1920)", 1920)}
FRAMES = {"teal": "Teal", "gold": "Gold (premium)", "none": "No frame"}
FRAME_COLOR = {"teal": (14, 143, 126), "gold": (192, 143, 12)}
TITLE_COLOR = (31, 41, 55)
SUB_COLOR = (107, 114, 128)
PLACEHOLDER = (148, 163, 184)
TITLE_MAX = 90
SUB_MAX = 140

_font_cache: dict = {}
_photo_cache: dict[str, tuple[float, bytes]] = {}   # product id -> (time, picture bytes)
PHOTO_TTL = 600     # seconds; editing text re-renders often, the store picture is downloaded once
PHOTO_KEEP = 30


def _font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    key = (path, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(str(path), size)
    return _font_cache[key]


def details_from(description: str) -> str:
    """A short details line from the product description: no HTML, first line or sentence, at most 140 letters."""
    text = re.sub(r"<br\s*/?>|</p>|</li>|</div>", "\n", description or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip(" -•*\t")
        if len(line) >= 3:
            if len(line) > SUB_MAX:
                cut = line[:SUB_MAX]
                line = cut[:cut.rfind(" ")] if " " in cut[40:] else cut
            return line
    return ""


def products() -> list[dict]:
    """Products for the picker: everything the knowledge base has (active), with its picture and details line."""
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM products WHERE (status='active' OR status='') AND name!='' ORDER BY category, name")]
    extra = library.extras([r["id"] for r in rows])
    out = []
    for r in rows:
        files = extra.get(r["id"], {}).get("files") or []
        pic = library.picture_url(r, files)
        out.append({"id": r["id"], "name": r["name"], "category": r["category"] or "",
                    "pic": library.thumb_url(r["id"], pic), "details": details_from(r.get("description") or ""),
                    "link": library.product_link(r)})
    return out


async def product_photo(pid: str) -> bytes | None:
    """The product's picture: the store picture (arambhika.com), else the first picture added in the knowledge base."""
    hit = _photo_cache.get(pid)
    if hit and time.monotonic() - hit[0] < PHOTO_TTL:
        return hit[1]
    with db.connect() as c:
        row = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not row:
        return None
    data = None
    url = library.zoho_image_url(row)
    if url:
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                r = await client.get(url)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                data = r.content
        except httpx.HTTPError:
            data = None
    if not data:
        for f in library.list_files(pid):
            if f["mime"].startswith("image/") and library.file_path(f).exists():
                data = library.file_path(f).read_bytes()
                break
    if data:
        if len(_photo_cache) >= PHOTO_KEEP:
            _photo_cache.pop(min(_photo_cache, key=lambda k: _photo_cache[k][0]))
        _photo_cache[pid] = (time.monotonic(), data)
    return data


def _wrap(d: ImageDraw.ImageDraw, text: str, fnt, max_w: int, max_lines: int) -> list[str]:
    words, lines, line = (text or "").split(), [], ""
    for w in words:
        t = f"{line} {w}" if line else w
        if d.textlength(t, font=fnt) <= max_w or not line:
            line = t
        else:
            lines.append(line)
            line = w
    if line:
        lines.append(line)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while len(last) > 1 and d.textlength(last + "...", font=fnt) > max_w:
            last = last[:-1]
        lines[-1] = last + "..."
    return lines


def _star(d: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill) -> None:
    import math
    pts = []
    for i in range(10):
        rad = r if i % 2 == 0 else r * 0.42
        a = -math.pi / 2 + i * math.pi / 5
        pts.append((cx + rad * math.cos(a), cy + rad * math.sin(a)))
    d.polygon(pts, fill=fill)


def _frame(d: ImageDraw.ImageDraw, h: int, kind: str) -> None:
    if kind not in FRAME_COLOR:
        return
    color = FRAME_COLOR[kind]
    d.rectangle((12, 12, W - 13, h - 13), outline=color, width=18)     # 18 px line centred on 21 px, as in the design
    d.rectangle((41, 41, W - 42, h - 42), outline=color, width=3)
    if kind != "gold":
        return
    d.rectangle((W // 2 - 170, 12, W // 2 + 170, 68), fill=color)
    f = _font(FONT_BOLD, 32)
    label = "PREMIUM"
    tw = d.textlength(label, font=f)
    x0 = W / 2 - (tw + 40) / 2
    _star(d, x0 + 14, 40, 15, "white")
    d.text((x0 + 40, 52), label, font=f, fill="white", anchor="ls")


def render(title: str, details: str, photo: bytes | None, fmt: str = "portrait", frame: str = "teal") -> bytes:
    """The card as PNG bytes."""
    fmt = fmt if fmt in FORMATS else "portrait"
    frame = frame if frame in FRAMES else "teal"
    h = FORMATS[fmt][1]
    shorts = fmt == "shorts"
    pad = 60 if frame == "none" else 96
    title = re.sub(r"\s+", " ", title or "").strip()[:TITLE_MAX]
    details = re.sub(r"\s+", " ", details or "").strip()[:SUB_MAX]

    im = Image.new("RGB", (W, h), "white")
    d = ImageDraw.Draw(im)

    y = 140 if shorts else 44 if frame == "none" else 80
    try:
        logo = Image.open(LOGO).convert("RGBA")
        lh = 110 if h == 1080 else 130
        lw = round(logo.width / logo.height * lh)
        logo = logo.resize((lw, lh), Image.LANCZOS)
        im.paste(logo, ((W - lw) // 2, y), logo)
        y += lh
    except OSError:
        pass

    ft, fs = _font(FONT_BOLD, 58), _font(FONT_REG, 36)
    tl = _wrap(d, title, ft, W - pad * 2, 2) if title else []
    sl = _wrap(d, details, fs, W - pad * 2, 2) if details else []
    th, sh = len(tl) * 70, len(sl) * 46
    gap = 8 if tl and sl else 0
    text_top = h - (380 if shorts else pad) - (th + gap + sh)

    top, bottom = y + 24, text_top - 28
    box_w, box_h = W - pad * 2, max(100, bottom - top)
    pic = None
    if photo:
        try:
            pic = ImageOps.exif_transpose(Image.open(io.BytesIO(photo)))
            pic.load()
        except Exception:
            pic = None
    if pic:
        r = min(box_w / pic.width, box_h / pic.height)
        dw, dh = max(1, round(pic.width * r)), max(1, round(pic.height * r))
        pic = pic.convert("RGBA").resize((dw, dh), Image.LANCZOS)
        im.paste(pic, ((W - dw) // 2, round(top + (box_h - dh) / 2)), pic)
    else:
        x0, y0, x1, y1 = pad + 60, top + 10, W - pad - 60, top + box_h - 10
        for x in range(x0, x1, 24):                       # dashed box, as in the design
            d.line((x, y0, min(x + 14, x1), y0), fill=(213, 221, 227), width=3)
            d.line((x, y1, min(x + 14, x1), y1), fill=(213, 221, 227), width=3)
        for yy in range(y0, y1, 24):
            d.line((x0, yy, x0, min(yy + 14, y1)), fill=(213, 221, 227), width=3)
            d.line((x1, yy, x1, min(yy + 14, y1)), fill=(213, 221, 227), width=3)
        d.text((W / 2, top + box_h / 2 + 12), "Add a product photo", font=_font(FONT_REG, 34), fill=PLACEHOLDER,
               anchor="ms")

    for i, t in enumerate(tl):
        d.text((W / 2, text_top + 52 + i * 70), t, font=ft, fill=TITLE_COLOR, anchor="ms")
    for i, t in enumerate(sl):
        d.text((W / 2, text_top + th + gap + 34 + i * 46), t, font=fs, fill=SUB_COLOR, anchor="ms")
    _frame(d, h, frame)

    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def file_name(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:60]
    return f"{slug or 'product-card'}.png"
