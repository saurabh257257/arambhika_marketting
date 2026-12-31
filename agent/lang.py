"""Languages for the Non-AI picture Shorts: on-screen text and voice-over in English or an Indian language.

Saurabh (21 Dec 2026): the key points narrated in different Indian languages so people across India relate.
Plan: 2 English videos a day and 2 in local languages (Hindi most days, the other slot rotates through
Marathi, Gujarati, Tamil, Telugu, Kannada, Bengali and Punjabi). Product names, sizes, specs and SKUs stay in
English on screen. Claude never writes prices; an auto video's price tag is drawn from the website price.

script() asks Claude (a small, cheap call, about 1 US cent) to write, for each picture, the 3 on-screen lines in the
language and one short spoken sentence for the voice-over. tts.py turns the spoken sentences into speech.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

log = logging.getLogger("agent.lang")

BRAND = Path(__file__).parent / "static" / "brand"
FONTS = BRAND / "fonts"

# code: (English name, own name, Google voice locale, script font file stem or "" for Poppins)
LANGS: dict[str, tuple[str, str, str, str]] = {
    "en": ("English", "English", "en-IN", ""),
    "hi": ("Hindi", "हिन्दी", "hi-IN", ""),             # Poppins has Devanagari letters
    "mr": ("Marathi", "मराठी", "mr-IN", ""),
    "gu": ("Gujarati", "ગુજરાતી", "gu-IN", "NotoSansGujarati"),
    "ta": ("Tamil", "தமிழ்", "ta-IN", "NotoSansTamil"),
    "te": ("Telugu", "తెలుగు", "te-IN", "NotoSansTelugu"),
    "kn": ("Kannada", "ಕನ್ನಡ", "kn-IN", "NotoSansKannada"),
    "bn": ("Bengali", "বাংলা", "bn-IN", "NotoSansBengali"),
    "pa": ("Punjabi", "ਪੰਜਾਬੀ", "pa-IN", "NotoSansGurmukhi"),
}
ROTATE = "rotate"                       # auto slot setting: the next regional language each day
REGIONAL = ["mr", "gu", "ta", "te", "kn", "bn", "pa"]

# The big call to action on the end card, written once by hand (no Claude needed).
CTA = {
    "en": "Order on WhatsApp",
    "hi": "अभी WhatsApp करें",
    "mr": "आत्ताच WhatsApp करा",
    "gu": "હમણાં જ WhatsApp કરો",
    "ta": "இப்போதே WhatsApp செய்யுங்கள்",
    "te": "ఇప్పుడే WhatsApp చేయండి",
    "kn": "ಈಗಲೇ WhatsApp ಮಾಡಿ",
    "bn": "এখনই WhatsApp করুন",
    "pa": "ਹੁਣੇ WhatsApp ਕਰੋ",
}
CTA_SUB = {
    "en": "Bulk orders · Delivery across India",
    "hi": "थोक ऑर्डर · पूरे भारत में डिलीवरी",
    "mr": "घाऊक ऑर्डर · संपूर्ण भारतात डिलिव्हरी",
    "gu": "જથ્થાબંધ ઓર્ડર · આખા ભારતમાં ડિલિવરી",
    "ta": "மொத்த ஆர்டர் · இந்தியா முழுவதும் டெலிவரி",
    "te": "బల్క్ ఆర్డర్లు · భారతదేశమంతా డెలివరీ",
    "kn": "ಬಲ್ಕ್ ಆರ್ಡರ್ · ಭಾರತದಾದ್ಯಂತ ಡೆಲಿವರಿ",
    "bn": "বাল্ক অর্ডার · সারা ভারতে ডেলিভারি",
    "pa": "ਥੋਕ ਆਰਡਰ · ਪੂਰੇ ਭਾਰਤ ਵਿੱਚ ਡਿਲੀਵਰੀ",
}

# Unicode blocks of the Indian scripts we use (Devanagari .. Kannada, plus Bengali/Gurmukhi/Gujarati/Tamil/Telugu)
_INDIC = re.compile(r"[\u0900-\u0CFF\u200c\u200d]")


def name(code: str) -> str:
    return LANGS.get(code, LANGS["en"])[0]


def own_name(code: str) -> str:
    return LANGS.get(code, LANGS["en"])[1]


def locale(code: str) -> str:
    return LANGS.get(code, LANGS["en"])[2]


def valid(code: str) -> str:
    code = (code or "").strip().lower()
    return code if code in LANGS else "en"


def choices() -> list[dict]:
    return [{"code": k, "name": v[0], "own": v[1]} for k, v in LANGS.items()]


def script_font(code: str, bold: bool = True) -> Path | None:
    """The font for this language's letters, or None when Poppins has them (English, Hindi, Marathi)."""
    stem = LANGS.get(code, LANGS["en"])[3]
    if not stem:
        return None
    return FONTS / f"{stem}-{'Bold' if bold else 'SemiBold'}.ttf"


def has_indic(text: str) -> bool:
    return bool(_INDIC.search(text or ""))


def is_indic_char(ch: str) -> bool:
    return bool(_INDIC.match(ch))


# ---------- Claude writes the lines and the voice-over ----------

SCRIPT_PROMPT = """You write the on-screen text and the voice-over for a short vertical YouTube video of Arambhika,
a B2B supplier of lithium-ion battery pack parts in Greater Noida, India (nickel strip, cell holders, busbars,
insulation, wires, connectors, tapes). Buyers are battery pack makers and traders across India.

Language: {lang_name} ({lang_own}). Write in the everyday spoken {lang_name} that business people use, simple and
warm, not textbook words. Mixing in common English trade words is normal and good.

For every picture you get its 3 English lines (line 1 = headline, line 2 = the key spec, line 3 = a detail) and how
many seconds it is on screen. Return for each picture, in the same order:
- lines: the same 3 lines for the screen{screen_rule}. Keep each line short (line 1 at most 32 characters, lines 2
  and 3 at most 40). An empty line stays empty.
- say: ONE short spoken sentence for the voice-over, at most {wps} words per second of that picture (so a 3 second
  picture gets at most {w3} words). Say the useful point in a friendly sales voice, not every number. It may be
  empty for a picture that does not need words. {say_rule}
Also return:
- cta: one short spoken closing line (at most 9 words) asking people to WhatsApp or call for a quote. {say_rule}
- title: a catchy YouTube title in {lang_name} (at most 60 characters), product names in English letters.
- description: 1 or 2 short sentences in {lang_name} for the YouTube description saying what the video shows,
  product names in English letters.
- hashtags: 3 to 5 short hashtags (without #) that {lang_name}-speaking buyers would search, in {lang_name} script
  or common English trade words; no spaces inside a hashtag.
Hook: the first picture must stop people from scrolling. When its line 1 is a question or a surprising fact, keep it
that way in {lang_name}, short and punchy, and say it out loud first. A picture that asks people to guess a price: say
only the question (the countdown and the price are on the screen).
Rules: never mention a price, rate, discount or money (the price is shown on screen separately, exactly as the
website lists it). Do not invent facts, sizes or claims: use only what the lines say. Keep sizes and units (mm, AWG,
18650) exactly as given. Never say how many parts or products there are (a battery pack uses many more parts than
one video shows): say "these parts", "complete battery pack parts" and the like instead."""

SCREEN_EN = ""
SCREEN_LOCAL = (" in {lang_name} script, BUT keep product names, sizes, specs and units in English letters "
                "exactly as given (for example 'Nickel Strip 8 mm x 0.15 mm' stays in English)")
SAY_EN = "Write it in natural Indian English."
SAY_LOCAL = ("Write it fully in {lang_name} script so the voice reads it right: write English trade words the way "
             "Indians say them, in {lang_name} letters (for example निकल स्ट्रिप for Nickel Strip in Hindi), and "
             "numbers as digits.")

SCRIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "slides": {"type": "array", "items": {
            "type": "object",
            "properties": {"lines": {"type": "array", "items": {"type": "string"}},
                           "say": {"type": "string"}},
            "required": ["lines", "say"], "additionalProperties": False}},
        "cta": {"type": "string"},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["slides", "cta", "title", "description", "hashtags"],
    "additionalProperties": False,
}
WORDS_PER_SECOND = 2.2
MODEL = "claude-sonnet-5-5"     # good with Indian languages and cheap for this small job


def _prompt(code: str) -> str:
    n, own = name(code), own_name(code)
    local = code != "en"
    return SCRIPT_PROMPT.format(
        lang_name=n, lang_own=own, wps=WORDS_PER_SECOND, w3=int(3 * WORDS_PER_SECOND),
        screen_rule=SCREEN_LOCAL.format(lang_name=n) if local else SCREEN_EN,
        say_rule=SAY_LOCAL.format(lang_name=n) if local else SAY_EN)


def plain_script(slides: list[dict], seconds: list[float]) -> dict:
    """English without Claude: the lines as they are and a voice-over read from them."""
    out = []
    for s, sec in zip(slides, seconds):
        lines = (list(s.get("lines") or []) + ["", "", ""])[:3]
        words = " ".join(x.rstrip(".") + "." for x in lines if x).split()
        out.append({"lines": lines, "say": " ".join(words[:max(3, int(sec * WORDS_PER_SECOND))])})
    return {"slides": out, "cta": "WhatsApp or call us for a quick quote.", "title": "", "by": "plain"}


def _clean(text: str, limit: int) -> str:
    from . import adstyle
    return adstyle.strip_prices(" ".join(str(text or "").split()))[:limit].strip()


async def script(slides: list[dict], seconds: list[float], code: str) -> dict:
    """{"slides": [{"lines": [3], "say": str}], "cta": str, "title": str, "by": "claude"|"plain"}.
    Raises when a local language is asked and Claude can't write it (the caller decides what to do)."""
    from . import config, core
    code = valid(code)
    if not config.is_set("ANTHROPIC_API_KEY"):
        if code == "en":
            return plain_script(slides, seconds)
        raise RuntimeError("Claude API key not set (Keys page), so the text could not be written in " + name(code))
    pictures = [{"seconds": round(sec, 1), "lines": (list(s.get("lines") or []) + ["", "", ""])[:3]}
                for s, sec in zip(slides, seconds)]
    tool = core.Tool("video_text", f"Finish: the screen lines and voice-over in {name(code)}.", SCRIPT_SCHEMA, final=True)
    ask = "Pictures:\n" + json.dumps(pictures, ensure_ascii=False, indent=1)
    try:
        res = await core.run("video_language", [{"type": "text", "text": _prompt(code)}],
                             [{"role": "user", "content": ask}], [tool], effort="low", max_turns=2, model=MODEL)
        data: dict[str, Any] = dict(res.final)
    except Exception as e:
        if code == "en":
            log.warning("English voice-over by Claude failed, reading the lines: %s", e)
            return plain_script(slides, seconds)
        raise RuntimeError(f"Could not write the {name(code)} text: {e}") from e
    got = list(data.get("slides") or [])
    out = []
    for i, s in enumerate(slides):
        orig = (list(s.get("lines") or []) + ["", "", ""])[:3]
        g = got[i] if i < len(got) and isinstance(got[i], dict) else {}
        lines = (list(g.get("lines") or []) + ["", "", ""])[:3]
        lines = [_clean(new, 60) if old else "" for new, old in zip(lines, orig)]
        lines = [new or old for new, old in zip(lines, orig)]      # never lose a line
        out.append({"lines": lines, "say": _clean(g.get("say"), 200)})
    tags = [_clean(t, 40).lstrip("#").replace(" ", "") for t in (data.get("hashtags") or []) if isinstance(t, str)]
    return {"slides": out, "cta": _clean(data.get("cta"), 120), "title": _clean(data.get("title"), 80),
            "description": _clean(data.get("description"), 400), "hashtags": [t for t in tags if t][:5], "by": "claude"}
