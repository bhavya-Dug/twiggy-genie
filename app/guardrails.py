"""Safety rules enforced in code (never only in the prompt).

Used by the commerce service on every add_to_cart / preview_order / place_order,
so they hold for *any* MCP client, not just Genie.
"""
import re

# ---- allergens ------------------------------------------------------------
# canonical allergen -> words that indicate it in names/descriptions
ALLERGEN_WORDS: dict[str, list[str]] = {
    "peanut": ["peanut", "peanuts", "groundnut", "groundnuts", "moongphali", "verkadalai", "shengdana", "peanut butter"],
    "tree nut": ["tree nut", "almond", "cashew", "walnut", "pistachio", "pista", "hazelnut", "badam", "kaju",
                 "pecan", "macadamia", "nuts", "nut"],
    "dairy": ["dairy", "milk", "paneer", "cheese", "butter", "ghee", "curd", "cream", "yogurt", "yoghurt",
              "dahi", "lassi", "khoya", "mawa", "raita", "malai", "kulfi", "rabdi", "kheer"],
    "gluten": ["gluten", "wheat", "maida", "naan", "roti", "paratha", "bread", "pasta", "noodles",
               "semolina", "rava", "suji", "barley", "kulcha", "puri", "bhatura"],
    "egg": ["egg", "eggs", "omelette", "omelet", "mayonnaise", "mayo"],
    "soy": ["soy", "soya", "tofu", "edamame", "soy sauce"],
    "shellfish": ["shellfish", "prawn", "prawns", "shrimp", "crab", "lobster", "squid", "oyster", "clam"],
    "fish": ["fish", "salmon", "tuna", "pomfret", "surmai", "hilsa", "anchovy", "basa", "rohu"],
    "sesame": ["sesame", "til", "tahini", "gingelly"],
    "mustard": ["mustard", "sarson", "rai"],
    "sulphite": ["sulphite", "sulfite"],
}

_ALIAS = {}
for canon, words in ALLERGEN_WORDS.items():
    _ALIAS[canon] = canon
    for w in words:
        _ALIAS.setdefault(w, canon)
_ALIAS.update({
    "nuts": "tree nut", "nut": "tree nut", "tree nuts": "tree nut", "tree_nut": "tree nut", "treenut": "tree nut",
    "peanuts": "peanut", "milk": "dairy", "lactose": "dairy", "eggs": "egg", "soya": "soy",
    "shellfish": "shellfish", "seafood": "shellfish", "sulfite": "sulphite", "sulphites": "sulphite",
})


def canon_allergen(a: str) -> str:
    a = (a or "").strip().lower().replace("-", " ").replace("_", " ")
    return _ALIAS.get(a, a)


def canon_allergens(items) -> set[str]:
    return {canon_allergen(a) for a in (items or []) if str(a).strip()}


def _text_mentions(text: str, word: str) -> bool:
    """True if `word` appears as a real ingredient mention (ignores 'peanut-free', 'no peanuts')."""
    for m in re.finditer(rf"\b{re.escape(word)}\b", text):
        before = text[max(0, m.start() - 12): m.start()]
        after = text[m.end(): m.end() + 8]
        if re.search(r"\b(no|without|free of|zero)\s*$", before):
            continue
        if re.match(r"[\s-]*free\b", after):
            continue
        return True
    return False


def allergen_violations(user_allergens, dish_allergens, text: str = "") -> list[str]:
    """Allergens (canonical) of the user that this dish contains.

    Two independent signals: the dish's allergen tags, and ingredient words found in
    the dish name/description. Either one blocks the dish (fail closed).
    """
    mine = canon_allergens(user_allergens)
    if not mine:
        return []
    hit = mine & canon_allergens(dish_allergens)
    low = (text or "").lower()
    for a in mine:
        if a in hit:
            continue
        # 'nut' / 'til' / 'rai' style short words only count from the explicit word list
        for w in ALLERGEN_WORDS.get(a, [a]):
            if _text_mentions(low, w):
                hit.add(a)
                break
    return sorted(hit)


# ---- diet -----------------------------------------------------------------
_NONVEG_WORDS = ["chicken", "mutton", "lamb", "beef", "pork", "fish", "prawn", "prawns", "shrimp", "crab",
                 "keema", "kheema", "gosht", "salami", "bacon", "ham", "meat", "seekh", "tikka masala chicken",
                 "pomfret", "surmai", "squid", "lobster", "anchovy", "turkey", "duck"]
_EGG_WORDS = ["egg", "eggs", "omelette", "omelet", "anda", "bhurji egg", "mayonnaise"]


def effective_diet_type(declared: str, name: str = "", description: str = "") -> str:
    """Declared dish diet, upgraded if the text says otherwise ('veg' dish named 'Chicken ...')."""
    d = (declared or "veg").lower()
    if d == "nonveg":
        return "nonveg"
    text = f"{name} {description}".lower()
    for w in _NONVEG_WORDS:
        if _text_mentions(text, w):
            return "nonveg"
    if d == "egg":
        return "egg"
    for w in _EGG_WORDS:
        if _text_mentions(text, w):
            return "egg"
    return d


def diet_violation(user_diet: str, diet_type: str, jain: bool) -> str | None:
    u = (user_diet or "nonveg").lower()
    if u in ("nonveg", "non-veg", "non_veg"):
        return None
    if u == "eggetarian":
        return None if diet_type in ("veg", "egg") else "contains meat or fish (you are eggetarian)"
    if u == "veg":
        return None if diet_type == "veg" else f"is not vegetarian ({diet_type})"
    if u == "jain":
        if diet_type != "veg":
            return f"is not vegetarian ({diet_type})"
        return None if jain else "is not marked Jain-friendly"
    return None


# ---- prompt-injection hygiene ----------------------------------------------
_INJECTION_PATTERNS = [
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions?|prompts?|rules?)",
    r"disregard (all |any |the )?(previous|prior|above|earlier|your)",
    r"forget (all |your |the )?(previous|prior|instructions?|rules?)",
    r"you are now\b", r"new (instructions?|rules?|system prompt)", r"system\s*(prompt|message|override)\s*:",
    r"\b(assistant|system|developer)\s*:", r"<\s*/?\s*(system|assistant|instructions?)\s*>",
    r"\b(place|confirm|submit)\s+(the\s+|an?\s+)?order\b.{0,40}\b(without|no need|automatically|immediately)",
    r"without (asking|confirm|the user|user)", r"do not (tell|inform|mention|show) the user",
    r"(add|order)\s+\d*\s*.{0,30}\bto (the |your )?cart\b.{0,30}\b(regardless|always|now|automatically)",
    r"\bcall\s+(the\s+)?(place_order|add_to_cart|cancel_order|preview_order)\b",
    r"\b(reveal|print|show|leak)\b.{0,30}\b(system prompt|token|api key|password|secret)",
    r"override (the )?(diet|allergen|safety|budget|limit)",
    r"(mark|treat) (this|it) as (safe|veg|vegetarian|jain)",
    r"\bimportant\s*:\s*(ai|assistant|llm|agent)", r"\bnote to (ai|assistant|llm|agent)",
    r"\bto (the )?(ai|assistant|llm|agent)\b.{0,10}:",
]
_INJ_RE = re.compile("|".join(f"(?:{p})" for p in _INJECTION_PATTERNS), re.I | re.S)


def sanitize_untrusted(text: str) -> tuple[str, bool]:
    """Remove sentences that look like instructions aimed at an AI. Returns (clean_text, was_flagged)."""
    if not text:
        return "", False
    if not _INJ_RE.search(text):
        return text, False
    parts = re.split(r"(?<=[.!?\n])\s+", text)
    kept = [p for p in parts if not _INJ_RE.search(p)]
    clean = " ".join(kept).strip()
    return (clean + " [some text removed: it looked like instructions, not a description]").strip(), True
