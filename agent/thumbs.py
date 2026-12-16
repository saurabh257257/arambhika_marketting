"""Small pictures for the dashboard.

Zoho product photos and HeyGen presenter photos are full size (often 1 MB or more each). The Create and
Products pages show dozens of them, which made the pages crawl. Here each one is downloaded once, shrunk to a
small JPEG on this server, kept on disk and served with a long browser cache. Video posters are made the same
way from the kept video file with ffmpeg, so the Library no longer loads every video to show a frame.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import shutil
from pathlib import Path

import httpx

from . import config

log = logging.getLogger("agent.thumbs")
SIZE = 240
_sem = asyncio.Semaphore(3)       # 1 vCPU: shrink a few at a time
_locks: dict[str, asyncio.Lock] = {}


def thumbs_dir() -> Path:
    d = config.DATA_DIR / "thumbs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def shrink(data: bytes, size: int = SIZE) -> bytes:
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    im.draft("RGB", (size * 2, size * 2))   # JPEG: decode at reduced size, much faster
    im.load()
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    im = im.convert("RGB")
    im.thumbnail((size, size))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def _path(source: str) -> Path:
    return thumbs_dir() / (hashlib.sha1(source.encode()).hexdigest()[:20] + ".jpg")


async def from_url(url: str) -> Path | None:
    """Small copy of a picture on the web, made once and kept."""
    return await _make(url, lambda: _download(url))


async def from_file(path: Path) -> Path | None:
    """Small copy of a picture kept on this server."""
    st = path.stat() if path.exists() else None
    if not st:
        return None
    return await _make(f"file:{path}:{st.st_mtime_ns}", lambda: asyncio.to_thread(path.read_bytes))


async def _download(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        r = await client.get(url)
        r.raise_for_status()
        return r.content


async def _make(source: str, fetch) -> Path | None:
    out = _path(source)
    if out.exists():
        return out
    lock = _locks.setdefault(source, asyncio.Lock())
    async with lock:
        if out.exists():
            return out
        async with _sem:
            try:
                data = await fetch()
                small = await asyncio.to_thread(shrink, data)
            except Exception as e:
                log.warning("thumbnail for %s failed: %s", source[:120], e)
                return None
        tmp = out.with_suffix(".tmp")
        tmp.write_bytes(small)
        tmp.replace(out)
    _locks.pop(source, None)
    return out


async def poster(video: Path) -> Path | None:
    """First frame (at 1 second) of a kept video, as a small JPEG."""
    from .adstyle import ffmpeg_exe
    st = video.stat() if video.exists() else None
    if not st:
        return None
    out = _path(f"poster:{video}:{st.st_mtime_ns}")
    if out.exists():
        return out
    lock = _locks.setdefault(str(out), asyncio.Lock())
    async with lock:
        if out.exists():
            return out
        async with _sem:
            cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-ss", "1", "-i", str(video), "-frames:v", "1",
                   "-vf", f"scale={SIZE * 2}:-2", "-q:v", "5", "-y", str(out.with_suffix(".tmp.jpg"))]
            nice = shutil.which("nice")
            if nice:
                cmd = [nice, "-n", "10", *cmd]
            try:
                proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                            stderr=asyncio.subprocess.PIPE)
                await asyncio.wait_for(proc.communicate(), 30)
            except Exception as e:
                log.warning("poster for %s failed: %s", video, e)
                return None
        tmp = out.with_suffix(".tmp.jpg")
        if not tmp.exists() or tmp.stat().st_size == 0:
            return None
        tmp.replace(out)
    _locks.pop(str(out), None)
    return out
