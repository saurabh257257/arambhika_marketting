"""Per-product extras for the knowledge base: notes and files (pictures, datasheets) the agent can pick from.

Files are stored on the server under DATA_DIR/files, never in git. Only logged-in users can open them.
"""
from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from . import config, db

SCHEMA = """
CREATE TABLE IF NOT EXISTS product_notes (
    product_id TEXT PRIMARY KEY,
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS product_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL DEFAULT '',
    stored_name TEXT NOT NULL,
    mime TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_product_files ON product_files(product_id, id);
"""

MAX_BYTES = 20 * 1024 * 1024
ALLOWED = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
    ".pdf": "application/pdf", ".mp4": "video/mp4", ".mov": "video/quicktime",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def init() -> None:
    with db.connect() as c:
        c.executescript(SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(products)")}
        for col in ("image_doc_id", "image_name"):
            if col not in cols:
                c.execute(f"ALTER TABLE products ADD COLUMN {col} TEXT DEFAULT ''")


def files_dir() -> Path:
    d = config.DATA_DIR / "files"
    d.mkdir(parents=True, exist_ok=True)
    return d


def zoho_image_url(p: Any) -> str:
    """Picture of a product on the Zoho Commerce store (same pattern the store pages use)."""
    doc, name = _get(p, "image_doc_id"), _get(p, "image_name")
    if not doc or not name:
        return ""
    parts = urlsplit(db.get_setting("store_product_url") or "https://www.arambhika.com/product/")
    # arambhika.com serves Zoho pictures at /zimg/<document id>/<file name> (checked on the live site).
    return f"{parts.scheme}://{parts.netloc}/zimg/{doc}/{quote(name)}"


def product_link(p: Any) -> str:
    """Clean product page on arambhika.com, e.g. https://www.arambhika.com/product/nickel-strip-plated-1p-8x0-30-mm"""
    slug = _get(p, "url")
    if not slug:
        return ""
    if slug.startswith("http"):
        return slug
    base = db.get_setting("store_product_url") or "https://www.arambhika.com/product/"
    return base.rstrip("/") + "/" + slug.lstrip("/")


def picture_url(p: Any, files: list[dict] | None = None) -> str:
    url = zoho_image_url(p)
    if url:
        return url
    for f in files or []:
        if f["mime"].startswith("image/"):
            return f"/kb/files/{f['id']}"
    return ""


def thumb_url(product_id: str, picture: str) -> str:
    """Small cached copy of a product picture (see thumbs.py); the picture address is in it so a new photo shows."""
    if not picture:
        return ""
    import hashlib
    return f"/thumb/product/{quote(product_id, safe='')}?v={hashlib.sha1(picture.encode()).hexdigest()[:8]}"


def _get(row: Any, key: str) -> str:
    try:
        return row[key] or ""
    except (KeyError, IndexError):
        return ""


def get_notes(product_id: str) -> str:
    with db.connect() as c:
        r = c.execute("SELECT notes FROM product_notes WHERE product_id=?", (product_id,)).fetchone()
    return r["notes"] if r else ""


def save_notes(product_id: str, notes: str) -> None:
    with db.connect() as c:
        c.execute("INSERT INTO product_notes(product_id,notes,updated_at) VALUES(?,?,?) ON CONFLICT(product_id) "
                  "DO UPDATE SET notes=excluded.notes, updated_at=excluded.updated_at",
                  (product_id, notes.strip(), db.iso()))


def list_files(product_id: str) -> list[dict]:
    with db.connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM product_files WHERE product_id=? ORDER BY id", (product_id,))]


def get_file(fid: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM product_files WHERE id=?", (fid,)).fetchone()
    return dict(r) if r else None


def file_path(f: dict) -> Path:
    return files_dir() / f["stored_name"]


def check_name(filename: str) -> tuple[str, str]:
    """Return (extension, mime) or raise ValueError for a file type we do not keep."""
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED:
        raise ValueError("Use a picture (jpg, png, webp), PDF, video (mp4) or Word/Excel file")
    return ext, ALLOWED[ext]


def add_file(product_id: str, filename: str, data: bytes, label: str) -> int:
    ext, mime = check_name(filename)
    if not data:
        raise ValueError("The file is empty")
    if len(data) > MAX_BYTES:
        raise ValueError("File is bigger than 20 MB")
    stored = f"{re.sub(r'[^0-9A-Za-z]', '', product_id)[:40]}-{secrets.token_hex(8)}{ext}"
    (files_dir() / stored).write_bytes(data)
    clean = Path(filename).name[:150]
    with db.connect() as c:
        cur = c.execute("INSERT INTO product_files(product_id,label,original_name,stored_name,mime,size,created_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (product_id, (label.strip() or Path(clean).stem)[:150], clean, stored, mime, len(data), db.iso()))
        return int(cur.lastrowid)


def update_label(fid: int, label: str) -> None:
    with db.connect() as c:
        c.execute("UPDATE product_files SET label=? WHERE id=?", (label.strip()[:150], fid))


def delete_file(fid: int) -> dict | None:
    f = get_file(fid)
    if not f:
        return None
    file_path(f).unlink(missing_ok=True)
    with db.connect() as c:
        c.execute("DELETE FROM product_files WHERE id=?", (fid,))
    return f


def extras(product_ids: list[str]) -> dict[str, dict]:
    """Notes and file labels per product, for the reply prompt and the product list."""
    if not product_ids:
        return {}
    marks = ",".join("?" * len(product_ids))
    out: dict[str, dict] = {pid: {"notes": "", "files": []} for pid in product_ids}
    with db.connect() as c:
        for r in c.execute(f"SELECT product_id, notes FROM product_notes WHERE product_id IN ({marks})", product_ids):
            out[r["product_id"]]["notes"] = r["notes"]
        for r in c.execute(f"SELECT id, product_id, label, mime FROM product_files WHERE product_id IN ({marks}) "
                           "ORDER BY id", product_ids):
            out[r["product_id"]]["files"].append(dict(r))
    return out


def kind_of(mime: str) -> str:
    if mime.startswith("image/"):
        return "picture"
    if mime.startswith("video/"):
        return "video"
    if mime == "application/pdf":
        return "PDF"
    return "document"
