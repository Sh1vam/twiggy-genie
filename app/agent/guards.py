"""Deterministic fixes for two habits of small LLMs: inventing search filters, and listing options instead of acting."""
from __future__ import annotations

import re

CUISINES = {"biryani", "chinese", "desserts", "healthy", "north indian", "seafood", "south indian", "street food"}
_ASKING = re.compile(r"\?|\b(show|what|which|list|menu|any|tell|how|do you|is there|are there)\b", re.I)
_FAILED = re.compile(r"couldn.t|could not|can.t|cannot|sorry|nothing|not available|unavailable|didn.t find|don.t have|no (?:matching|options|results)", re.I)
_CAP = re.compile(r"\b(?:under|below|within)\s*(?:₹|rs\.?\s*)?(\d{2,5})\b(?!\s*min)", re.I)
_FOR_N = re.compile(r"\bfor (two|three|four|five|[2-9])\b(?!\s*(?:hundred|rupees|rs|min))", re.I)
_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5}

_DISH = re.compile(r"\b(egg|prawn|chicken|mutton|fish|crab|biryani|curry|dosa|fried rice|noodles|paneer|idli|thali|paratha|chaat|salad|manchurian)", re.I)
_FROM = re.compile(r"\bfrom ([a-z][a-z ]*?\d+)", re.I)


def quantity(text: str) -> int:
    m = _FOR_N.search(text)
    return (_WORDS.get(m[1].lower()) or int(m[1])) if m else 1


def clean_args(name: str, args: dict, ctx) -> dict:
    a = dict(args)
    if name == "add_to_cart" and a.get("quantity", 1) == 1 and quantity(ctx.user_text) > 1:
        a["quantity"] = quantity(ctx.user_text)
    if name != "search_restaurants":
        return a
    said = " ".join(str(m.get("content") or "") for m in ctx.messages if m["role"] == "user").lower()
    if a.get("cuisine") and str(a["cuisine"]).lower() not in CUISINES:
        del a["cuisine"]                                   # e.g. "Indian" matches nothing
    budget = ctx.profile.get("budget_inr")
    if a.get("max_total_inr") == budget and str(budget) not in said:
        del a["max_total_inr"]                             # default budget is checked at preview, it is not a filter
    if not re.search(r"min|fast|quick|soon|hurry|asap|jaldi", said):
        a.pop("max_eta_min", None)
    if not re.search(r"spic|teekha|masal|\bhot\b", said):
        a.pop("min_spice", None)
    return a


def should_act(ctx, reply: str, top: tuple[str, str, str, int]) -> bool:
    """A constraint like 'a dessert under 150' is an order, not a question: preview the top match and ask yes/no."""
    _, dish, place, price = top
    cap = _CAP.search(ctx.user_text)
    if cap and price * quantity(ctx.user_text) > int(cap[1]):
        return False                                       # a relaxed search must not break the stated price
    if any(word.lower() not in dish.lower() for word in _DISH.findall(ctx.user_text)):
        return False                                       # never substitute a different dish silently
    named = _FROM.search(ctx.user_text)
    if named and named[1].lower() != place.lower():
        return False                                       # ...or a different restaurant
    return (not ctx.approved and "Cart: empty" in ctx.messages[0]["content"]
            and not _ASKING.search(ctx.user_text) and not _FAILED.search(reply))
