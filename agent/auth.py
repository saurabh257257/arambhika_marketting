"""Single-owner login: scrypt password hash, signed session cookie, simple lockout."""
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


def locked_out(ip: str) -> bool:
    cutoff = time.time() - 900
    _failures[ip] = [t for t in _failures.get(ip, []) if t > cutoff]
    return len(_failures[ip]) >= 8


def record_failure(ip: str) -> None:
    _failures.setdefault(ip, []).append(time.time())
