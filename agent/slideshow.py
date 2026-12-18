"""Non-AI picture Shorts: turn a few pictures into a vertical 1080x1920 video with moving pictures, flashes,
slide transitions, text that fades in, the brand strips and background music. Pillow draws the frames and
ffmpeg encodes them: no Claude, no HeyGen, no cost.

It runs as its own low-priority process so the dashboard and WhatsApp replies stay quick on the 1 CPU server:
    python -m agent.slideshow job.json
job.json: {"out", "progress", "slides": [{"path", "lines": [3 strings]}], "per", "music", "phone", "website", "shift"}
The progress file gets a number from 0 to 100 while it works.

Layout:
  top strip      white: logo left, website right
  middle         the picture over a soft blurred copy of itself, slowly zooming or panning; its 3 detail lines
                 fade in one after another in a dark card near the bottom
  bottom strip   dark: WhatsApp / Call and the number
  end card       last 2 seconds: "WhatsApp / Call", the number and the website, big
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

BRAND = Path(__file__).parent / "static" / "brand"
LOGO = BRAND / "logo.png"
FONT_REG = BRAND / "Poppins-Regular.ttf"
FONT_MED = BRAND / "Poppins-Medium.ttf"
FONT_BOLD = BRAND / "Poppins-SemiBold.ttf"

W, H = 1080, 1920
FPS = 30
TOP_H = 170
BOTTOM_H = 170
MID_Y = TOP_H
MID_H = H - TOP_H - BOTTOM_H          # 1580
OVERSCAN = 1.12                       # pictures are drawn a little bigger so they can zoom without going soft
MAX_SECONDS = 30.0                    # Saurabh: no video longer than 30 seconds
END_SECONDS = 2.0                     # contact card at the end
MIN_PER = 2.0                         # seconds per picture at the least
MAX_PICTURES = 12
TRANSITION = 0.5                      # seconds a slide or flash transition takes

INK = (33, 37, 41)
ACCENT = (43, 95, 142)
BAR = (30, 34, 38)
BAR_SUB = (190, 200, 210)
WA_GREEN = (37, 211, 102)
PAGE = (240, 242, 245)

MOTIONS = ("zoom_in", "pan_right", "zoom_out", "pan_up", "pan_left", "zoom_in_up")
TRANSITIONS = ("slide_left", "flash", "slide_up", "flash")


def font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size)


def timing(n: int, per: float) -> tuple[float, float]:
    """Seconds per picture and total length, never over 30 seconds."""
    n = max(1, n)
    per = max(MIN_PER, min(float(per or 4), (MAX_SECONDS - END_SECONDS) / n))
    return per, round(n * per + END_SECONDS, 2)


def ease(p: float) -> float:
    p = min(1.0, max(0.0, p))
    return p * p * (3 - 2 * p)


# ---------- drawing that happens once ----------

def wrap(draw: ImageDraw.ImageDraw, text: str, f: ImageFont.FreeTypeFont, width: int, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        test = f"{cur} {w}".strip()
        if draw.textlength(test, font=f) <= width or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and draw.textlength(lines[-1] + "…", font=f) > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "…"
    return lines


def fit_font(draw, text: str, path: Path, size: int, width: int, smallest: int) -> ImageFont.FreeTypeFont:
    while size > smallest and draw.textlength(text, font=font(path, size)) > width:
        size -= 2
    return font(path, size)


def top_strip(website: str) -> Image.Image:
    im = Image.new("RGB", (W, TOP_H), "white")
    d = ImageDraw.Draw(im)
    if LOGO.exists():
        logo = Image.open(LOGO).convert("RGBA")
        logo.thumbnail((520, 108))
        im.paste(logo, (36, (TOP_H - logo.height) // 2), logo)
    f = fit_font(d, website, FONT_MED, 40, 440, 26)
    tw = d.textlength(website, font=f)
    d.text((W - 40 - tw, TOP_H // 2), website, font=f, fill=ACCENT, anchor="lm")
    d.rectangle((0, TOP_H - 6, W, TOP_H), fill=ACCENT)
    return im


def wa_badge(size: int) -> Image.Image:
    """A round green badge with a simple phone handset, drawn here (no outside icon)."""
    s = size * 4
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse((0, 0, s - 1, s - 1), fill=WA_GREEN)
    hand = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(hand)
    # handset: a thick curve from the ear piece (top left) to the mouth piece (bottom right)
    w = s // 9
    r0 = s * 0.25
    box = (s / 2 - r0, s / 2 - r0, s / 2 + r0, s / 2 + r0)
    d.arc(box, 95, 265, fill="white", width=w)
    for ang in (95, 265):
        a = math.radians(ang)
        cx, cy = s / 2 + (r0 - w / 2) * math.cos(a), s / 2 + (r0 - w / 2) * math.sin(a)
        dx, dy = s * 0.11, s * 0.065
        d.rounded_rectangle((cx - 2, cy - dy, cx + dx, cy + dy), radius=int(dy), fill="white")
    hand = hand.rotate(45, resample=Image.BICUBIC)   # tilted like the usual phone sign
    im.alpha_composite(hand)
    return im.resize((size, size), Image.LANCZOS)


def bottom_strip(phone: str) -> Image.Image:
    im = Image.new("RGB", (W, BOTTOM_H), BAR)
    d = ImageDraw.Draw(im)
    badge = wa_badge(96)
    label = "WhatsApp / Call"
    fl = font(FONT_MED, 34)
    fp = fit_font(d, phone, FONT_BOLD, 66, 700, 40)
    width = badge.width + 28 + max(d.textlength(label, font=fl), d.textlength(phone, font=fp))
    x = int((W - width) / 2)
    im.paste(badge, (x, (BOTTOM_H - badge.height) // 2), badge)
    tx = x + badge.width + 28
    d.text((tx, 50), label, font=fl, fill=BAR_SUB, anchor="lm")
    d.text((tx, 108), phone, font=fp, fill="white", anchor="lm")
    return im


def slide_canvas(path: str) -> Image.Image:
    """The picture over a soft, darker, blurred copy of itself, a little bigger than the middle area."""
    cw, ch = round(W * OVERSCAN), round(MID_H * OVERSCAN)
    src = ImageOps.exif_transpose(Image.open(path))
    src.load()
    if src.mode in ("RGBA", "LA", "P"):
        src = src.convert("RGBA")
        bg = Image.new("RGB", src.size, "white")
        bg.paste(src, mask=src.split()[-1])
        src = bg
    src = src.convert("RGB")
    # blurred background, done at quarter size so it is cheap
    small = ImageOps.fit(src, (cw // 4, ch // 4), Image.BILINEAR)
    small = small.filter(ImageFilter.GaussianBlur(14))
    small = Image.blend(small, Image.new("RGB", small.size, (24, 28, 32)), 0.35)
    canvas = small.resize((cw, ch), Image.BILINEAR)
    # the picture itself, in the upper part so the detail card does not cover it
    box_w, box_h = int(cw * 0.86), int(ch * 0.54)
    fg = src.copy()
    fg.thumbnail((box_w, box_h), Image.LANCZOS)
    if fg.width < box_w * 0.75 and fg.height < box_h * 0.75:   # small picture: grow it a bit
        k = min(box_w * 0.85 / fg.width, box_h * 0.85 / fg.height)
        fg = fg.resize((int(fg.width * k), int(fg.height * k)), Image.LANCZOS)
    x, y = (cw - fg.width) // 2, int(ch * 0.355 - fg.height / 2)
    shadow = Image.new("L", (fg.width + 80, fg.height + 80), 0)
    ImageDraw.Draw(shadow).rounded_rectangle((40, 40, 40 + fg.width, 40 + fg.height), 24, fill=120)
    shadow = shadow.filter(ImageFilter.GaussianBlur(18))
    canvas.paste((0, 0, 0), (x - 40, y - 28), shadow)
    mask = Image.new("L", fg.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, fg.width - 1, fg.height - 1), 22, fill=255)
    canvas.paste(fg, (x, y), mask)
    return canvas


@dataclass
class TextPiece:
    image: Image.Image          # RGBA
    x: int
    y: int
    start: float                # seconds after the slide starts
    rise: int = 34              # pixels it moves up while fading in
    _alpha: dict = field(default_factory=dict)

    def faded(self, a: float) -> Image.Image:
        key = round(a, 2)
        if key not in self._alpha:
            if len(self._alpha) > 40:
                self._alpha.clear()
            alpha = self.image.getchannel("A").point(lambda v: int(v * key))
            self._alpha[key] = alpha
        return self._alpha[key]


def detail_card(lines: list[str]) -> list[TextPiece]:
    """The 3 detail lines in a dark card near the bottom of the middle area. Empty lines are left out."""
    lines = [" ".join((s or "").split())[:80] for s in lines][:3]
    if not any(lines):
        return []
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    inner = W - 2 * 60 - 2 * 44
    blocks = []
    for i, text in enumerate(lines):
        if not text:
            continue
        f = font(FONT_BOLD, 62) if i == 0 else font(FONT_MED, 44)
        rows = wrap(probe, text, f, inner, 2)
        lh = int(f.size * 1.28)
        im = Image.new("RGBA", (inner, lh * len(rows) + 8), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        for r, row in enumerate(rows):
            if i == 0:
                d.text((0, r * lh), row, font=f, fill="white")
            else:
                if r == 0:
                    d.ellipse((2, lh // 2 - 9, 20, lh // 2 + 9), fill=WA_GREEN)
                d.text((36, r * lh), row, font=f, fill=(225, 231, 236))
        blocks.append((i, im))
    gap = 18
    content_h = sum(b.height for _, b in blocks) + gap * (len(blocks) - 1)
    card_h = content_h + 2 * 38
    card_y = MID_H - 48 - card_h
    card = Image.new("RGBA", (W - 2 * 60, card_h), (0, 0, 0, 0))
    ImageDraw.Draw(card).rounded_rectangle((0, 0, card.width - 1, card_h - 1), 30, fill=(18, 22, 26, 196))
    ImageDraw.Draw(card).rounded_rectangle((0, 0, 12, card_h - 1), 6, fill=ACCENT + (255,))
    pieces = [TextPiece(card, 60, card_y, 0.15, rise=20)]
    y = card_y + 38
    for n, (i, im) in enumerate(blocks):
        pieces.append(TextPiece(im, 60 + 44, y, 0.45 + 0.4 * n))
        y += im.height + gap
    return pieces


def end_card(phone: str, website: str) -> tuple[Image.Image, list[TextPiece]]:
    bg = Image.new("RGB", (W, MID_H), "white")   # the logo has a white background
    d = ImageDraw.Draw(bg)
    d.rectangle((0, MID_H - 260, W, MID_H), fill=PAGE)
    pieces = []
    y = 420
    if LOGO.exists():
        logo = Image.open(LOGO).convert("RGBA")
        logo.thumbnail((800, 220))
        pieces.append(TextPiece(logo, (W - logo.width) // 2, y, 0.05, rise=24))
        y += logo.height + 110
    for text, f, color, start in (("WhatsApp / Call", font(FONT_MED, 56), (90, 98, 106), 0.25),
                                  (phone, font(FONT_BOLD, 104), INK, 0.4),
                                  (website, font(FONT_MED, 58), ACCENT, 0.6)):
        tw = int(d.textlength(text, font=f)) + 10
        im = Image.new("RGBA", (tw, int(f.size * 1.4)), (0, 0, 0, 0))
        ImageDraw.Draw(im).text((0, 0), text, font=f, fill=color)
        pieces.append(TextPiece(im, (W - tw) // 2, y, start))
        y += im.height + 40
    return bg, pieces


# ---------- per frame ----------

def motion_window(kind: str, p: float) -> tuple[float, float, float]:
    """Centre (0..1 of the canvas) and zoom for one moment of a slide. zoom 1 = whole canvas, OVERSCAN = 1:1."""
    p = ease(p) * 0.85 + p * 0.15
    z0, z1 = 1.0, OVERSCAN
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


def view(canvas: Image.Image, kind: str, p: float) -> Image.Image:
    cx, cy, z = motion_window(kind, p)
    cw, ch = canvas.size
    ww, wh = cw / z, ch / z
    x0 = min(max(cx * cw - ww / 2, 0), cw - ww)
    y0 = min(max(cy * ch - wh / 2, 0), ch - wh)
    return canvas.transform((W, MID_H), Image.AFFINE, (ww / W, 0, x0, 0, wh / MID_H, y0), resample=Image.BILINEAR)


def draw_text(mid: Image.Image, pieces: list[TextPiece], local: float) -> None:
    for t in pieces:
        a = ease((local - t.start) / 0.45)
        if a <= 0:
            continue
        y = t.y + int(round(t.rise * (1 - a)))
        if a >= 1:
            mid.paste(t.image, (t.x, y), t.image)
        else:
            mid.paste(t.image, (t.x, y), t.faded(a))


@dataclass
class Slide:
    canvas: Image.Image | None
    motion: str
    pieces: list[TextPiece]
    start: float
    length: float
    still: Image.Image | None = None     # end card background (does not move)

    def frame(self, t: float) -> Image.Image:
        local = t - self.start
        if self.still is not None:
            mid = self.still.copy()
        else:
            mid = view(self.canvas, self.motion, local / self.length)
        draw_text(mid, self.pieces, local)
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
    if i == 0 and t < 0.35:                                 # opening flash
        return flash(cur.frame(t), 1 - t / 0.35)
    kind = TRANSITIONS[(i - 1) % len(TRANSITIONS)] if i else ""
    if i + 1 < len(slides) and t > cur.start + cur.length - half:
        nxt, kind = slides[i + 1], TRANSITIONS[i % len(TRANSITIONS)]
        a_slide, b_slide, p = cur, nxt, (t - (cur.start + cur.length - half)) / TRANSITION
    elif i > 0 and t < cur.start + half:
        a_slide, b_slide, p = slides[i - 1], cur, (t - (cur.start - half)) / TRANSITION
    else:
        return cur.frame(t)
    if b_slide.still is not None:
        kind = "flash"
    if kind == "flash":   # quick white flash: out to white, in from white
        if p < 0.5:
            return flash(a_slide.frame(t), p / 0.5)
        return flash(b_slide.frame(t), (1 - p) / 0.5)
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


def ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def build(job: dict) -> list[Slide]:
    items = job["slides"][:MAX_PICTURES]
    per, total = timing(len(items), job.get("per", 4))
    shift = int(job.get("shift") or 0)      # auto videos start the moves at a different place each time
    slides = []
    for k, it in enumerate(items):
        slides.append(Slide(slide_canvas(it["path"]), MOTIONS[(k + shift) % len(MOTIONS)], detail_card(it.get("lines") or []),
                            k * per, per))
    bg, pieces = end_card(job.get("phone") or "93155 45821", job.get("website") or "www.arambhika.com")
    slides.append(Slide(None, "", pieces, len(items) * per, END_SECONDS, still=bg))
    return slides


def render(job: dict) -> None:
    progress = Path(job["progress"]) if job.get("progress") else None

    def say(pct: float) -> None:
        if progress:
            progress.write_text(str(int(pct)))

    say(1)
    if not job.get("slides"):
        raise ValueError("No pictures")
    _, total = timing(len(job["slides"][:MAX_PICTURES]), job.get("per", 4))
    slides = build(job)
    say(5)
    frame = Image.new("RGB", (W, H))
    frame.paste(top_strip(job.get("website") or "www.arambhika.com"), (0, 0))
    frame.paste(bottom_strip(job.get("phone") or "93155 45821"), (0, H - BOTTOM_H))
    out = Path(job["out"])
    tmp = out.with_suffix(".part.mp4")
    cmd = [ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-"]
    music = job.get("music") or ""
    if music and Path(music).exists():
        fade = max(0.0, total - 1.5)
        cmd += ["-stream_loop", "-1", "-i", music, "-map", "0:v", "-map", "1:a",
                "-af", f"afade=t=in:d=0.4,afade=t=out:st={fade:.2f}:d=1.5,volume=0.9",
                "-c:a", "aac", "-b:a", "128k"]
    cmd += ["-t", f"{total:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
            "-r", str(FPS), "-movflags", "+faststart", str(tmp)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    frames = int(round(total * FPS))
    try:
        for n in range(frames):
            t = n / FPS
            frame.paste(compose(slides, t), (0, MID_Y))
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
    frame.paste(compose(slides, t), (0, MID_Y))
    return frame


if __name__ == "__main__":
    job_file = Path(sys.argv[1])
    try:
        render(json.loads(job_file.read_text()))
    except Exception as e:   # the parent reads this file for the reason
        (job_file.parent / "error.txt").write_text(str(e)[:500])
        raise
