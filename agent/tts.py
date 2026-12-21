"""Voice-over for the Non-AI picture Shorts: Google Cloud Text-to-Speech (official API, Indian voices for English,
Hindi, Marathi, Gujarati, Tamil, Telugu, Kannada, Bengali and Punjabi).

Key: GOOGLE_TTS_API_KEY on the Keys page (Google Cloud > APIs & Services > Credentials > API key, restricted to the
Cloud Text-to-Speech API). Free up to 1 million characters a month for the best (Chirp 3 HD) voices; one video uses
about 300 to 500 characters, so 4 videos a day stay far inside the free part.

Without the key the videos are still made, with the language on screen and music, only without the voice.
"""
from __future__ import annotations

import base64
import logging
import wave
from datetime import datetime
from pathlib import Path

import httpx

from . import config, db, lang

log = logging.getLogger("agent.tts")

KEY = "GOOGLE_TTS_API_KEY"
API = "https://texttospeech.googleapis.com/v1"
FREE_CHARS = 1_000_000          # a month, Chirp 3 HD voices (Google pricing page, Dec 2026)
TIERS = ("Chirp3-HD", "Chirp-HD", "Neural2", "Wavenet", "Standard")
LIKED = ("Charon", "Orus", "Puck", "Fenrir", "Iapetus", "Algenib", "Alnilam")   # clear male voices first
SAMPLE_RATE = 24000


def ready() -> bool:
    return config.is_set(KEY)


def _tier(voice_name: str) -> int:
    return next((i for i, t in enumerate(TIERS) if f"-{t}-" in voice_name), len(TIERS))


def pick_voice(voices: list[dict], gender: str = "MALE") -> str:
    """Best voice: the newest kind first, then the gender asked, then the names we liked."""
    def rank(v: dict) -> tuple:
        nm = v.get("name", "")
        liked = next((i for i, x in enumerate(LIKED) if nm.endswith("-" + x)), len(LIKED))
        return (_tier(nm), 0 if v.get("ssmlGender") == gender else 1, liked, nm)
    return min(voices, key=rank)["name"] if voices else ""


async def voice_for(code: str) -> str:
    """The voice name for a language: the one saved in settings, else the best one Google lists (then saved)."""
    code = lang.valid(code)
    saved = str(db.get_setting(f"tts_voice_{code}") or "")
    if saved:
        return saved
    loc = lang.locale(code)
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{API}/voices", params={"languageCode": loc, "key": config.get(KEY)})
    if r.status_code != 200:
        raise RuntimeError(f"Google voice list: {_why(r)}")
    voices = [v for v in r.json().get("voices", []) if loc in v.get("languageCodes", [])]
    gender = "FEMALE" if str(db.get_setting("tts_gender") or "male").lower() == "female" else "MALE"
    name = pick_voice(voices, gender)
    if not name:
        raise RuntimeError(f"Google has no voice for {lang.name(code)}")
    db.set_setting(f"tts_voice_{code}", name)
    return name


def _why(r: httpx.Response) -> str:
    try:
        msg = r.json().get("error", {}).get("message", "")
    except ValueError:
        msg = r.text[:200]
    if r.status_code in (401, 403):
        return f"the key was refused ({msg[:160]}). Check that Cloud Text-to-Speech API is enabled for it."
    return f"HTTP {r.status_code} {msg[:200]}"


def _count(chars: int) -> None:
    month = datetime.now(config.TZ).strftime("%Y-%m")
    used = db.get_setting("tts_chars") or {}
    if not isinstance(used, dict):
        used = {}
    used = {month: int(used.get(month, 0)) + chars}
    db.set_setting("tts_chars", used)


def used_this_month() -> int:
    used = db.get_setting("tts_chars") or {}
    return int(used.get(datetime.now(config.TZ).strftime("%Y-%m"), 0)) if isinstance(used, dict) else 0


async def speak(text: str, code: str, out: Path) -> float:
    """Write the spoken text as a WAV file. Returns its length in seconds."""
    text = " ".join((text or "").split())
    if not text:
        raise ValueError("Nothing to say")
    voice = await voice_for(code)
    body = {"input": {"text": text}, "voice": {"languageCode": lang.locale(code), "name": voice},
            "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": SAMPLE_RATE}}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{API}/text:synthesize", params={"key": config.get(KEY)}, json=body)
    if r.status_code == 400 and "voice" in r.text.lower():     # a saved voice went away: choose again once
        db.set_setting(f"tts_voice_{lang.valid(code)}", "")
        voice = await voice_for(code)
        body["voice"]["name"] = voice
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(f"{API}/text:synthesize", params={"key": config.get(KEY)}, json=body)
    if r.status_code != 200:
        raise RuntimeError(f"Google voice: {_why(r)}")
    out.write_bytes(base64.b64decode(r.json()["audioContent"]))
    _count(len(text))
    return wav_seconds(out)


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / float(w.getframerate() or 1)
