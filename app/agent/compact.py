"""What the model sees of the tools: the same MCP tools, described briefly, with results cut to what a choice needs.

Free LLM tiers are tight (Groq: ~8,000 tokens a minute for gpt-oss), and an agent re-sends everything on every step.
Full JSON results and schemas would hit the limit in the middle of one order. Nothing here changes what the server
enforces: the MCP tools, their schemas and their results are untouched for every other client.
"""
from __future__ import annotations

# tools Genie's model never gets: the runtime does these itself (it places orders only after the human's yes)
HIDDEN_TOOLS = {"place_order", "get_profile", "view_cart"}

_DESCRIPTIONS = {
    "search_restaurants": "Search dishes in the user's city, already filtered to their diet/allergens. query = dish or restaurant words only.",
    "get_menu": "Menu of one restaurant (only what this user may eat).",
    "add_to_cart": "Add a dish to the cart (adds to any quantity already there). One restaurant per cart.",
    "update_cart_item": "Set the quantity of a dish in the cart; 0 removes it.",
    "clear_cart": "Empty the cart, only when the user asks.",
    "preview_order": "Price the cart. The app then shows it to the user and asks them to confirm; stop after this.",
    "track_order": "Order status (latest order if no id).",
    "cancel_order": "Cancel an order, only when the user asks.",
}
_PARAMS = {   # tool -> parameters kept, with an optional hint
    "search_restaurants": {"query": "", "cuisine": "", "veg_only": "", "jain_only": "", "max_total_inr": "whole bill incl. fees",
                           "max_price_inr": "per dish, only if user says per dish", "quantity": "portions wanted", "max_eta_min": "",
                           "min_rating": "", "min_spice": "0-5", "max_spice": "0-5", "sort_by": "",
                           "category": "dessert|snack|breakfast|rice|biryani|curry|noodles|salad|meal",
                           "exclude_allergens": "allergens the user mentioned", "include_closed": "to check a named restaurant"},
    "get_menu": {"restaurant_id": "", "query": "", "category": "", "max_price_inr": "", "max_spice": "0-5", "exclude_allergens": ""},
    "add_to_cart": {"dish_id": "", "quantity": "", "replace_cart": "true only if the user agreed to drop the other restaurant's cart"},
    "update_cart_item": {"dish_id": "", "quantity": ""},
    "clear_cart": {},
    "preview_order": {"budget_inr": "the user's stated cap for this order"},
    "track_order": {"order_id": ""},
    "cancel_order": {"order_id": ""},
}


def llm_tools(openai_tools: list[dict]) -> list[dict]:
    out = []
    for t in openai_tools:
        name = t["function"]["name"]
        if name in HIDDEN_TOOLS:
            continue
        params = t["function"].get("parameters", {})
        keep = _PARAMS.get(name)
        if keep is None:
            out.append(t)
            continue
        props = {}
        for p, schema in params.get("properties", {}).items():
            if p in keep:
                slim = {k: v for k, v in schema.items() if k in ("type", "enum", "items")}
                if keep[p]:
                    slim["description"] = keep[p]
                props[p] = slim
        schema = {"type": "object", "properties": props}
        if required := [r for r in params.get("required", []) if r in props]:
            schema["required"] = required
        out.append({"type": "function", "function": {"name": name, "description": _DESCRIPTIONS[name], "parameters": schema}})
    return out


# ------------------------------------------------------------------ results
def _dish(d: dict) -> str:
    diet = "" if d.get("diet") == "veg" else f" {d.get('diet')}"
    bill = f" (₹{d['total_with_fees_inr']} total)" if d["total_with_fees_inr"] != d["price_inr"] else ""
    return f"{d['dish_id']} {d['name']} ₹{d['price_inr']}{bill} spice{d['spice_level']} {d['eta_min']}min{diet}"


def _cart(d: dict) -> dict:
    return {"restaurant_id": d.get("restaurant_id"), "restaurant": d.get("restaurant_name"),
            "items": [f"{i['dish_id']} {i['quantity']}x {i['name']} ₹{i['unit_price_inr']} spice{i['spice_level']}" for i in d.get("items", [])],
            "total_inr": d.get("total_inr"), "eta_min": d.get("eta_min"), "warnings": d.get("warnings") or []}


def compact(name: str, d: dict) -> dict:
    if name == "search_restaurants":
        out = {"restaurants": [{"restaurant_id": r["restaurant_id"], "name": r["name"], "open": r["is_open"], "rating": r["rating"],
                                "dishes": [_dish(x) for x in r["matching_dishes"]]} for r in d.get("restaurants", [])]}
        if d.get("hidden_by_profile"):
            out["hidden_by_profile"] = d["hidden_by_profile"]
            out["blocked"] = [f"{b['name']}: {b['reasons'][0]}" for b in d.get("blocked_examples", [])[:3]]
        if d.get("notes"):
            out["notes"] = d["notes"]
        return out
    if name == "get_menu":
        out = {"restaurant_id": d["restaurant_id"], "name": d["name"], "can_order": d["can_order"], "dishes": [_dish(x) for x in d.get("dishes", [])[:30]]}
        if d.get("not_available_for_you"):
            out["not_available"] = [f"{b['name']}: {b['reasons'][0]}" for b in d["not_available_for_you"][:3]]
        return out
    if name in ("add_to_cart", "update_cart_item", "clear_cart", "view_cart"):
        return _cart(d)
    if name == "preview_order":
        return {"total_inr": d["total_inr"], "eta_min": d["eta_min"], "within_budget": d["within_budget"],
                "needs_second_confirmation": d["acknowledgement_required"]}
    if name in ("place_order", "track_order"):
        out = {k: d.get(k) for k in ("order_id", "status", "restaurant_name", "total_inr", "eta_remaining_min", "cancellable")}
        out["items"] = [f"{i['dish_id']} {i['quantity']}x {i['name']}" for i in d.get("items", [])]
        return out
    return d
