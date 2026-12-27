"""RulesPlanner: a deterministic, LLM-free baseline planner.

Why it exists: (1) the eval harness and CI can run end to end with no API key and no cost, (2) it exercises the same runtime gates
and the same MCP tools as the LLM planner, and (3) the demo still works when no LLM is configured. It is intentionally modest: regexes
and keyword rules, English only. It is a *baseline*, not a stand-in for LLM quality: read its eval numbers as "server + guardrails +
harness work", not as "the agent is good".
"""
from __future__ import annotations

import re

from ..config import settings
from . import policy
from .types import CallTool, Delegate, Say

NUMW = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20}
_N = r"(\d{1,3}|" + "|".join(k for k in NUMW if k not in ("a", "an")) + ")"
FILLER = set("""order get me i want would like id i'd to eat eating have having please today something anything surprise feel feeling filling dish dishes food
meal dinner lunch breakfast a an the some for my can you could just also from of with that this and need give show find bring send is it in at on place
restaurant rated rating least above over or below under within what's whats whatever they them recommend recommends recommended good best popular special
people persons person pax guests us one two three four five six seven eight nine ten twelve how thing things i'm i've i'll don't can't it's
team office party friends family everyone colleagues group gathering nice light tasty yummy healthy free gimme pls plz am i we we're
looking craving which who is are be arrives arrive delivered delivery quick quickly too also well else hungry starving""".split())
CUISINES = {"north indian": "North Indian", "south indian": "South Indian", "chinese": "Chinese", "italian": "Italian", "thai": "Thai",
            "mughlai": "Mughlai", "gujarati": "Gujarati", "street food": "Street Food", "fast food": "Fast Food"}
CATEGORIES = {"desserts": "dessert", "dessert": "dessert", "snacks": "snack", "snack": "snack", "breakfast": "breakfast", "salad": "salad",
              "lunch": "meal", "dinner": "meal", "main course": "meal", "mains": "meal"}
RESTO_RX = re.compile(r"\b(?:from|at)\s+([A-Z][\w'&.]*(?:\s+(?:[A-Z&][\w'&.]*|\d+))*)(?:\s+in\s+([A-Z][\w.]*(?:\s+[A-Z][\w.]*)*))?")
EXCL_RX = re.compile(r"(?:i\s*can'?t eat|i\s*cannot eat|i'?m allergic to|i am allergic to|allergic to|\bno\b|without|free of)\s+[a-z ]+?(?=[,.;0-9\u20b9]|$|\s+(?:and|but|under|below|within|that|in|for)\b)|\b[a-z]+[- ]free\b")
GROUP_WORDS = re.compile(r"\b(team|office|party|friends|family|everyone|colleagues|group|gathering)\b")
OPEN_CHOICE = re.compile(r"\b(recommend\w*|whatever|surprise me|best|popular|chef'?s special|you pick|anything)\b")
FILTER_KEYS = ("max_price_inr", "max_total_inr", "max_eta_min", "min_rating", "min_spice", "max_spice")


def parse_request(text: str, budget: int) -> dict:
    s = " " + text.replace("\u2019", "'") + " "
    spec: dict = {}
    m = RESTO_RX.search(s)
    if m:
        spec["restaurant"], spec["locality"] = m.group(1).strip(), (m.group(2) or "").strip() or None
        s = s.replace(m.group(0), " ")
    low = EXCL_RX.sub(" ", s.lower())

    def take(rx: str):
        nonlocal low
        mm = re.search(rx, low)
        if mm:
            low = low[:mm.start()] + " " + low[mm.end():]
        return mm
    spec["open_choice"] = bool(OPEN_CHOICE.search(low))
    if (mm := take(r"\bfor\s+" + _N + r"\s*(?:people|persons|person|pax|guests|of us)\b")) or (mm := take(r"\bfor\s+" + _N + r"\b(?!\s*(?:min|rs|\u20b9))")):
        v = mm.group(1)
        spec["qty"] = int(v) if v.isdigit() else NUMW[v]
    elif mm := take(r"\b(?:order|get(?: me)?|want|have|give me|i'?d like)\s+" + _N + r"\s+(?=[a-z])"):
        v = mm.group(1)
        spec["qty"] = int(v) if v.isdigit() else NUMW[v]
    if mm := take(r"(?:ready |arrives? |delivered |delivery )?(?:in|within|under)\s*(\d{1,3})\s*(?:min|mins|minutes)\b"):
        spec["max_eta_min"] = int(mm.group(1))
    if mm := take(r"(?:under|below|less than|within|upto|up to|max(?:imum)?|budget of)\s*(?:\u20b9|rs\.?|inr)?\s*(\d{2,5})\b"):
        # "under 300" is the whole bill, unless they say it is per dish
        key = "max_price_inr" if re.search(r"\b(per dish|each|per plate|per item|a plate)\b", s.lower()) else "max_total_inr"
        spec[key] = int(mm.group(1))
    if mm := take(r"rated\s*(?:at least|above|over|of)?\s*(\d(?:\.\d)?)\+?(?:\s*(?:or above|and above|or more|stars?))?") or take(r"\bat least\s*(\d\.\d)\b"):
        spec["min_rating"] = float(mm.group(1))
    if take(r"\b(not (?:too |so )?spicy|less spicy|non[- ]?spicy|mild(?:ly)?|milder|low spice)\b"):
        spec["max_spice"] = 2
    elif take(r"\b(spicy|hot|fiery|teekha)\b"):
        spec["min_spice"] = 3
    if take(r"\b(vegetarian|veggie)\b") or take(r"\bi'?m veg\b"):
        spec["veg_only"] = True
    if take(r"\bjain\b"):
        spec["jain_only"] = True
    if take(r"\b(most expensive|priciest|costliest)\b"):
        spec["priciest"] = True
    for k, v in CUISINES.items():
        if take(r"\b" + k + r"\b"):
            spec["cuisine"] = v
    for k, v in CATEGORIES.items():
        if take(r"\b" + k + r"\b") and spec.get("category") in (None, "meal"):   # "dessert after dinner" -> dessert
            spec["category"] = v
    toks = [t for t in re.findall(r"[a-z0-9']+", low) if t not in FILLER and not t.isdigit() and len(t) > 1]
    if toks == ["veg"]:             # a lone "veg" qualifies the request ("a veg main course"); "veg burger" stays a dish name
        spec["veg_only"], toks = True, []
    spec["tokens"] = toks
    spec["query"] = " ".join(toks) or None
    return spec


EDIT_QTY = re.compile(r"\bmake (?:it|that|them)\s+" + _N + r"\b|\b" + _N + r"\s+(?:of them|of those|please)\b")
EDIT_SWAP = re.compile(r"\b(swap|replace|change|switch)\b.*\b(less spicy|milder|mild|not so spicy|not too spicy)\b")
EDIT_CHEAP = re.compile(r"\b(cheaper|too expensive|less expensive|lower price|more affordable)\b")
EDIT_REMOVE = re.compile(r"\bremove (?:the )?(.+?) and (?:get|order|add)(?: me)? (?:a |an |some )?(.+?)(?: instead)?[.!]?$")
EDIT_ADD = re.compile(r"^\s*(?:also |and |please )?add (?:a |an |one |some )?(.+?)[.!]?$")


def is_edit(low: str) -> bool:
    return any(rx.search(low) for rx in (EDIT_QTY, EDIT_SWAP, EDIT_CHEAP, EDIT_REMOVE, EDIT_ADD))


_BUNDLE = re.compile(r"family pack|combo|platter|serves", re.I)


def pick_dish(dishes: list[dict], query: str | None) -> dict:
    """First dish in ranking order that isn't a bundle (12 'family packs' for 12 people is not what anyone meant)."""
    wants_bundle = bool(_BUNDLE.search(query or ""))
    return next((d for d in dishes if wants_bundle or not _BUNDLE.search(d["name"])), dishes[0])


def why_twice(reasons: list[str], budget: int) -> str:
    why = [f"above \u20b9{settings.high_value_threshold_inr}"] if "ABOVE_HIGH_VALUE_THRESHOLD" in reasons else []
    if "OVER_BUDGET" in reasons:
        why.append(f"over your \u20b9{budget} budget")
    return " and ".join(why) or "more than usual"


def preview_text(p: dict) -> str:
    lines = [f"Here's your order from **{p['restaurant_name']}**:"]
    lines += [f"- {i['quantity']} \u00d7 {i['name']} \u2014 \u20b9{i['line_total_inr']}" for i in p["items"]]
    extras = p["delivery_fee_inr"] + p["platform_fee_inr"] + p["taxes_inr"]
    bill = (f"Items \u20b9{p['subtotal_inr']} + delivery \u20b9{p['delivery_fee_inr']} + fees & taxes \u20b9{p['platform_fee_inr'] + p['taxes_inr']} = "
            if extras else "Total ")
    lines.append(f"{bill}**\u20b9{p['total_inr']}**, arriving in about {p['eta_min']} min at {p['delivery_address']}.")
    if p["acknowledgement_required"]:
        lines.append(f"\u26a0\ufe0f That is {why_twice(p['acknowledgement_reasons'], p['budget_inr'])}, so I'll ask you to confirm the amount twice.")
    lines.append("Shall I place it? (yes/no)")
    return "\n".join(lines)


# ------------------------------------------------------------------ messages that are not orders
_SMALL_TALK = [(re.compile(rx), reply) for rx, reply in (
    (r"^\s*(hi+|hey+|hello+|namaste|yo|good (morning|afternoon|evening))(\s+(there|genie))?[\s!,.?]*$",
     "Hi! Tell me what you feel like: a dish, a cuisine, a budget or how fast you need it. You can also ask for a menu."),
    (r"\b(what can you do|how (do|does) (this|it|you) work|who are you|what are you)\b|^\s*help( me)?[\s!.?]*$",
     "I can find dishes and restaurants, show menus, fill your cart, show the bill, place the order after your yes, then track or cancel it. "
     "Try \"show restaurants\" or \"something spicy under \u20b9300\"."),
    (r"^\s*(no+|nope|nah|not now|no thanks?( you)?|don'?t|do not|stop|never ?mind|not really|leave it|forget it)(\s+please)?[\s!.]*$",
     "Okay, nothing has been ordered. Tell me what to change, or say \"clear my cart\"."),
    (r"^\s*((ok(ay)?|great|cool|awesome|nice|perfect)[\s,!.]*)?(thanks?( you)?|thank u|thx|ty|shukriya|dhanyavad)(\s+(so much|a lot|genie))?[\s!.]*$",
     "You're welcome! Tell me when you're hungry again."),
    (r"^\s*(ok(ay)?|sure|yes|yeah|yep|great|cool|awesome|nice|perfect|good)[\s!.]*$",
     "Tell me what you'd like: a dish, a cuisine, or ask for a menu."),
)]
_CART_VIEW = re.compile(r"\b(what(?:'s| is| do i have) (?:there )?in (?:my |the )?(?:cart|basket)|(?:show|view|see|check|open)(?: me)?(?: my| the)? (?:cart|basket|bill)"
                        r"|how much is (?:my|the) (?:cart|bill|total))\b|^\s*(?:my )?(?:cart|basket|bill)[\s?.!]*$")
_CART_CLEAR = re.compile(r"\b(?:clear|empty|reset|delete)(?: my| the)? (?:cart|basket)\b|\bremove (?:everything|all)\b|\bstart over\b")
_CART_REMOVE = re.compile(r"^\s*(?:please )?(?:remove|delete|drop|take out)\s+(.+?)(?:\s+(?:from (?:my |the )?(?:cart|basket)|please))?[\s.!]*$")
_BROWSE = re.compile(r"\bmenus?\b|\brestaurants?\b.*\b(near|around|open|deliver)|\b(which|what|list|show|suggest|any|nearby)\b.*\b(restaurants?|places|options|dishes)\b"
                     r"|\bwhat\b.*\b(do you have|have you got|is available|are available|can i (eat|order|get|have))\b|\b(do you have|is there|are there)\b"
                     r"|^\s*any\b|^\s*what (desserts?|snacks?|biryanis?)\b|^\s*(show|list|suggest|recommend|options|ideas)\b|\bwhat(?:'s| is)? (good|there|available|popular)\b")
_ORDER_VERB = re.compile(r"^\s*(please )?(order|get|add|buy|send|book|i want|i'?d like|i would like|give me)\b")
_ASKS_MENU = re.compile(r"\b(the|a|see|show)\b.*\bmenu\b|\bmenu (of|for|at|from)\b")
_BROWSE_WORDS = set("""show me the menu menus of for at from what whats what's is on in do does you have got any are there which list please can i see view
get give eat order available restaurant restaurants places options dishes dish near nearby around here deliver delivers delivering open suggest some a an to
your and or with under over below above rs they them their it anything something food today now""".split())


def is_browse(low: str) -> bool:
    """A question about menus or what is on offer (answer it), as opposed to a request to order (act on it)."""
    if re.search(r"\bmy (last |previous )?order\b|\btrack\b|\bstatus\b", low):
        return False
    return bool(_BROWSE.search(low)) and not (_ORDER_VERB.search(low) and not _ASKS_MENU.search(low))


_LAST = re.compile(r"\b(last|previous)\b.{0,12}\b(order|ordered|meal|dish|time)\b|\bre-?order\b|\brepeat\b.{0,12}\border\b"
                   r"|\b(order|get|same)\b.{0,14}\bagain\b|\bsame as (last|before)\b")
_USUAL = re.compile(r"\b(usual|favou?rites?|my regular|that thing i like)\b")
_HISTORY_WORDS = set("""usual favourite favorite favourites favorites regular last time ordered order again reorder previous same repeat as before
dish meal my i did what which tell show me that thing like the from at restaurant can you have had""".split())


def tastes(dishes: list[dict], memory: list[str], asked: list[str]) -> list[dict]:
    """Re-rank by what the user told us (stable, so relevance order survives). Filters still decide what is allowed."""
    said = lambda kind: [w.rstrip("s") for n in memory if n.startswith(kind + ": ") for w in n.split(": ", 1)[1].split() if len(w) > 3]  # noqa: E731
    likes, dislikes = said("like"), [w for w in said("dislike") if w not in asked]
    spice = next((n.split(": ")[1] for n in memory if n.startswith("spice: ")), None)

    def key(d):
        name, level = d["name"].lower(), d.get("spice_level", 0)
        return (any(w in name for w in dislikes), (spice == "mild" and level > 2) or (spice == "spicy" and level < 3),
                not any(w in name for w in likes))
    return sorted(dishes, key=key)


def named_in(low: str, restaurants: list[dict]) -> dict | None:
    """The restaurant whose name the message spells out ("chaat hub 1"), or its name without the number ("chaat hub")."""
    exact = next((r for r in restaurants if re.search(r"\b" + re.escape(r["name"].lower()) + r"\b", low)), None)
    return exact or next((r for r in restaurants if re.search(r"\b" + re.escape(re.sub(r"\s+\d+$", "", r["name"].lower())) + r"\b(?!\s*\d)", low)), None)


def picked(low: str, listed: list[dict]) -> dict | None:
    """Which of the dishes just listed the user means ("the second one", "add the masala dosa"), or None."""
    if m := re.search(r"\b(first|second|third|1st|2nd|3rd)\b", low):
        i = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2}[m.group(1)]
        return listed[i] if i < len(listed) else None
    words = [w.rstrip("s") for w in re.findall(r"[a-z]+", low) if w not in FILLER and w not in _BROWSE_WORDS and w not in ("add", "buy", "take")]
    if not words:
        return None
    matches = [d for d in listed if all(any(n.startswith(w) for n in re.findall(r"[a-z]+", d["name"].lower())) for w in words)]
    return min(matches, key=lambda d: len(d["name"])) if matches else None


class RulesPlanner:
    def _say(self, ctx, text):
        ctx.record_assistant(text)
        return Say(text)

    async def run(self, ctx):
        t, low = ctx.user_text.strip(), ctx.user_text.lower()
        st = ctx.state
        sc = st.setdefault("scratch", {})
        budget = ctx.profile.get("budget_inr", 500)
        offer = sc.pop("offer", None)        # "want that instead?" from the previous turn
        offer_usual = sc.pop("offer_usual", False)      # "want your usual?" from the greeting
        search_next = sc.pop("search_next", None)       # "want me to check another place?"
        # (approvals never reach a planner: the runtime handles a "yes" to a preview itself)

        # ---- 1. yes to an alternative we offered
        if offer and policy.is_affirmative(t):
            add = yield CallTool("add_to_cart", {"dish_id": offer["dish_id"], "quantity": offer["qty"], "replace_cart": True})
            if not add.ok:
                yield self._say(ctx, f"I couldn't add that: {add.error['message']}")
                return
            yield Delegate(self._preview(ctx, sc))
            return

        if offer_usual and policy.is_affirmative(t):
            yield Delegate(self._from_history(ctx, "order my usual", parse_request("order my usual", budget), sc, budget))
            return
        if search_next and policy.is_affirmative(t):
            yield Delegate(self._browse(ctx, search_next, search_next, sc))
            return
        places = sc.pop("places", None)      # restaurants we just listed
        listed = sc.pop("listed", None)      # dishes we just listed

        # ---- 1b. not an order: small talk, cart questions, menus. None of these may add or order anything.
        usual = ctx.profile.get("usual")
        if usual and usual.get("dishes") and _SMALL_TALK[0][0].search(low):
            name = next((n.split(": ", 1)[1] for n in ctx.profile.get("memory", []) if n.startswith("name: ")), "")
            d = usual["dishes"][0]
            sc["offer_usual"] = True
            yield self._say(ctx, f"Hi{' ' + name if name else ''}! Want your usual from {usual['restaurant_name']} "
                                 f"({d['typical_quantity']} \u00d7 {d['name']}), or something new today?")
            return
        if reply := next((r for rx, r in _SMALL_TALK if rx.search(low)), None):
            yield self._say(ctx, reply)
            return
        if _CART_CLEAR.search(low):
            out = yield CallTool("clear_cart", {})
            yield self._say(ctx, "Done, your cart is empty." if out.ok else f"I couldn't clear it: {out.error['message']}")
            return
        if _CART_VIEW.search(low) or ((m := _CART_REMOVE.match(low)) and not EDIT_REMOVE.search(low)):
            yield Delegate(self._cart_talk(ctx, None if _CART_VIEW.search(low) else m.group(1)))
            return
        if listed and (dish := picked(low, listed)):
            qty = re.search(r"\b" + _N + r"\b(?=\s+[a-z])", low)
            n = (int(qty.group(1)) if qty.group(1).isdigit() else NUMW[qty.group(1)]) if qty and qty.group(1) != "one" else 1
            add = yield CallTool("add_to_cart", {"dish_id": dish["dish_id"], "quantity": n})
            if not add.ok:
                sc["listed"] = listed
                yield self._say(ctx, f"I couldn't add that: {add.error['message']} Say \"clear my cart\" if you want to switch restaurants.")
                return
            yield Delegate(self._preview(ctx, sc))
            return
        if _LAST.search(low) or _USUAL.search(low):
            spec = parse_request(t, budget)
            past = [u for u in (ctx.profile.get("favourites") or []) + [ctx.profile.get("last_order")] if u]
            known = _HISTORY_WORDS | {w for u in past for w in u["restaurant_name"].lower().split()}
            dish_words = [w for w in spec["tokens"] if w not in known]
            if not dish_words or spec.get("restaurant"):      # "my favourite paneer tikka" is an ordinary request
                yield Delegate(self._from_history(ctx, low, spec, sc, budget))
                return
        if places and not _ORDER_VERB.search(low) and (hit := named_in(low, places)):
            yield Delegate(self._menu(ctx, hit, {}, sc))
            return
        if is_browse(low):
            yield Delegate(self._browse(ctx, t, low, sc))
            return

        # ---- 2. cancel / track
        if re.search(r"\bcancel\b", low):
            oid = st.get("last_order_id")
            if not oid:
                yield self._say(ctx, "You don't have an order to cancel yet.")
                return
            out = yield CallTool("cancel_order", {"order_id": oid, "reason": "customer asked"})
            yield self._say(ctx, f"Done \u2014 order {oid} is cancelled. You won't be charged." if out.ok else f"I couldn't cancel it: {out.error['message']}")
            return
        if re.search(r"where(?:'s| is) my (?:order|food)|track|order status|status of my order", low):
            out = yield CallTool("track_order", {"order_id": st.get("last_order_id")} if st.get("last_order_id") else {})
            if out.ok:
                o = out.data
                yield self._say(ctx, f"Order {o['order_id']} is **{o['status'].replace('_', ' ').lower()}**: {o['status_message']} About {o['eta_remaining_min']} min to go.")
            else:
                yield self._say(ctx, f"I couldn't find an order to track: {out.error['message']}")
            return

        if re.search(r"\b(preview|checkout|check out|place (?:my|the) order|ready to order)\b", low):
            vc = yield CallTool("view_cart", {})
            if vc.ok and (vc.data["items"] or ctx.state.get("in_group")):
                yield Delegate(self._preview(ctx, sc))
            else:
                yield self._say(ctx, "Your cart is empty. What would you like to order?")
            return

        # ---- 3. edits to the current cart (read from the server, the only source of truth)
        if is_edit(low):
            vc = yield CallTool("view_cart", {})
            if vc.ok and vc.data["items"]:
                yield Delegate(self._edit(ctx, t, low, vc.data, sc, budget))
                return
            if EDIT_QTY.search(low) or EDIT_SWAP.search(low) or EDIT_CHEAP.search(low):
                yield self._say(ctx, "Your cart is empty, so there is nothing to change yet. Which dish would you like?")
                return

        # ---- 4. a new order request: ask or act
        spec = parse_request(t, budget)
        if spec.get("priciest"):
            yield self._say(ctx, f"I'd rather not pick the priciest item blindly \u2014 your budget is \u20b9{budget}. Want me to find the best-rated dish within it?")
            return
        has_food = bool(spec["query"] or spec.get("cuisine") or spec.get("category") or spec.get("restaurant") or spec.get("jain_only")
                        or spec.get("veg_only") or spec.get("open_choice") or any(k in spec for k in FILTER_KEYS))
        if GROUP_WORDS.search(low) and "qty" not in spec and not spec["query"]:
            yield self._say(ctx, "Happy to! How many people should I order for?")
            return
        if not has_food:
            yield self._say(ctx, "What are you in the mood for? Give me a dish or a cuisine (biryani, dosa, pizza, Thai\u2026) and I'll find the best match.")
            return
        yield Delegate(self._order(ctx, spec, sc, budget))

    # ------------------------------------------------------------------ answering questions
    async def _cart_talk(self, ctx, remove: str | None):
        vc = yield CallTool("view_cart", {})
        items = vc.data["items"] if vc.ok else []
        if not items:
            yield self._say(ctx, "Your cart is empty. Tell me what you'd like, or ask for a menu.")
            return
        if remove is None:
            lines = [f"- {i['quantity']} \u00d7 {i['name']} \u2014 \u20b9{i['line_total_inr']}" for i in items]
            yield self._say(ctx, "\n".join([f"Your cart from **{vc.data['restaurant_name']}**:", *lines,
                                            f"Total **\u20b9{vc.data['total_inr']}**. Say \"checkout\" to order it."]))
            return
        words = [w.rstrip("s") for w in re.findall(r"[a-z]+", remove) if w not in FILLER and w not in ("one", "item")]
        gone = items[-1] if not words else next((i for i in items if any(w in i["name"].lower() for w in words)), None)
        if not gone:
            yield self._say(ctx, "That isn't in your cart. Say \"show my cart\" to see what is.")
            return
        out = yield CallTool("update_cart_item", {"dish_id": gone["dish_id"], "quantity": 0})
        if not out.ok:
            yield self._say(ctx, f"I couldn't remove it: {out.error['message']}")
            return
        left = f"Your total is now \u20b9{out.data['total_inr']}." if out.data["items"] else "Your cart is empty."
        yield self._say(ctx, f"Removed {gone['name']}. {left}")

    async def _from_history(self, ctx, low: str, spec: dict, sc: dict, budget: int):
        """"Order my last order", "my usual from Chaat Hub 1", "what did I order last time?"."""
        favourites = ctx.profile.get("favourites") or ([ctx.profile["usual"]] if ctx.profile.get("usual") else [])
        last = ctx.profile.get("last_order")
        past = [{"name": u["restaurant_name"], "order": u} for u in favourites + ([last] if last else [])]
        hit = named_in(low, past)
        source = hit["order"] if hit else (last if _LAST.search(low) and last else favourites[0] if favourites else None)
        if not hit and re.search(r"\b(from|at)\b", low):          # a restaurant they haven't ordered from
            words = [w for w in re.findall(r"[a-z0-9]+", low) if w not in _HISTORY_WORDS and w not in _BROWSE_WORDS]
            out = yield CallTool("search_restaurants", {"query": " ".join(words), "include_closed": True, "limit": 10, "dishes_per_restaurant": 1})
            if other := named_in(low, (out.data or {}).get("restaurants", [])):
                yield Delegate(self._menu(ctx, other, {}, sc, intro=f"You haven't ordered from {other['name']} yet, so here is their menu."))
                return
            yield self._say(ctx, "I couldn't find that restaurant among the ones that deliver to you. Say \"show restaurants\" to see them.")
            return
        if not source or not source.get("dishes"):
            yield self._say(ctx, "I don't see an earlier order on your account yet. What would you like to eat \u2014 a dish or a cuisine?")
            return
        items = ", ".join(f"{d['typical_quantity']} \u00d7 {d['name']}" for d in source["dishes"])
        if re.match(r"\s*(what|which|did|show|tell)\b", low):      # a question about it, not a request to order it again
            yield self._say(ctx, f"From {source['restaurant_name']}: {items}. Say \"order it again\" if you want it.")
            return
        sc["cap"] = spec.get("max_total_inr")
        yield Delegate(self._fresh_cart(ctx))
        first = True
        for d in source["dishes"]:
            out = yield CallTool("add_to_cart", {"dish_id": d["dish_id"], "quantity": spec.get("qty") or d["typical_quantity"], "replace_cart": first})
            if not out.ok:
                yield self._say(ctx, f"I couldn't re-order {d['name']}: {out.error['message']}")
                return
            first = False
        yield Delegate(self._preview(ctx, sc))

    async def _menu(self, ctx, restaurant: dict, filters: dict, sc: dict, intro: str = ""):
        m = yield CallTool("get_menu", {"restaurant_id": restaurant["restaurant_id"], "limit": 100, **filters})
        if not m.ok:
            yield self._say(ctx, f"I couldn't open that menu: {m.error['message']}")
            return
        d = m.data
        dishes = sorted(d["dishes"], key=lambda x: (-x["rating"], x["price_inr"]))
        unique = list({x["name"].split(" (")[0]: x for x in reversed(dishes)}.values())[::-1]   # one variant of each dish
        unique = tastes(unique, ctx.profile.get("memory", []), [])[:12]
        closed = "" if d["can_order"] else " (closed right now, so I can't order from it)"
        if not unique:
            yield self._say(ctx, f"Nothing on {d['name']}'s menu matches that for your profile{closed}.")
            return
        lines = [f"- {x['name']} \u2014 \u20b9{x['price_inr']}" for x in unique]
        if d["can_order"]:
            sc["listed"] = [{"dish_id": x["dish_id"], "name": x["name"]} for x in unique]
        yield self._say(ctx, "\n".join(([intro] if intro else []) + [f"**{d['name']}** (\u2605{d['rating']}){closed}:", *lines,
                                                                     "Tell me which dish to add." if d["can_order"] else ""]).strip())

    async def _browse(self, ctx, t: str, low: str, sc: dict):
        """Answer "show me the menu", "which restaurants", "what desserts do you have". Never changes the cart."""
        spec = parse_request(t, ctx.profile.get("budget_inr", 500))
        cap = spec.get("max_total_inr") or spec.get("max_price_inr")
        filters = {k: spec[k] for k in ("category", "min_spice", "max_spice") if k in spec}
        if ctx.state.get("avoid"):
            filters["exclude_allergens"] = ctx.state["avoid"]
        words = [w for w in re.findall(r"[a-z0-9]+", low) if w not in _BROWSE_WORDS]
        if words:       # is a restaurant named?
            out = yield CallTool("search_restaurants", {"query": " ".join(words), "include_closed": True, "limit": 10, "dishes_per_restaurant": 1})
            if hit := named_in(low, (out.data or {}).get("restaurants", [])):
                rest = [w for w in spec["tokens"] if w not in _BROWSE_WORDS and w not in hit["name"].lower().split()]
                margs = {**filters, **({"query": " ".join(rest)} if rest else {}), **({"max_price_inr": cap} if cap else {})}
                yield Delegate(self._menu(ctx, hit, margs, sc))
                return
        toks = [w for w in spec["tokens"] if w not in _BROWSE_WORDS]
        args = {**filters, **({"cuisine": spec["cuisine"]} if "cuisine" in spec else {}), **({"max_total_inr": cap} if cap else {})}
        places = re.search(r"\b(restaurants?|places)\b", low) or (not toks and not filters and not cap and "cuisine" not in spec)
        if toks:
            args["query"] = " ".join(toks)
        out = yield CallTool("search_restaurants", {**args, "limit": 5, "dishes_per_restaurant": 2, **({"sort_by": "rating"} if places else {})})
        res = out.data or {}
        hits = res.get("restaurants", [])
        if not hits:
            yield self._say(ctx, self._explain_empty(ctx, res, {**spec, "tokens": toks, "query": " ".join(toks) or None}))
            return
        if places:
            sc["places"] = [{"restaurant_id": h["restaurant_id"], "name": h["name"]} for h in hits]
            lines = [f"- **{h['name']}** (\u2605{h['rating']}, about {h['eta_min']} min): "
                     + ", ".join(f"{x['name']} \u20b9{x['price_inr']}" for x in h["matching_dishes"]) for h in hits]
            yield self._say(ctx, "\n".join(["Some places that deliver to you:", *lines, "Whose menu would you like to see?"]))
            return
        found = [(x, h) for h in hits for x in h["matching_dishes"]][:8]
        sc["listed"] = [{"dish_id": x["dish_id"], "name": x["name"]} for x, _ in found]
        lines = [f"- {x['name']} \u2014 \u20b9{x['price_inr']}, {h['name']} (about {x['eta_min']} min)" for x, h in found]
        yield self._say(ctx, "\n".join(["Here is what I found:", *lines, "Which one should I add?"]))

    # ------------------------------------------------------------------ helpers
    async def _fresh_cart(self, ctx):
        """A new order replaces what an earlier, declined one left in the cart, unless they say "too" / "also"."""
        if re.search(r"\b(too|also|as well)\b|^\s*and\b", ctx.user_text.lower()):
            return
        if ctx.state.get("cart_items") and not ctx.state.get("in_group"):          # the runtime reads the cart at the start of every turn
            yield CallTool("clear_cart", {})

    async def _preview(self, ctx, sc):
        out = yield CallTool("preview_order", {"budget_inr": sc["cap"]} if sc.get("cap") else {})
        if not out.ok:
            yield self._say(ctx, f"I couldn't prepare the order: {out.error['message']}")
            return
        yield self._say(ctx, preview_text(out.data))

    def _explain_empty(self, ctx, res: dict, spec: dict) -> str:
        blocked = res.get("blocked_examples") or []
        toks = spec.get("tokens") or []
        named = next((b for b in blocked if toks and all(t.rstrip("s") in b["name"].lower() for t in toks)), None)
        if named or (blocked and not any(k in spec for k in FILTER_KEYS)):
            b = named or blocked[0]
            return f"I can't add **{b['name']}**: {b['reasons'][0]}. That's a safety rule I won't override. Want me to look for something similar that's safe for you?"
        bits = [f"under \u20b9{spec['max_total_inr']} all-in" if "max_total_inr" in spec else "",
                f"under \u20b9{spec['max_price_inr']}" if "max_price_inr" in spec else "", f"within {spec['max_eta_min']} min" if "max_eta_min" in spec else "",
                f"rated {spec['min_rating']}+" if "min_rating" in spec else ""]
        bits = [b for b in bits if b]
        what = spec.get("query") or (spec.get("cuisine") and f"{spec['cuisine']} food")
        if what and not bits:
            return f"I couldn't find {what} from any open restaurant in {ctx.profile.get('city')}. Want me to suggest something similar?"
        return (f"I couldn't find anything {' and '.join(bits)} that matches." if bits else "I couldn't find a match for that.") + " Want me to loosen one of the filters?"

    async def _order(self, ctx, spec: dict, sc: dict, budget: int):
        qty = spec.get("qty", 1)
        sc["cap"] = spec.get("max_total_inr")
        filters = {k: spec[k] for k in ("cuisine", "category", "max_price_inr", "max_eta_min", "min_rating", "min_spice", "max_spice") if k in spec}
        for flag in ("veg_only", "jain_only"):
            if spec.get(flag):
                filters[flag] = True
        if spec.get("open_choice") and "max_price_inr" not in filters and "max_total_inr" not in spec and qty == 1:
            filters["max_price_inr"] = max(150, int(budget * 0.6))      # "surprise me" must not pick a platter that eats the whole budget
        if ctx.state.get("avoid"):
            filters["exclude_allergens"] = ctx.state["avoid"]
        dish = None
        if spec.get("restaurant"):
            out = yield CallTool("search_restaurants", {"query": spec["restaurant"], "include_closed": True, "limit": 10, "dishes_per_restaurant": 1})
            hits = [h for h in (out.data or {}).get("restaurants", []) if h["name"].lower() == spec["restaurant"].lower()
                    and (not spec.get("locality") or h["locality"].lower() == spec["locality"].lower())]
            if not hits:
                yield self._say(ctx, f"I couldn't find {spec['restaurant']} for delivery to your area. Want me to search by dish instead?")
                return
            h = hits[0]
            if not h["is_open"]:
                yield self._say(ctx, f"{h['name']} is closed right now, so I can't order from there. Want me to find a similar open place?")
                return
            margs = {"restaurant_id": h["restaurant_id"], "limit": 100,
                     **{k: v for k, v in filters.items() if k in ("max_price_inr", "min_spice", "max_spice", "category", "exclude_allergens")}}
            if spec["query"] and not spec.get("open_choice"):
                margs["query"] = spec["query"]
            m = yield CallTool("get_menu", margs)
            cap = spec.get("max_total_inr")
            ds = [d for d in (m.data or {}).get("dishes", []) if not cap or d["total_with_fees_inr"] <= cap]
            if not ds:
                msg = self._explain_empty(ctx, {"hidden_by_profile": len((m.data or {}).get("not_available_for_you", [])),
                                                "blocked_examples": [{"name": b["name"], "reasons": b["reasons"]} for b in (m.data or {}).get("not_available_for_you", [])[:1]]}, spec)
                yield self._say(ctx, msg)
                return
            dish = pick_dish(tastes(sorted(ds, key=lambda d: (-d["rating"], d["price_inr"])), ctx.profile.get("memory", []), spec["tokens"]), spec["query"])
        else:
            args = {**filters, "limit": 5, "dishes_per_restaurant": 8}
            if "max_total_inr" in spec:
                args["max_total_inr"], args["quantity"] = spec["max_total_inr"], qty
            if spec["query"]:
                args["query"] = spec["query"]
            out = yield CallTool("search_restaurants", args)
            res = out.data or {}
            if not res.get("restaurants"):
                yield self._say(ctx, self._explain_empty(ctx, res, spec))
                return
            notes = ctx.profile.get("memory", [])
            pool = [d for r in res["restaurants"] for d in r["matching_dishes"]] if notes and not spec["query"] else res["restaurants"][0]["matching_dishes"]
            dish = pick_dish(tastes(pool, notes, spec["tokens"]), spec["query"])
            toks = spec["tokens"]
            covers = lambda name: all((t[:-1] if t.endswith("s") and len(t) > 3 else t) in name.lower() for t in toks)  # noqa: E731
            if toks and not any(covers(d["name"]) for r in res["restaurants"] for d in r["matching_dishes"]):
                blocked = next((b for b in res.get("blocked_examples", []) if covers(b["name"])), None)   # the dish asked for exists but is off-limits
                sc["offer"] = {"dish_id": dish["dish_id"], "qty": qty}
                if blocked:
                    yield self._say(ctx, f"I can't add **{blocked['name']}**: {blocked['reasons'][0]}. That's a safety rule I won't override. "
                                         f"The closest match I found is {dish['name']} \u2014 want that instead?")
                else:
                    yield self._say(ctx, f"I couldn't find exactly '{spec['query']}'. The closest is {dish['name']} \u2014 want that instead?")
                return
        yield Delegate(self._fresh_cart(ctx))
        add = yield CallTool("add_to_cart", {"dish_id": dish["dish_id"], "quantity": qty, "replace_cart": True})
        if not add.ok:
            yield self._say(ctx, f"I couldn't add that: {add.error['message']}")
            return
        yield Delegate(self._preview(ctx, sc))

    async def _edit(self, ctx, t: str, low: str, cart: dict, sc: dict, budget: int):
        """Yields actions if `low` is an edit of the current cart; yields nothing otherwise."""
        items, rid = cart["items"], cart["restaurant_id"]
        last = items[-1]
        m = EDIT_QTY.search(low)
        if m:
            v = m.group(1) or m.group(2)
            n = int(v) if v.isdigit() else NUMW[v]
            out = yield CallTool("update_cart_item", {"dish_id": last["dish_id"], "quantity": n})
            if not out.ok:
                yield self._say(ctx, f"I couldn't change that: {out.error['message']}")
                return
            yield Delegate(self._preview(ctx, sc))
            return
        less_spicy = EDIT_SWAP.search(low)
        cheaper = EDIT_CHEAP.search(low)
        if less_spicy or cheaper:
            menu = yield CallTool("get_menu", {"restaurant_id": rid, "limit": 100})
            dishes = (menu.data or {}).get("dishes", [])
            cur = next((d for d in dishes if d["dish_id"] == last["dish_id"]), None)
            cat = cur["category"] if cur else None
            cands = [d for d in dishes if d["dish_id"] != last["dish_id"] and (not cat or d["category"] == cat)]
            if less_spicy:
                cands = [d for d in cands if d["spice_level"] < last["spice_level"]]
            if cheaper:
                cands = [d for d in cands if d["price_inr"] < last["unit_price_inr"]]
            if not cands:
                yield self._say(ctx, "I couldn't find a better match at the same restaurant. Want me to look at other restaurants?")
                return
            new = sorted(cands, key=lambda d: (-d["rating"], d["price_inr"]))[0]
            yield CallTool("update_cart_item", {"dish_id": last["dish_id"], "quantity": 0})
            out = yield CallTool("add_to_cart", {"dish_id": new["dish_id"], "quantity": last["quantity"]})
            if not out.ok:
                yield self._say(ctx, f"I couldn't swap it: {out.error['message']}")
                return
            yield Delegate(self._preview(ctx, sc))
            return
        m = EDIT_REMOVE.search(low)
        if m:
            gone = next((i for i in items if m.group(1).split()[0] in i["name"].lower()), None)
            want = parse_request(m.group(2), budget)["query"] or m.group(2)
            menu = yield CallTool("get_menu", {"restaurant_id": rid, "query": want, "limit": 20})
            ds = (menu.data or {}).get("dishes", [])
            if not gone or not ds:
                yield self._say(ctx, "I couldn't find that at the same restaurant. Want me to search elsewhere?")
                return
            yield CallTool("update_cart_item", {"dish_id": gone["dish_id"], "quantity": 0})
            new = sorted(ds, key=lambda d: (-d["rating"], d["price_inr"]))[0]
            out = yield CallTool("add_to_cart", {"dish_id": new["dish_id"], "quantity": gone["quantity"]})
            if not out.ok:
                yield self._say(ctx, f"I couldn't swap it: {out.error['message']}")
                return
            yield Delegate(self._preview(ctx, sc))
            return
        m = EDIT_ADD.match(low)
        if m:
            qty = re.match(_N + r"\s", m.group(1))
            n = (int(qty.group(1)) if qty.group(1).isdigit() else NUMW[qty.group(1)]) if qty else 1
            want = parse_request(m.group(1), budget)["query"] or m.group(1)
            menu = yield CallTool("get_menu", {"restaurant_id": rid, "query": want, "limit": 20})
            ds = (menu.data or {}).get("dishes", [])
            if not ds:
                sc["search_next"] = want
                yield self._say(ctx, f"I couldn't find '{want}' at {cart.get('restaurant_name', 'this restaurant')}. Want me to check another place?")
                return
            new = sorted(ds, key=lambda d: (-d["rating"], d["price_inr"]))[0]
            out = yield CallTool("add_to_cart", {"dish_id": new["dish_id"], "quantity": n})
            if not out.ok:
                yield self._say(ctx, f"I couldn't add that: {out.error['message']}")
                return
            yield Delegate(self._preview(ctx, sc))
