"""Voice-over for the Non-AI picture Shorts in English, Hindi, Marathi, Gujarati, Tamil, Telugu, Kannada, Bengali
and Punjabi.

Saurabh (21 Dec 2026) did not want to make a Google key and asked for a free Python library, so:
  1. edge-tts (free, no key): Microsoft's natural Indian voices (male), the main voice
  2. gTTS (free, no key): Google Translate's voice, used when edge-tts fails for a sentence
  3. Google Cloud Text-to-Speech: only when GOOGLE_TTS_API_KEY is on the Keys page (optional, then it goes first)
Both free ones are unofficial services with no promise from Microsoft or Google: they can stop working or be
blocked any day. If every one fails the video is still made, with the language on screen and music only.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import subprocess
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


# Microsoft (edge-tts) male Indian voices; the first that answers is used. Punjabi has none, so gTTS reads it.
EDGE_VOICES = {
    "en": ["en-IN-PrabhatNeural"],
    "hi": ["hi-IN-MadhurNeural"],
    "mr": ["mr-IN-ManoharNeural"],
    "gu": ["gu-IN-NiranjanNeural"],
    "ta": ["ta-IN-ValluvarNeural"],
    "te": ["te-IN-MohanNeural"],
    "kn": ["kn-IN-GaganNeural"],
    "bn": ["bn-IN-BashkarNeural"],
    "pa": [],
}
# Female voices of the same service: the auto videos take male and female in turn (31 Dec 2026)
EDGE_FEMALE = {
    "en": "en-IN-NeerjaNeural", "hi": "hi-IN-SwaraNeural", "mr": "mr-IN-AarohiNeural", "gu": "gu-IN-DhwaniNeural",
    "ta": "ta-IN-PallaviNeural", "te": "te-IN-ShrutiNeural", "kn": "kn-IN-SapnaNeural", "bn": "bn-IN-TanishaaNeural",
}
EDGE_RATE = "+8%"        # a little quicker than normal: ads feel livelier


def ready() -> bool:
    """A voice can be tried: the free ones need no key, so this is True unless turned off in settings."""
    return str(db.get_setting("tts_engine") or "free") != "off"


def google_ready() -> bool:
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


async def speak(text: str, code: str, out: Path, female: bool = False) -> float:
    """Write the spoken text as a WAV file. Returns its length in seconds. Tries Google (only with the key),
    then edge-tts, then gTTS. female: the female Microsoft voice first (the male one when it does not answer)."""
    text = " ".join((text or "").split())
    if not text:
        raise ValueError("Nothing to say")
    code = lang.valid(code)
    errors = []
    tries = ([("Google", _google)] if google_ready() else []) + [("Microsoft", (lambda t, c, o: _edge(t, c, o, True)) if female else _edge), ("gTTS", _gtts)]
    for label, fn in tries:
        try:
            await fn(text, code, out)
            secs = wav_seconds(out)
            if secs < 0.2:
                raise RuntimeError("empty sound")
            _count(len(text))
            return secs
        except Exception as e:
            errors.append(f"{label}: {str(e)[:120]}")
            log.warning("voice %s failed for %s: %s", label, code, e)
    raise RuntimeError("no voice service answered (" + "; ".join(errors) + ")")


async def _google(text: str, code: str, out: Path) -> None:
    voice = await voice_for(code)
    body = {"input": {"text": text}, "voice": {"languageCode": lang.locale(code), "name": voice},
            "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": SAMPLE_RATE}}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{API}/text:synthesize", params={"key": config.get(KEY)}, json=body)
    if r.status_code == 400 and "voice" in r.text.lower():     # a saved voice went away: choose again once
        db.set_setting(f"tts_voice_{code}", "")
        body["voice"]["name"] = await voice_for(code)
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(f"{API}/text:synthesize", params={"key": config.get(KEY)}, json=body)
    if r.status_code != 200:
        raise RuntimeError(f"Google voice: {_why(r)}")
    out.write_bytes(base64.b64decode(r.json()["audioContent"]))


async def _edge(text: str, code: str, out: Path, female: bool = False) -> None:
    import edge_tts
    voices = list(EDGE_VOICES.get(code) or [])
    if female and EDGE_FEMALE.get(code):
        voices.insert(0, EDGE_FEMALE[code])
    if not voices:
        raise RuntimeError(f"no Microsoft voice for {lang.name(code)}")
    mp3 = out.with_suffix(".mp3")
    last: Exception | None = None
    for v in voices:
        try:
            await asyncio.wait_for(edge_tts.Communicate(text, v, rate=EDGE_RATE).save(str(mp3)), 60)
            await asyncio.to_thread(to_wav, mp3, out)
            return
        except Exception as e:
            last = e
        finally:
            mp3.unlink(missing_ok=True)
    raise RuntimeError(str(last or "failed"))


async def _gtts(text: str, code: str, out: Path) -> None:
    from gtts import gTTS
    mp3 = out.with_suffix(".mp3")

    def run() -> None:
        gTTS(text, lang=code, tld="co.in").save(str(mp3))
        to_wav(mp3, out)
    try:
        await asyncio.wait_for(asyncio.to_thread(run), 60)
    finally:
        mp3.unlink(missing_ok=True)


def to_wav(src: Path, out: Path) -> None:
    from . import slideshow
    subprocess.run([slideshow.ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-ac", "1",
                    "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(out)], check=True, timeout=60)


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / float(w.getframerate() or 1)
