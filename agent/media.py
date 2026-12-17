"""Photos, files, voice notes and videos that customers send on WhatsApp.

When a message with media arrives we download it from Meta (their links expire), keep it under
DATA_DIR/wa_media, and prepare what the agent can read:
  - photos and stickers: shown to Claude as images (made smaller first, to keep the cost low)
  - PDFs: given to Claude as a document
  - Word, Excel, text and CSV files: their text is pulled out and given to Claude
  - voice notes and audio: turned into text on this server (free, faster-whisper), if that is installed
  - videos: one picture from the video, plus the spoken words
Only the latest messages since the agent's last reply are shown to Claude in full. Older ones appear as
the short note Claude wrote about them, so the same photo is not paid for again on every reply.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import mimetypes
import re
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import httpx

from . import config, db

log = logging.getLogger("agent.media")

MAX_BYTES = 25 * 1024 * 1024        # bigger files are kept as a note only
PDF_MAX_BYTES = 8 * 1024 * 1024     # PDFs above this are not sent to Claude (cost and request size)
MAX_AUDIO_SECONDS = 300             # longer voice notes are not transcribed
IMAGE_SIDE = 1568                   # Claude does not use more pixels than this
TEXT_LIMIT = 15000                  # characters of a Word/Excel/text file given to Claude
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
TEXT_TYPES = {"text/plain", "text/csv", "text/tab-separated-values"}
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def folder() -> Path:
    d = config.DATA_DIR / "wa_media"
    d.mkdir(parents=True, exist_ok=True)
    return d


def path_of(meta: dict) -> Path | None:
    name = (meta.get("media") or {}).get("file")
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    p = folder() / name
    return p if p.exists() else None


def poster_of(meta: dict) -> Path | None:
    name = (meta.get("media") or {}).get("poster")
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    p = folder() / name
    return p if p.exists() else None


def _ext(mime: str, filename: str) -> str:
    suffix = Path(filename).suffix.lower() if filename else ""
    if re.fullmatch(r"\.[a-z0-9]{1,6}", suffix or ""):
        return suffix
    guess = {"audio/ogg": ".ogg", "image/jpeg": ".jpg", "image/webp": ".webp", "audio/mpeg": ".mp3",
             "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/amr": ".amr", "video/mp4": ".mp4",
             "video/3gpp": ".3gp"}.get(mime) or mimetypes.guess_extension(mime or "") or ".bin"
    return guess


# ---------- download from Meta ----------

async def download(media_id: str) -> tuple[bytes, str]:
    """Fetch a customer's file from WhatsApp. Returns (bytes, mime type). Tests replace this."""
    from .whatsapp import GRAPH_VERSION
    token = config.get("WA_ACCESS_TOKEN")
    if not token:
        raise RuntimeError("WhatsApp token not set (Keys page)")
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        r = await client.get(f"https://graph.facebook.com/{GRAPH_VERSION}/{media_id}", headers=headers)
        info = r.json() if r.content else {}
        if r.status_code >= 400 or "url" not in info:
            err = info.get("error", {}) if isinstance(info, dict) else {}
            raise RuntimeError(f"Meta {err.get('code', r.status_code)}: {err.get('message', r.text[:200])}")
        if int(info.get("file_size") or 0) > MAX_BYTES:
            raise RuntimeError(f"file is {int(info['file_size']) // (1024 * 1024)} MB, bigger than we keep")
        f = await client.get(info["url"], headers=headers)
        if f.status_code >= 400:
            raise RuntimeError(f"download failed ({f.status_code})")
        if len(f.content) > MAX_BYTES:
            raise RuntimeError("file too big")
        return f.content, (info.get("mime_type") or f.headers.get("content-type") or "").split(";")[0].strip()


# ---------- reading files ----------

def _xml_text(xml: bytes) -> str:
    t = re.sub(rb"</w:p>|</row>|<w:br/>", b"\n", xml)
    t = re.sub(rb"</c>|</si>", b" | ", t)
    t = re.sub(rb"<[^>]+>", b"", t)
    import html
    return html.unescape(t.decode("utf-8", "ignore"))


def office_text(data: bytes, mime: str) -> str:
    """Plain text from a Word (.docx) or Excel (.xlsx) file, without extra libraries."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if mime == DOCX:
            return _xml_text(z.read("word/document.xml"))
        strings: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            strings = [re.sub(r"<[^>]+>", "", s) for s in
                       re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8", "ignore"), re.S)]
        rows_out = []
        for name in sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet")):
            xml = z.read(name).decode("utf-8", "ignore")
            for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
                cells = []
                for attrs, inner in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                    v = re.search(r"<v>(.*?)</v>", inner, re.S) or re.search(r"<t[^>]*>(.*?)</t>", inner, re.S)
                    val = v.group(1) if v else ""
                    if 't="s"' in attrs and val.isdigit() and int(val) < len(strings):
                        val = strings[int(val)]
                    cells.append(val)
                if any(c.strip() for c in cells):
                    rows_out.append(" | ".join(cells))
        import html
        return html.unescape("\n".join(rows_out))


def small_image(data: bytes) -> tuple[bytes, str]:
    """A JPEG no bigger than Claude uses, so a 12 MP phone photo costs the same as a small one."""
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    im.seek(0)
    im = im.convert("RGB")
    im.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue(), "image/jpeg"


def video_frame(path: Path) -> bytes | None:
    """One picture from about 1 second into a video (the start is often black)."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        for ss in ("1", "0"):
            r = subprocess.run([exe, "-v", "error", "-ss", ss, "-i", str(path), "-frames:v", "1", "-f", "image2",
                                "-vcodec", "mjpeg", "pipe:1"], capture_output=True, timeout=60)
            if r.returncode == 0 and r.stdout:
                return r.stdout
    except Exception as e:
        log.warning("video frame failed: %s", e)
    return None


def _transcribe_sync(path: str) -> str:
    from faster_whisper import WhisperModel  # optional; installed from requirements.txt
    name = db.get_setting("voice_model") or "small"
    model = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=1,
                         download_root=str(config.DATA_DIR / "whisper"))
    segments, info = model.transcribe(path, beam_size=1, vad_filter=True)
    if info.duration and info.duration > MAX_AUDIO_SECONDS:
        return ""
    text = " ".join(s.text.strip() for s in segments).strip()
    del model  # free the memory again: the server is small
    return text


async def transcribe(path: Path) -> str:
    """Spoken words in a voice note or video, as text. Raises if it could not be done. Tests replace this."""
    return await asyncio.wait_for(asyncio.to_thread(_transcribe_sync, str(path)), timeout=240)


# ---------- the incoming message ----------

def _set_meta(mid: int, **fields: Any) -> dict:
    m = db.get_message(mid)
    meta = json.loads((m["meta"] if m else "") or "{}")
    meta.update(fields)
    db.update_message(mid, meta=json.dumps(meta))
    return meta


async def save_inbound(mid: int, info: dict) -> dict:
    """Download the customer's file, keep it, and pull out what the agent can read. Never raises."""
    kind = info.get("kind", "")
    try:
        data, mime = await download(info["id"])
    except Exception as e:
        db.log("error", f"Could not download the customer's {kind} from WhatsApp: {e}")
        return _set_meta(mid, media={"kind": kind, "error": str(e), "mime": info.get("mime", ""),
                                     "name": info.get("filename", "")})
    mime = mime or info.get("mime", "") or "application/octet-stream"
    name = f"{mid}{_ext(mime, info.get('filename', ''))}"
    path = folder() / name
    path.write_bytes(data)
    rec: dict[str, Any] = {"kind": kind, "file": name, "mime": mime, "name": info.get("filename", ""),
                           "size": len(data), "voice": bool(info.get("voice"))}
    try:
        if mime in (DOCX, XLSX):
            rec["text"] = office_text(data, mime)[:TEXT_LIMIT]
        elif mime in TEXT_TYPES or (info.get("filename", "").lower().endswith((".txt", ".csv"))):
            rec["text"] = data.decode("utf-8", "ignore")[:TEXT_LIMIT]
        if kind == "video":
            frame = video_frame(path)
            if frame:
                (folder() / f"{mid}-poster.jpg").write_bytes(frame)
                rec["poster"] = f"{mid}-poster.jpg"
    except Exception as e:
        log.warning("could not read %s: %s", name, e)
    if kind in ("audio", "video") or mime.startswith("audio/"):
        try:
            words = await transcribe(path)
            rec["transcript"] = words
            if not words and kind != "video":
                rec["transcript_error"] = "no speech found, or longer than 5 minutes"
        except Exception as e:
            rec["transcript_error"] = "voice notes can't be turned into text on this server yet" \
                if isinstance(e, ImportError) else str(e)[:200]
            db.log("error", f"Could not turn the customer's {kind} into text: {rec['transcript_error']}")
    meta = _set_meta(mid, media=rec)
    if rec.get("transcript"):
        m = db.get_message(mid)
        db.update_message(mid, body=f"{m['body']}\n\U0001F3A4 \"{rec['transcript'][:1500]}\"")
    db.log("whatsapp", f"Saved customer's {kind} ({mime}, {len(data) // 1024} KB)")
    return meta


# ---------- what Claude sees ----------

def _b64(data: bytes) -> str:
    return base64.standard_b64encode(data).decode()


def blocks_for(row: Any, full: bool) -> list[dict[str, Any]]:
    """Content blocks for one stored incoming message. full=False gives text only (older messages)."""
    meta = json.loads(row["meta"] or "{}")
    rec = meta.get("media") or {}
    body = row["body"] or "[empty]"
    if not rec:
        return [{"type": "text", "text": body}]
    if rec.get("error"):
        return [{"type": "text", "text": f"{body}\n(Our server could not download this file: {rec['error']}. "
                                         "Ask the customer to send it again or type the details.)"}]
    out: list[dict[str, Any]] = []
    note = meta.get("seen")
    if not full:
        return [{"type": "text", "text": body + (f"\n(What it showed: {note})" if note else "")}]
    p = path_of(meta)
    mime = rec.get("mime", "")
    try:
        if p and (mime in IMAGE_TYPES or rec.get("kind") in ("image", "sticker")):
            data, mt = small_image(p.read_bytes())
            out.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": _b64(data)}})
        elif p and mime == "application/pdf":
            if rec.get("size", 0) <= PDF_MAX_BYTES:
                out.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                           "data": _b64(p.read_bytes())},
                            "title": rec.get("name") or "customer file"})
            else:
                body += "\n(This PDF is too big for you to read; ask what they need from it.)"
        elif rec.get("text"):
            out.append({"type": "text", "text": f"Text of the customer's file {rec.get('name') or ''}:\n{rec['text']}"})
        if rec.get("kind") == "video":
            poster = poster_of(meta)
            if poster:
                out.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": _b64(small_image(poster.read_bytes())[0])}})
    except Exception as e:
        log.warning("could not attach media of message %s: %s", row["id"], e)
    if rec.get("transcript_error") and rec.get("kind") == "audio":
        body += ("\n(We could not listen to this voice note. Politely ask them to type the main points, "
                 "and say the team will also listen to it.)")
    elif rec.get("kind") not in ("image", "sticker", "video", "audio") and not out and mime != "application/pdf":
        body += f"\n(File type {mime or 'unknown'} can't be opened here; ask what it contains if it matters.)"
    out.append({"type": "text", "text": body})
    return out
