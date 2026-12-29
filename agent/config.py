"""Configuration and secrets.

Secrets live only in a git-ignored env file on the server (default
/etc/arambhika/agent.env). The dashboard's Keys page writes to that file,
so keys never pass through GitHub or chat.
"""
from __future__ import annotations

import os
import secrets
import threading
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Kolkata")

ENV_FILE = Path(os.environ.get("AGENT_ENV_FILE", "/etc/arambhika/agent.env"))
DATA_DIR = Path(os.environ.get("AGENT_DATA_DIR", "/var/lib/arambhika"))
REPO_DIR = Path(__file__).resolve().parent.parent

# Keys the dashboard lets you set. (name, label, help text)
KEYS: list[tuple[str, str, str]] = [
    ("ANTHROPIC_API_KEY", "Claude API key", "console.anthropic.com > API Keys"),
    ("META_APP_SECRET", "Meta app secret", "developers.facebook.com > Arambhika Chat Agent > App settings > Basic"),
    ("WA_ACCESS_TOKEN", "WhatsApp access token", "System user token for arambhika-agent (whatsapp-test\\.env)"),
    ("WA_PHONE_NUMBER_ID", "WhatsApp phone number ID", "Number ending 5821 (whatsapp-test\\.env)"),
    ("META_WABA_ID", "WhatsApp account IDs (optional)",
     "IDs of every WhatsApp / messaging account on the 5821 number, comma separated (Business settings > "
     "System users > arambhika-agent). The server points all of them at itself so no old bot answers."),
    ("ZOHO_CLIENT_ID", "Zoho client ID", "api-console.zoho.in > Self Client"),
    ("ZOHO_CLIENT_SECRET", "Zoho client secret", "api-console.zoho.in > Self Client"),
    ("ZOHO_REFRESH_TOKEN", "Zoho refresh token", "Made for you from a Self Client grant code (below)"),
    ("HEYGEN_API_KEY", "HeyGen API key", "HeyGen > Settings > API"),
    ("YOUTUBE_CLIENT_ID", "YouTube OAuth client ID", "From youtube\\client_secret.json (Desktop client)"),
    ("YOUTUBE_CLIENT_SECRET", "YouTube OAuth client secret", "From youtube\\client_secret.json"),
    ("GOOGLE_TTS_API_KEY", "Google voice key (optional)",
     "console.cloud.google.com > APIs & Services > Credentials > Create credentials > API key, restricted to "
     "Cloud Text-to-Speech API (enable that API first). Not needed: picture videos use free voices (Microsoft edge-tts, then gTTS); with this key Google's voice goes first."),
    ("YOUTUBE_REFRESH_TOKEN", "YouTube refresh token", "From youtube\\token.json after signing in with upload, readonly and force-ssl scopes"),
    ("INSTAGRAM_ACCESS_TOKEN", "Instagram token",
     "developers.facebook.com > Arambhika Chat Agent > Use cases > Instagram API > API setup with Unified login > "
     "2. Generate access tokens. Meta shows it only once."),
]
SECRET_NAMES = {k for k, _, _ in KEYS} | {"SESSION_SECRET", "WA_VERIFY_TOKEN"}

_lock = threading.Lock()
_values: dict[str, str] = {}


def _parse(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load() -> None:
    with _lock:
        _values.clear()
        if ENV_FILE.exists():
            _values.update(_parse(ENV_FILE.read_text()))


def get(name: str, default: str = "") -> str:
    if not _values and ENV_FILE.exists():
        load()
    return _values.get(name) or os.environ.get(name, default)


def is_set(name: str) -> bool:
    return bool(get(name))


def set_values(updates: dict[str, str]) -> None:
    """Write keys to the env file atomically (mode 600)."""
    with _lock:
        current = _parse(ENV_FILE.read_text()) if ENV_FILE.exists() else {}
        for k, v in updates.items():
            if v is None or v == "":
                current.pop(k, None)
            else:
                current[k] = v.replace("\n", "").strip()
        ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ENV_FILE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("# Arambhika agent secrets. Managed from the dashboard Keys page.\n")
            for k in sorted(current):
                f.write(f"{k}={current[k]}\n")
        os.replace(tmp, ENV_FILE)
        _values.clear()
        _values.update(current)


def ensure_generated() -> None:
    """Create internal secrets on first start."""
    missing = {}
    if not get("SESSION_SECRET"):
        missing["SESSION_SECRET"] = secrets.token_urlsafe(48)
    if not get("WA_VERIFY_TOKEN"):
        missing["WA_VERIFY_TOKEN"] = secrets.token_urlsafe(24)
    if missing:
        set_values(missing)


def db_path() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR / "agent.db"
