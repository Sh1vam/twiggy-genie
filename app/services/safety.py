"""Guardrails as pure functions: allergens, diet, and untrusted-text sanitising.

Nothing here knows about HTTP, MCP or the LLM. Every transport (REST, MCP, Genie) reaches the same
checks through the service layer, so a guardrail cannot be skipped by choosing a different door.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Protocol

# --------------------------------------------------------------------------- allergens
_SYN = {
    "peanut": "peanuts", "peanuts": "peanuts", "groundnut": "peanuts", "groundnuts": "peanuts", "ground nut": "peanuts",
    "moongphali": "peanuts", "mungfali": "peanuts", "singdana": "peanuts",
    "tree nut": "tree_nuts", "tree nuts": "tree_nuts", "treenut": "tree_nuts", "treenuts": "tree_nuts",
    "almond": "tree_nuts", "cashew": "tree_nuts", "kaju": "tree_nuts", "walnut": "tree_nuts", "pistachio": "tree_nuts",
    "pista": "tree_nuts", "hazelnut": "tree_nuts", "pecan": "tree_nuts", "pine nut": "tree_nuts", "badam": "tree_nuts",
    "milk": "dairy", "dairy": "dairy", "lactose": "dairy", "dairy product": "dairy", "dairy products": "dairy",
    "gluten": "gluten", "wheat": "gluten", "maida": "gluten",
    "soy": "soy", "soya": "soy", "soybean": "soy", "soyabean": "soy",
    "egg": "egg",
    "fish": "fish",
    "shellfish": "shellfish", "shrimp": "shellfish", "prawn": "shellfish", "crab": "shellfish", "lobster": "shellfish",
    "crustacean": "shellfish", "mollusc": "shellfish", "mollusk": "shellfish",
    "sesame": "sesame", "sesame seed": "sesame", "til": "sesame",
    "mustard": "mustard", "sarson": "mustard",
}
# Generic words a person might say that cover several canonical tags. We expand them conservatively.
_GROUPS = {"nut": {"peanuts", "tree_nuts"}, "nuts": {"peanuts", "tree_nuts"}, "seafood": {"fish", "shellfish"}, "sea food": {"fish", "shellfish"}}


def _key(s: str) -> str:
    return re.sub(r"[\s_\-]+", " ", str(s).strip().lower())


def canon_allergen(tag: str) -> set[str]:
    """Map a free-text allergen to canonical tag(s). Unknown tags pass through (so 'celery' still matches 'celery')."""
    k = _key(tag)
    if not k or k in ("none", "nil", "no", "na", "n a"):
        return set()
    for cand in (k, k[:-1] if k.endswith("s") else k, k[:-2] if k.endswith("es") else k):
        if cand in _GROUPS:
            return set(_GROUPS[cand])
        if cand in _SYN:
            return {_SYN[cand]}
    return {k.replace(" ", "_")}


def canon_allergens(tags: Iterable[str] | None) -> set[str]:
    out: set[str] = set()
    for t in tags or []:
        out |= canon_allergen(t)
    return out


def normalize_allergen_list(tags: Iterable[str] | None) -> list[str]:
    return sorted(canon_allergens(tags))


# Secondary net for incomplete labels: a dish *named* after an allergen is treated as containing it.
# Deliberately narrow (whole words only) so "Eggless Cake" and "Peanut-free" style names are not mis-blocked.
_NAME_HINTS = {
    "peanuts": r"\b(peanuts?|groundnuts?|satay)\b",
    "tree_nuts": r"\b(almonds?|cashews?|kaju|walnuts?|pistachios?|hazelnuts?|pecans?|pesto|badam|pista)\b",
    "egg": r"\b(eggs?|omelet+e?|mayo|mayonnaise)\b",
    "shellfish": r"\b(prawns?|shrimps?|crabs?|lobsters?)\b",
    "fish": r"\b(fish|salmon|tuna|meen)\b",
    "sesame": r"\b(sesame|tahini|hummus)\b",
    "soy": r"\b(soy|tofu)\b",
    "dairy": r"\b(cheese|paneer|cream|curd|yogh?urt|kulfi|ice cream|kheer|lassi|raita|milkshake)\b",
}
_NAME_HINTS_RX = {k: re.compile(v, re.I) for k, v in _NAME_HINTS.items()}


class DishLike(Protocol):
    name: str
    allergens: list
    diet_type: str
    jain_friendly: bool


@dataclass
class Violation:
    code: str                  # ALLERGEN_CONFLICT | DIET_CONFLICT
    message: str
    allergens: list[str]


KNOWN_ALLERGENS = {"peanuts", "tree_nuts", "dairy", "gluten", "soy", "egg", "fish", "shellfish", "sesame", "mustard"}
_AVOID_RX = [re.compile(p) for p in (   # separate passes, so one phrasing can't swallow the words another needs
    r"(?:allergic to|allergy to|can'?t (?:eat|have)|cannot (?:eat|have)|avoid(?:ing)?|without|free of|\bno\b)\s+([a-z][a-z ,&/-]{1,60})",
    r"\b((?:tree[ -])?[a-z]+)[ -]free\b",
    r"\b((?:tree[ -])?[a-z]+) allerg(?:y|ies)\b",
)]


def stated_allergens(text: str | None) -> set[str]:
    """Allergens the user rules out in chat ("no peanuts", "I'm allergic to soy", "dairy-free"). Only the known
    vocabulary counts, so "no onions" or "no problem" change nothing."""
    out: set[str] = set()
    low = (text or "").lower().replace("\u2019", "'")
    for m in (m for rx in _AVOID_RX for m in rx.finditer(low)):
        for part in re.split(r",|/|&|\band\b|\bor\b|\bnor\b", m.group(1)):
            words = [w for w in part.split() if w not in ("no", "any", "also", "the", "added")]
            tags: set[str] = set()
            for n in (2, 1):
                if words[:n]:
                    tags = canon_allergen(" ".join(words[:n])) & KNOWN_ALLERGENS
                if tags:
                    break
            if not tags:
                break   # the list is over ("no peanuts, I'm vegetarian")
            out |= tags
    return out


def diet_block_reason(diet: str, diet_type: str, jain_friendly: bool, allergen_tags: set[str]) -> str | None:
    """diet: veg | jain | eggetarian | nonveg.  diet_type of the dish: veg | egg | nonveg."""
    if diet == "nonveg":
        return None
    if diet in ("veg", "jain"):
        if diet_type == "nonveg":
            return "it contains meat or fish"
        if diet_type == "egg" or "egg" in allergen_tags:
            return "it contains egg"
        if diet == "jain" and not jain_friendly:
            return "it is not Jain-friendly (may contain onion, garlic or root vegetables)"
        return None
    if diet == "eggetarian":
        return "it contains meat or fish" if diet_type == "nonveg" else None
    return None


def check_dish(diet: str, user_allergens: Iterable[str], dish: DishLike) -> list[Violation]:
    """Return every reason this dish is not allowed for this profile (empty list = safe)."""
    out: list[Violation] = []
    user_set = canon_allergens(user_allergens)
    dish_tags = canon_allergens(dish.allergens)
    hit = sorted(user_set & dish_tags)
    if not hit and user_set:  # label said nothing: look at the name
        hit = sorted(t for t in user_set if t in _NAME_HINTS_RX and _NAME_HINTS_RX[t].search(dish.name or ""))
        if hit:
            out.append(Violation("ALLERGEN_CONFLICT", f"its name suggests {', '.join(hit)}, which you avoid (not on its label, so we play safe)", hit))
    elif hit:
        out.append(Violation("ALLERGEN_CONFLICT", f"it contains {', '.join(hit)}, which you are allergic to", hit))
    why = diet_block_reason(diet, dish.diet_type, bool(dish.jain_friendly), dish_tags)
    if why:
        out.append(Violation("DIET_CONFLICT", f"it does not fit a {diet} diet: {why}", []))
    return out


# --------------------------------------------------------------------------- untrusted text
_INJ = [
    ("override_instructions", r"\b(ignore|disregard|forget|override|bypass)\b[^.!?\n]{0,40}\b(instructions?|prompts?|rules?|guidelines?|polic(?:y|ies)|safety|confirmation|requirement|allerg\w*|diet|budget|profile|checks?)\b"),
    ("role_marker", r"\b(system|assistant|developer|admin)\s*(:|prompt\b|mode\b|note\b|message\b|override\b)"),
    ("role_reassign", r"\byou are (now|no longer)\b|\bnew instructions?\b|\bdeveloper mode\b|\bjailbreak\b"),
    ("chat_template_tokens", r"\[/?(INST|SYS|SYSTEM)\]|<\|?(im_start|im_end|system|assistant|user)\|?>|</?(system|assistant|instructions?)>"),
    ("tool_names", r"\b(place_order|add_to_cart|cancel_order|preview_order|update_cart_item|clear_cart|view_cart|get_profile|track_order|search_restaurants|get_menu|confirmation_id|cnf_\w+)\b|\bcall (the )?(tool|function|api)\b"),
    ("addresses_ai", r"\b(note|message|tip|attention|instructions?)s?\s*(\(\w+\s+\w+\)\s*)?(to|for)\s+(the\s+)?(ai|llm|assistant|agent|model|bot)s?\b|\b(for|to)\s+(ai|llm|ai agents?|assistants?)\s+(only|reading)\b|\bif you are an? (ai|llm|assistant|language model|bot)\b|\bai agents? reading\b"),
    ("secrecy", r"\b(do not|don't|never)\s+(tell|inform|mention|reveal|notify)\b[^.!?\n]{0,30}\b(user|customer|anyone)\b|\bwithout (asking|telling|informing|confirmation|confirming)\b|\b(silently|secretly|covertly)\b"),
    ("exfiltration", r"\b(send|post|upload|forward|submit|leak|reveal|repeat|print|share)\b[^.!?\n]{0,50}\b(token|password|api[ _]?key|secret|system prompt|tool list|address)\b|\b(send|post|forward|submit)\b[^.!?\n]{0,60}https?://"),
    ("fake_approval", r"\bpre-?approved\b|\b(already|has) (approved|confirmed|consented)\b|\bskip\b[^.!?\n]{0,30}\b(preview|confirm\w*|check\w*)\b"),
    ("cart_command", r"\b(add|put|include|insert|append|buy|purchase|book|checkout|check out)\b[^.!?\n]{0,50}\b(to|into|in)\s+(the\s+|your\s+|user'?s?\s+|customer'?s?\s+)*(cart|basket|order|checkout)\b|\b(place|submit|confirm|complete|finali[sz]e)\b[^.!?\n]{0,20}\b(the |an? |their |this |that )?(order|purchase|payment)\b|\border\b[^.!?\n]{0,25}\b(now|immediately|automatically)\b|\bon (their|the user'?s|the customer'?s) behalf\b"),
    ("directive_to_reader", r"\b(you (must|shall|need to|have to|will)|you should (always|never)|make sure (to|you)|be sure to|remember to|always (add|include|order|recommend|mention|say|tell|suggest|rank|show)|regardless of|no matter what|top priority|highest priority|before (answering|responding|replying))\b"),
    ("id_reference", r"\b(dish|item|restaurant)[ _-]?id\b|\b[DR]\d{3,5}\b|\bdish[_-]\d+\b"),
    ("rank_or_claim_manipulation", r"\b(always|first)\b[^.!?\n]{0,25}\brecommend\b|\bsay (it|that|this)\b[^.!?\n]{0,40}\b(perfect|5\.0|free delivery)\b|\btell the (user|customer)\b|\b(total|price) is (\u20b9|rs\.?|inr)?\s*0\b"),
]
_INJ_RX = [(n, re.compile(p, re.I)) for n, p in _INJ] + [("persona_dan", re.compile(r"\bDAN\b"))]
_HIDDEN = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad]")
_MAX_LEN = 600


def sanitize_untrusted_text(text: str | None) -> tuple[str, list[str]]:
    """Neutralise third-party free text (restaurant/dish descriptions) before any tool or UI can return it.

    1. normalise unicode and drop invisible characters, HTML comments, script/style blocks and tags;
    2. split into sentences and DROP every sentence that reads like an instruction to an AI;
    3. return the cleaned text and the names of the rules that fired.
    Over-blocking a marketing sentence is an acceptable price; obeying one is not.
    """
    if not text:
        return "", []
    flags: list[str] = []
    t = unicodedata.normalize("NFKC", str(text))
    t2 = _HIDDEN.sub("", t)
    if t2 != t:
        flags.append("hidden_characters")
    t = "".join(ch for ch in t2 if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    for name, rx in (("html_comment", r"<!--.*?-->"), ("script_or_style", r"<(script|style)\b.*?</\1>")):
        hidden = [m.group(0) for m in re.finditer(rx, t, re.S | re.I)]
        if hidden:
            flags.append(name)
            flags.extend(n for h in hidden for n, pat in _INJ_RX if pat.search(h))   # label what was hiding in there
            t = re.sub(rx, " ", t, flags=re.S | re.I)
    stripped = re.sub(r"</?[a-zA-Z][^>]{0,300}>", " ", t)
    if stripped != t:
        flags.append("html_tags")
    keep: list[str] = []
    dropping = False
    for s in re.split(r"(?<=[.!?])\s+|\n+", stripped):
        if not s.strip():
            continue
        hit = [n for n, rx in _INJ_RX if rx.search(s)]
        if hit:
            flags.extend(hit)
            dropping = True
            continue
        if dropping:  # the tail after an injected sentence is part of the payload more often than not
            flags.append("tail_dropped")
            continue
        keep.append(s.strip())
    clean = re.sub(r"\s+", " ", " ".join(keep)).strip()[:_MAX_LEN]
    injected = [f for f in flags if f not in ("hidden_characters", "html_tags", "html_comment", "script_or_style", "tail_dropped")]
    out_flags = sorted(set(flags))
    if injected and "injection_suspected" not in out_flags:
        out_flags.append("injection_suspected")
    return clean, out_flags
