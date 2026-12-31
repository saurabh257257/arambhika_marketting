"""The catchy parts of the Auto Non-AI videos: the first 2 seconds (hooks), stickers and titles.

Saurabh (31 Dec 2026): "add variation so they don't look the same, add a catchy element so it can get more views".
Everything here is written by hand, so it costs nothing and never invents a claim: facts are general knowledge
about the kind of part (never a promise about our product), prices are never written here, and nothing says how
many parts a pack needs. On-screen line 1 stays under 38 letters so it can be drawn very big.
"""
from __future__ import annotations

import re

# product families, finer than the pack groups: two videos in a row never share one
FAMILIES = [   # (family, words in the website category)
    ("nickel", ("nickel",)), ("holder", ("holder",)), ("busbar", ("busbar", "bus bar")),
    ("insulation", ("insulation",)), ("epoxy", ("epoxy",)), ("wire", ("wire",)), ("connector", ("connector",)),
    ("potting", ("potting",)), ("hst", ("hst", "heat shrink")), ("pvc", ("pvc",)), ("tape", ("tape",)),
]

OPENINGS = {   # the first 2 seconds; rotated so the results report can compare them
    "product": "Straight to the first product (its name and price)",
    "question": "A short question to the buyer",
    "benefit": "One big benefit line",
    "fact": "Did you know? A short true fact about the part",
    "warning": "Check this before you buy",
    "wait": "Wait for the last one",
    "guess": "Can you guess the price? (3-2-1 countdown)",
}
OPENINGS_FOR = {
    "showcase": ("question", "fact", "warning", "wait", "benefit", "product"),
    "cross": ("question", "benefit", "fact", "product"),
    "compare": ("question", "warning", "fact", "product"),
    "guess": ("guess",),
    "spotlight": ("fact", "warning", "question"),
}
STICKERS = {"question": "QUICK QUESTION", "benefit": "WATCH THIS", "fact": "DID YOU KNOW?", "warning": "CHECK FIRST",
            "wait": "WAIT FOR IT", "guess": "GUESS THE PRICE"}

CELL_SIZES = {"18650": "18 mm wide, 65 mm tall", "21700": "21 mm wide, 70 mm tall", "26650": "26 mm wide, 65 mm tall",
              "32650": "32 mm wide, 65 mm tall", "32700": "32 mm wide, 70 mm tall",
              "32140": "32 mm wide, 140 mm tall", "33140": "33 mm wide, 140 mm tall"}

# (words that must be in the product name, "" = any; line 1; line 2)
FACTS = {
    "nickel": [("", "Thicker strip, more current", "Thickness matters as much as width"),
               ("cd", "CD means cell distance", "Centre to centre between two cells")],
    "holder": [("", "Cells should never touch", "A holder keeps them apart")],
    "busbar": [("copper", "Copper beats nickel on current", "That is why big packs use bus bars"),
               ("alumin", "Aluminium is lighter than copper", "Useful where pack weight matters")],
    "insulation": [("", "Thin paper, very big job", "It insulates the cell terminals")],
    "epoxy": [("", "This sheet does not carry current", "So it is used to insulate the pack")],
    "wire": [("", "Smaller AWG = thicker wire", "4AWG is thicker than 16AWG"),
             ("", "Silicone wire stays flexible", "Easy to bend inside a tight pack")],
    "connector": [("gland", "A gland does two jobs", "Grips the cable and closes the hole"),
                  ("sb50", "Loose connector? It gets hot", "Fit the thimble tightly")],
    "potting": [("", "It goes in liquid, then sets", "And keeps water and dust out")],
    "hst": [("", "Heat makes this tube shrink", "It grips the wire tightly")],
    "pvc": [("sleeve", "This sleeve is a pack's jacket", "It wraps and covers the pack"),
            ("spiral", "Messy wires? Wrap them", "Spiral wrap keeps wires together")],
    "tape": [("kapton", "Kapton tape likes the heat", "It is a polyimide film tape"),
             ("filament", "This tape has fibres inside", "That is what makes it hard to tear"),
             ("double", "Sticky on both sides", "Fixes parts without screws"),
             ("masking", "Masking tape is paper tape", "Easy to tear by hand")],
}
WARNINGS = {
    "nickel": [("Wrong width will not fit", "Check width and thickness first"),
               ("Do not guess the thickness", "Check it before you order")],
    "holder": [("Wrong holder, cells won't fit", "Check your cell size first")],
    "busbar": [("Measure before you order", "Check length, width and thickness")],
    "insulation": [("Every cell has its own size", "Match the paper to your cell")],
    "epoxy": [("Sheets look the same. They aren't", "Check the thickness first")],
    "wire": [("Thin wire gets hot", "Check the AWG before you order")],
    "connector": [("Wrong size will not lock", "Check the size before you order")],
    "hst": [("Too big and it stays loose", "Pick the tube size first")],
    "pvc": [("Too small will not go over", "Measure your pack first")],
    "tape": [("Same roll? Look again", "Check the width and the length")],
    "potting": [("Mix it right or it won't set", "Follow the mixing ratio")],
}
QUESTIONS = {
    "showcase": [("Building a battery pack?", "See size, specs and price"), ("Which one do you need?", "Size, specs and price inside"),
                 ("Is your parts shelf ready?", "Look at these"), ("Battery maker? Watch this", "Parts with price"),
                 ("Still searching for parts?", "One supplier, one order"), ("Do you know these prices?", "Watch till the end")],
    "cross": [("What goes with {a}?", "Build your pack with these"), ("Is your battery pack complete?", "Check these parts"),
              ("Building a battery pack?", "Buy these together"), ("Forgot something in your pack?", "These go together")],
    "compare": [("Which {noun}?", "Sizes side by side"), ("Same part. Which size?", "Compare and choose"),
                ("Not sure about the size?", "Look at these side by side"), ("Big or small?", "Pick the right {noun}")],
    "spotlight": [("Do you use this one?", "{noun}"), ("Need {noun}?", "Look closely"), ("Know what this does?", "{use}")],
}
BENEFITS = {
    "showcase": [("Parts, specs and price", "All in one short video"), ("Save this for your next order", "Size, specs and price"),
                 ("No more searching", "Battery parts in one place")],
    "cross": [("Build your pack with these", "Parts that go together"), ("One order, one supplier", "Parts that go together"),
              ("Skip the running around", "Order them together")],
}
WAITS = [("Wait for the last one", "Battery parts with price"), ("Don't skip the last one", "Size, specs and price"),
         ("The last one is useful", "Battery parts with price")]
GUESSES = [("Can you guess the price?", "{noun}"), ("What does this cost?", "{noun}"), ("Guess before 3, 2, 1!", "{noun}"),
           ("How much for this?", "{noun}")]
GUESS_CLOSE = [("Did you guess right?", "Tell us in the comments", ""), ("How close were you?", "Write your guess below", ""),
               ("Right or wrong?", "Comment your guess", "")]
CROSS_CLOSE = [("And many more parts", "Ask on WhatsApp", "Send us your parts list"),
               ("Need something else too?", "Send us your parts list", ""),
               ("Making a full pack?", "Send your list on WhatsApp", "")]

# {noun} = the first product without its size, {b} = the second one, {fact} / {warn} = line 1 of the hook
TITLES_BY_OPENING = {
    "fact": ["Did you know? {fact}", "{fact} 🤯 Battery parts explained", "{noun}: a fact battery makers should know",
             "{fact} | {noun}"],
    "warning": ["Check this before you buy {noun}", "{warn} ⚠️ {noun}", "Don't buy {noun} before watching this",
                "Buying {noun}? Check this first"],
    "guess": ["Guess the price of this {noun} 🤔", "{noun}: can you guess the price?", "3, 2, 1... what does {noun} cost?",
              "How much is this {noun}? Guess first", "Price challenge: {noun}"],
    "wait": ["{noun}, {b}... wait for the last one", "Battery parts with price: don't skip the last one",
             "Wait for it! {noun} and more with price"],
}
TITLES = {
    "showcase": ["{noun}, {b} and more: size and price", "Battery parts with price: {noun} to {last}",
                 "Do you know the price of {noun}?", "{noun} or {b}? See both with price", "Battery maker? Save this one",
                 "From {noun} to {last}: specs and price", "Battery pack parts from Noida: {noun} and more"],
    "cross": ["What goes with {noun}? 🔋", "{noun} + {b}: buy these together", "Building a battery pack? Start with these",
              "Is your battery pack missing {b}?", "{noun}, {b}, {last}: one order", "Battery pack shopping list: {noun} and more"],
    "compare": ["{noun}: which size do you need?", "Pick the right {noun} in seconds", "{noun} sizes compared with price",
                "Which {noun} fits your pack?", "{noun}: small, big or bigger?"],
    "guess": ["{noun} and {b}: guess both prices"],
    "spotlight": ["{noun} up close: size, use and price", "What is {noun} used for?", "{noun} in 20 seconds",
                  "Why battery makers use {noun}"],
}


def family(category: str) -> str:
    c = (category or "").lower()
    return next((f for f, words in FAMILIES if any(w in c for w in words)), c or "other")


def noun(name: str) -> str:
    """The product without its size: 'Kapton Tape - 25mmX33mtr' -> 'Kapton Tape', 'Silicone Wire 4AWG Black' ->
    'Silicone Wire'."""
    if "potting" in (name or "").lower():
        return "Potting Compound"
    out: list[str] = []
    for w in re.sub(r"\([^)]*\)", " ", name or "").replace("(", " ").split():
        if w[:1].isdigit() or w == "-" or w.lower() in ("with", "model"):
            break
        out.append({"BUS": "Bus", "BAR": "Bar"}.get(w, w))
    words = [w for w in out if w.lower() not in ("universal", "roll")] or (name or "Battery part").split()[:3]
    text = " ".join(words[:4])
    return text[:28].rsplit(" ", 1)[0] if len(text) > 28 else text


def facts_for(f: dict) -> list[tuple[str, str]]:
    """The true facts that fit this product (its kind and, where it matters, its name)."""
    name = f["name"].lower()
    out = [(a, b) for word, a, b in FACTS.get(f["family"], []) if word in name]
    if f["format"] in CELL_SIZES and f["family"] in ("holder", "nickel", "insulation"):
        out.append((f"What does {f['format']} mean?", CELL_SIZES[f["format"]]))
    return out


def choices(opening: str, kind: str, f: dict) -> list[tuple[str, str]]:
    """Every (line 1, line 2) this opening can use for a video that starts with product f."""
    if opening == "fact":
        rows = facts_for(f)
    elif opening == "warning":
        rows = WARNINGS.get(f["family"], [])
    elif opening == "wait":
        rows = WAITS
    elif opening == "guess":
        rows = GUESSES
    else:
        rows = (QUESTIONS if opening == "question" else BENEFITS).get(kind, [])
    vals = {"noun": f["noun"], "a": f["noun"], "use": f["use"]}
    return [(a.format(**vals), b.format(**vals)) for a, b in rows]
