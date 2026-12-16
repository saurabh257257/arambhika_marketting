"""Single-owner login: scrypt password hash, signed session cookie, simple lockout, WhatsApp password reset."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from pathlib import Path

from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import config, db

COOKIE = "arambhika_session"
MAX_AGE = 30 * 24 * 3600
SETUP_HASH_FILE = Path(__file__).with_name("setup_code_hash.txt")
_failures: dict[str, list[float]] = {}


def hash_secret(value: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(value.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32).hex()
    return f"{salt}${digest}"


def check_secret(value: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    salt, _ = stored.split("$", 1)
    return hmac.compare_digest(hash_secret(value, salt), stored)


def setup_code_ok(code: str) -> bool:
    stored = config.get("SETUP_CODE_HASH") or (SETUP_HASH_FILE.read_text().strip() if SETUP_HASH_FILE.exists() else "")
    return check_secret(code.strip(), stored)


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(config.get("SESSION_SECRET"), salt="session")


def make_session() -> str:
    # Tie the session to the password hash, so changing the password logs out old sessions.
    return _serializer().dumps({"v": db.get_setting("password_hash")[-12:]})


def session_ok(token: str | None) -> bool:
    if not token:
        return False
    try:
        data = _serializer().loads(token, max_age=MAX_AGE)
    except BadSignature:
        return False
    current = db.get_setting("password_hash")
    return bool(current) and data.get("v") == current[-12:]


def login_required() -> bool:
    """True when the dashboard asks for a password. Off by default; the owner turns it on in Settings."""
    return bool(db.get_setting("login_required"))


def locked_out(ip: str) -> bool:
    cutoff = time.time() - 900
    _failures[ip] = [t for t in _failures.get(ip, []) if t > cutoff]
    return len(_failures[ip]) >= 8


def record_failure(ip: str) -> None:
    _failures.setdefault(ip, []).append(time.time())


# ---------- forgotten password: one-time code sent to the owner's own WhatsApp ----------

RESET_WORDS = {"reset", "reset password", "password reset", "forgot password"}
RESET_VALID_SECONDS = 15 * 60
RESET_MIN_GAP_SECONDS = 60
RESET_MAX_TRIES = 5


def is_reset_request(text: str) -> bool:
    return " ".join((text or "").lower().split()) in RESET_WORDS


def owner_phone() -> str:
    """The owner's WhatsApp number: the saved one, else the only test number while replies go to one number."""
    from .guard import normalize_phone
    saved = normalize_phone(db.get_setting("owner_phone") or "")
    if saved:
        return saved
    numbers = {normalize_phone(p) for p in (db.get_setting("allowlist") or []) if normalize_phone(p)}
    return numbers.pop() if len(numbers) == 1 else ""


def new_reset_code() -> str | None:
    """Make and store a fresh 8-digit reset code; None if one was made under a minute ago."""
    old = db.get_setting("password_reset") or {}
    if old.get("made", 0) > time.time() - RESET_MIN_GAP_SECONDS:
        return None
    code = f"{secrets.randbelow(10**8):08d}"
    db.set_setting("password_reset", {"hash": hash_secret(code), "made": time.time(),
                                      "expires": time.time() + RESET_VALID_SECONDS, "tries": 0})
    return code


def use_reset_code(code: str) -> bool:
    """True once for a right, unexpired code; wrong tries count and the code dies after a few."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    r = db.get_setting("password_reset") or {}
    if not r.get("hash") or r.get("expires", 0) < time.time() or r.get("tries", 0) >= RESET_MAX_TRIES:
        return False
    if check_secret(code, r["hash"]):
        db.set_setting("password_reset", {"made": r.get("made", 0)})
        return True
    r["tries"] = r.get("tries", 0) + 1
    db.set_setting("password_reset", r)
    return False
