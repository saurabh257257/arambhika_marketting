"""YouTube title, description and hashtags for a video.

Saurabh (17 Dec): show them on Videos > Create, let him change them, have the agent write them from the script and
product, and use many relevant hashtags (#Shorts always). They are used as they are when the video goes to YouTube:
the hashtags go at the end of the description (YouTube turns them into links) and also as the video's search tags.
Never prices or rates in any of them.
"""
from __future__ import annotations

import json
import logging
import re

from . import adstyle, db
from .core import Tool
from .tools import _obj

log = logging.getLogger("agent.ytmeta")

TITLE_MAX = 100          # YouTube's limit
MIN_TAGS, MAX_TAGS = 15, 25
TAGS_API_CHARS = 480     # YouTube refuses tags longer than 500 characters in total
BASE_TAGS = ["Shorts", "Arambhika", "LithiumIonBattery", "BatteryPack", "MadeInIndia"]
# safe general ones to top up a short list, so every video has at least MIN_TAGS
TOPUP = ["BatteryManufacturer", "LithiumBattery", "EVBattery", "ElectricVehicle", "BatteryParts", "B2B",
         "Wholesale", "Noida", "Delhi", "India", "BatteryBusiness", "IndianManufacturer"]

META_PROMPT = """You write the YouTube title, description and hashtags for a 30-second YouTube Short by Arambhika, a \
Noida (India) company that makes and supplies lithium-ion battery pack parts (nickel strip, cells, BMS, busbars, cell \
holders, insulation, spot welding items) to B2B buyers: battery pack makers, EV and e-rickshaw makers, inverter and \
solar battery makers, traders. Buyers search in English and Hinglish.

Title: at most 90 characters, catchy but plain, names the product and its key size or use, ends with " #Shorts". \
Description: 3 to 5 short lines: what the product is and who it is for, one or two facts from the data, then \
"WhatsApp / Call {phone}" and "{site}" on their own lines. No hashtags in the description (they are added after it). \
Hashtags: {min_tags} to {max_tags} relevant ones, no "#", no spaces inside (CamelCase), first "Shorts" and \
"Arambhika", then the exact product (name, size, grade), product type, battery industry terms (for example \
LithiumIonBattery, BatteryPack, 18650, 21700, LiFePO4, BMS, NickelStrip, SpotWelding, EVBattery, ElectricVehicle, \
ERickshaw, InverterBattery, SolarBattery), buyer terms (BatteryManufacturer, B2B, Wholesale), place (Noida, Delhi, \
India, MadeInIndia) and a few Hinglish ones buyers type (for example BatteryKaSaman, BatteryBusiness). Only tags that \
fit this product. Use only facts given. Never prices, rates, costs or discounts anywhere; no stock or delivery claims."""

META_SCHEMA = _obj({
    "title": {"type": "string", "description": "At most 90 characters, ends with #Shorts"},
    "description": {"type": "string", "description": "3-5 short lines, no hashtags, no prices"},
    "hashtags": {"type": "array", "items": {"type": "string"}, "description": "15-25 hashtags without #"},
})
T_META = Tool("youtube_details", "Finish: the YouTube title, description and hashtags.", META_SCHEMA, final=True)


def _contact() -> tuple[str, str]:
    s = db.all_settings()
    return s.get("ad_phone") or "93155 45821", s.get("ad_website") or "www.arambhika.com"


# ---------- hashtags ----------

def _tag(word: str) -> str:
    """'#Nickel strip 8mm' -> 'NickelStrip8mm'. Letters and digits only (any script)."""
    # keep letters, digits and the vowel signs of Indian scripts (category M); everything else splits words
    import unicodedata
    word = "".join(ch if unicodedata.category(ch)[0] in "LNM" else " " for ch in word)
    parts = word.split()
    parts = [p for p in parts if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return "".join(p[:1].upper() + p[1:] for p in parts)


_PRICE_TAG = re.compile(r"price|cost|discount|rupee|₹|^rs\d|^inr|^rates?($|\d)|offer", re.I)


def clean_tags(value: str | list[str] | None, limit: int = MAX_TAGS) -> list[str]:
    """Hashtags typed or written in any form ('#a #b', 'a, b', a list) -> ['Shorts', 'a', 'b'] without '#',
    duplicates and prices. #Shorts always comes first."""
    if value is None:
        items: list[str] = []
    elif isinstance(value, str):
        # commas or new lines split tags; otherwise each #word is one tag, and plain words are one tag each
        if "," in value or "\n" in value:
            items = re.split(r"[,\n]+", value)
        elif "#" in value:
            items = value.split("#")
        else:
            items = value.split()
    else:
        items = list(value)
    out: list[str] = ["Shorts"]
    seen = {"shorts"}
    for it in items:
        t = _tag(str(it))
        if not t or t.lower() in seen or adstyle.has_price(t) or _PRICE_TAG.search(t) or len(t) > 40:
            continue
        seen.add(t.lower())
        out.append(t)
    return out[:limit]


def hashtag_line(tags: list[str]) -> str:
    return " ".join(f"#{t}" for t in (_tag(str(x)) for x in tags) if t)


def api_tags(tags: list[str]) -> list[str]:
    """Search tags for the YouTube API: within its 500 character limit."""
    out, used = [], 0
    for t in tags:
        if used + len(t) + 1 > TAGS_API_CHARS:
            break
        out.append(t)
        used += len(t) + 1
    return out


# ---------- what goes to YouTube ----------

def final_title(title: str, name: str = "") -> str:
    t = " ".join((title or "").split()) or f"{name.strip()[:80]} | Arambhika"
    if "#shorts" not in t.lower():
        t = t[:TITLE_MAX - 8].rstrip(" |-") + " #Shorts"
    return t[:TITLE_MAX]


def final_description(description: str, tags: list[str]) -> str:
    """Description with the hashtags at the end, unless he already put hashtags in it."""
    d = (description or "").strip()
    if not tags or re.search(r"(^|\s)#\w", d):
        return d[:4900]
    line = hashtag_line(tags)
    return (f"{d}\n\n{line}" if d else line)[:4900]


# ---------- writing them ----------

def fallback(name: str, script: str, categories: list[str] | None = None) -> dict:
    """Without Claude: a plain title, the contact lines and hashtags from the name and category."""
    phone, site = _contact()
    words = [name, *(categories or [])]
    tags = clean_tags([*BASE_TAGS[:2], *words, *[w for w in re.split(r"[^\w.]+", name) if len(w) > 2],
                       *BASE_TAGS[2:], *TOPUP])
    desc = f"{name}\n\n{script.strip()}\n\nWhatsApp / Call {phone}\n{site}".strip()
    return {"title": final_title("", name), "description": adstyle.strip_prices(desc), "tags": tags}


def _product_details(product_ids: list[str]) -> list[dict]:
    out = []
    with db.connect() as c:
        for pid in product_ids[:4]:
            r = c.execute("SELECT name, category, description FROM products WHERE id=?", (pid,)).fetchone()
            if r:
                d = dict(r)
                d["description"] = (d.get("description") or "")[:800]
                out.append(d)
    return out


async def write(name: str, script: str, product_ids: list[str] | None = None) -> dict:
    """Title, description and hashtags for this video, written by the agent. Falls back to plain ones if the
    agent can't (no key, budget reached, error)."""
    from . import config, core
    details = _product_details(product_ids or [])
    cats = sorted({d["category"] for d in details if d.get("category")})
    if not config.is_set("ANTHROPIC_API_KEY"):
        return fallback(name, script, cats)
    phone, site = _contact()
    system = [{"type": "text", "text": META_PROMPT.format(phone=phone, site=site, min_tags=MIN_TAGS, max_tags=MAX_TAGS)}]
    ask = (f"Video name on screen: {name}\nScript: {script or '(not written yet)'}\n"
           f"Product data: {json.dumps(details, ensure_ascii=False)}")
    try:
        res = await core.run("video_details", system, [{"role": "user", "content": ask}], [T_META],
                             effort="low", max_turns=2)
        data = dict(res.final)
    except Exception as e:
        log.warning("writing YouTube details failed: %s", e)
        return fallback(name, script, cats)
    tags = clean_tags(data.get("hashtags") or [])
    if len(tags) < MIN_TAGS:   # top up with safe general ones
        tags = clean_tags([*tags, *BASE_TAGS, *cats, *TOPUP])
    desc = adstyle.strip_prices(re.sub(r"(?<!\S)#\w+", "", data.get("description") or "").strip())
    return {"title": final_title(adstyle.strip_prices(data.get("title") or ""), name),
            "description": desc or fallback(name, script, cats)["description"], "tags": tags}
