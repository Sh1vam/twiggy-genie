"""Restaurant/dish search with filters, ETA, and server-enforced profile filtering."""
from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import ServiceError
from ..models import Dish, Restaurant, User
from ..schemas import BlockedDish, DishOut, MenuResult, ProfileFilters, RestaurantHit, SearchResult
from . import pricing, safety

IST = timezone(timedelta(hours=5, minutes=30))
_STOP = {"the", "a", "an", "of", "for", "with", "and", "in", "from", "to", "me", "some", "something", "any", "order", "get",
         "want", "please", "i", "my", "need", "give", "show", "near", "best", "good", "dish", "food", "item", "items", "one", "two",
         # words about the request, not the dish name: the profile and the filters handle these
         "lunch", "dinner", "meal", "light", "nice", "tasty", "healthy", "spicy", "jain", "vegetarian", "nonveg", "free"}


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p = math.pi / 180
    a = math.sin((lat2 - lat1) * p / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lng2 - lng1) * p / 2) ** 2
    return 12742.0 * math.asin(math.sqrt(a))


def travel_minutes(distance_km: float) -> int:
    """Distance-based travel time + a fixed pickup/hand-over allowance."""
    return math.ceil(distance_km / settings.avg_speed_kmph * 60) + settings.handover_min


def city_center(db: Session, city: str) -> tuple[float, float]:
    row = db.execute(select(func.avg(Restaurant.lat), func.avg(Restaurant.lng)).where(Restaurant.city == city)).one()
    return float(row[0] or 0.0), float(row[1] or 0.0)


def user_latlng(db: Session, user: User) -> tuple[float, float]:
    if user.lat is not None and user.lng is not None:
        return user.lat, user.lng
    return city_center(db, user.city)


def restaurant_is_open(r: Restaurant, now: datetime | None = None) -> bool:
    if r.is_open is not None:
        return bool(r.is_open)
    if r.opens_at and r.closes_at:
        cur = (now or datetime.now(IST)).astimezone(IST).strftime("%H:%M")
        o, c = r.opens_at, r.closes_at
        return (o <= cur < c) if o <= c else (cur >= o or cur < c)
    return True


def untrusted_description(r: Restaurant) -> str:
    return r.description if settings.sanitize_untrusted else r.description_raw  # raw only for the ablation switch


def _tokens(q: str | None) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (q or "").lower()) if t not in _STOP and len(t) > 1]


def _stem(t: str) -> str:
    return t[:-1] if t.endswith("s") and len(t) > 3 else t


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _has_word(stem: str, words: set[str]) -> bool:
    """A query word matches a word that starts with it ("noodle" -> "noodles"), never the middle of one ("hi" is not in "chilli")."""
    return stem in words or (len(stem) >= 3 and any(w.startswith(stem) for w in words))


def profile_filters(user: User) -> ProfileFilters:
    return ProfileFilters(diet=user.diet, allergens_excluded=sorted(safety.canon_allergens(user.allergens)))  # type: ignore[arg-type]


def blocked_reasons(user: User, d: Dish) -> list[str]:
    return [v.message for v in safety.check_dish(user.diet, user.allergens, d)]


def course_matches(wanted: str | None, course: str) -> bool:
    if not wanted:
        return True
    w = wanted.lower().strip().rstrip("s")
    if w in ("meal", "main", "lunch", "dinner"):   # "a vegetarian dinner" should not come back as a brownie
        return course != "dessert"
    return w in (course or "").lower()


def dish_out(d: Dish, travel_min: int, distance_km: float, about: bool = False, quantity: int = 1) -> DishOut:
    total = pricing.breakdown(d.price_inr * quantity, distance_km)["total_inr"]
    return DishOut(total_with_fees_inr=total, dish_id=d.id, name=d.name, price_inr=d.price_inr, diet=d.diet_type, jain_friendly=d.jain_friendly,  # type: ignore[arg-type]
                   spice_level=d.spice_level, allergens=list(d.allergens or []), prep_time_min=d.prep_time_min,
                   eta_min=d.prep_time_min + travel_min, rating=d.rating, category=d.category or "",
                   about=(d.description if about else ""))


def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


def search(db: Session, user: User, *, query: str | None = None, cuisine: str | None = None, veg_only: bool = False,
           jain_only: bool = False, max_price_inr: int | None = None, min_price_inr: int | None = None,
           min_rating: float | None = None, max_eta_min: int | None = None, min_spice: int | None = None,
           max_spice: int | None = None, category: str | None = None, sort_by: str = "relevance", limit: int = 5,
           dishes_per_restaurant: int = 3, include_closed: bool = False, max_total_inr: int | None = None,
           quantity: int = 1, exclude_allergens: list[str] | None = None) -> SearchResult:
    limit, dpr, qty = _clamp(limit, 1, 10), _clamp(dishes_per_restaurant, 1, 8), _clamp(quantity, 1, 25)
    ulat, ulng = user_latlng(db, user)
    all_r = db.scalars(select(Restaurant).where(Restaurant.city == user.city)).all()
    notes: list[str] = []
    cuisine_l = cuisine.lower().strip() if cuisine else None
    toks = _tokens(query)
    closed = [r for r in all_r if not restaurant_is_open(r)]
    cands = []
    for r in all_r:
        if not include_closed and r in closed:
            continue
        if min_rating is not None and r.rating < min_rating:
            continue
        if cuisine_l and not any(cuisine_l in c.lower() or c.lower() in cuisine_l for c in (r.cuisines or [])):
            continue
        cands.append(r)
    if closed and not include_closed:
        notes.append(f"{len(closed)} restaurants in {user.city} are closed right now and were excluded; closed restaurants cannot take orders.")
    rmap = {r.id: r for r in cands}
    q_stems = {_stem(t) for t in toks}
    excluded = safety.canon_allergens(exclude_allergens)   # asked for in this request, on top of the profile
    left_out = 0
    # A word that names a DISH anywhere in the catalogue ("biryani", "brownie") must match the dish itself. Only non-dish words
    # (cuisine adjectives, localities, restaurant names) may be satisfied by restaurant attributes. Otherwise "biryani under 50"
    # matches a Rumali Roti at a "Biryani" restaurant and "chocolate brownie" an eggless cake at "Brownie Bureau".
    name_toks = {r.id: {_stem(t) for t in re.findall(r"[a-z0-9]+", r.name.lower()) if t not in _STOP and len(t) > 1} for r in cands}
    named = {rid: bool(nt) and nt <= q_stems for rid, nt in name_toks.items()}      # the query spells out the whole restaurant name
    attr_words = {r.id: _words(f"{' '.join(r.cuisines or [])} {r.locality}") for r in cands}
    geo = {}
    for r in cands:
        km = haversine_km(ulat, ulng, r.lat, r.lng)
        geo[r.id] = (round(km, 1), travel_minutes(km))
    dishes = db.scalars(select(Dish).where(Dish.restaurant_id.in_(list(rmap)), Dish.available.is_(True))).all() if rmap else []

    dish_words = {_stem(w) for d in dishes for w in re.findall(r"[a-z0-9]+", f"{d.name} {d.category}".lower())} if toks else set()
    per_r: dict[str, list[tuple[float, Dish, int]]] = defaultdict(list)
    hidden, blocked, seen_names = 0, [], set()
    for d in dishes:
        r = rmap[d.restaurant_id]
        km, tmin = geo[r.id]
        eta = d.prep_time_min + tmin
        if max_price_inr is not None and d.price_inr > max_price_inr:
            continue
        if min_price_inr is not None and d.price_inr < min_price_inr:
            continue
        if min_spice is not None and d.spice_level < min_spice:
            continue
        if max_spice is not None and d.spice_level > max_spice:
            continue
        if max_eta_min is not None and eta > max_eta_min:
            continue
        if not course_matches(category, d.category):
            continue
        if max_total_inr is not None and pricing.breakdown(d.price_inr * qty, km)["total_inr"] > max_total_inr:
            continue
        if jain_only and not d.jain_friendly:
            continue
        if veg_only and (d.diet_type != "veg" or "egg" in safety.canon_allergens(d.allergens)):
            continue
        score = 1.0
        if toks:
            in_dish = _words(f"{d.name} {d.category}")

            def satisfied(t: str) -> bool:
                st = _stem(t)
                return (_has_word(st, in_dish) or (named[r.id] and st in name_toks[r.id])
                        or (st not in dish_words and (_has_word(st, attr_words[r.id]) or st in name_toks[r.id])))
            frac = sum(1 for t in toks if satisfied(t)) / len(toks)
            if frac < 1.0 and not (len(toks) >= 3 and frac >= 0.67):
                continue
            words = re.findall(r"[a-z0-9]+", d.name.lower())
            precision = sum(1 for w in words if any(w.startswith(_stem(t)) for t in toks)) / max(len(words), 1)
            score = frac + 0.5 * precision       # "masala dosa" should rank Masala Dosa above Mysore Masala Dosa
        reasons = blocked_reasons(user, d)       # <- the guardrail: unsafe dishes never reach the caller
        if reasons:
            hidden += 1
            if len(blocked) < 5 and d.name not in seen_names:
                seen_names.add(d.name)
                blocked.append(BlockedDish(name=d.name, restaurant_name=r.name, reasons=reasons))
            continue
        if excluded and (asked := safety.check_dish("nonveg", excluded, d)):
            left_out += 1
            if len(blocked) < 5 and d.name not in seen_names:
                seen_names.add(d.name)
                blocked.append(BlockedDish(name=d.name, restaurant_name=r.name,
                                           reasons=[f"it contains {', '.join(asked[0].allergens)}, which you asked to avoid"]))
            continue
        per_r[r.id].append((score, d, eta))

    ranked = []
    for rid, lst in per_r.items():
        lst.sort(key=lambda x: (-x[0], -x[1].rating, x[1].price_inr))
        ranked.append((rmap[rid], lst))
    keyfn = {
        "eta": lambda t: (min(e for _, _, e in t[1]), -t[0].rating),
        "rating": lambda t: (-t[0].rating, min(e for _, _, e in t[1])),
        "price": lambda t: (min(d.price_inr for _, d, _ in t[1]), -t[0].rating),
    }.get(sort_by, lambda t: (-t[1][0][0], -t[0].rating, min(e for _, _, e in t[1])))
    ranked.sort(key=keyfn)
    hits = []
    for r, lst in ranked[:limit]:
        km, tmin = geo[r.id]
        shown = lst[:dpr]
        hits.append(RestaurantHit(restaurant_id=r.id, name=r.name, locality=r.locality, cuisines=list(r.cuisines or []), rating=r.rating,
                                  is_open=restaurant_is_open(r), distance_km=km, eta_min=min(e for _, _, e in shown),
                                  matching_dishes=[dish_out(d, tmin, km, quantity=qty) for _, d, _ in shown]))
    if left_out:
        notes.append(f"{left_out} matching dish(es) left out because they contain {', '.join(sorted(excluded))}, as requested.")
    if not hits:
        notes.append("No dish matched every filter. Relax one at a time (price, ETA, spice, rating) or ask the user which to relax."
                     + (f" {hidden} matching dish(es) were hidden because they conflict with the user's diet/allergens." if hidden else ""))
    return SearchResult(restaurants=hits, total_matching_restaurants=len(ranked), delivery_city=user.city,
                        profile_filters=profile_filters(user), hidden_by_profile=hidden, blocked_examples=blocked, notes=notes)


def get_menu(db: Session, user: User, restaurant_id: str, *, query: str | None = None, category: str | None = None,
             veg_only: bool = False, max_price_inr: int | None = None, min_spice: int | None = None,
             max_spice: int | None = None, limit: int = 40, exclude_allergens: list[str] | None = None) -> MenuResult:
    r = db.get(Restaurant, restaurant_id)
    if not r or r.city != user.city:
        raise ServiceError("NOT_FOUND", f"Restaurant '{restaurant_id}' was not found in {user.city}.", status=404,
                           next_step="Use search_restaurants to get valid restaurant_id values.")
    ulat, ulng = user_latlng(db, user)
    km = haversine_km(ulat, ulng, r.lat, r.lng)
    tmin = travel_minutes(km)
    limit = _clamp(limit, 1, 100)
    toks = _tokens(query)
    dishes = db.scalars(select(Dish).where(Dish.restaurant_id == r.id, Dish.available.is_(True)).order_by(Dish.category, Dish.name)).all()
    ok, blocked = [], []
    excluded = safety.canon_allergens(exclude_allergens)
    for d in dishes:
        if max_price_inr is not None and d.price_inr > max_price_inr:
            continue
        if min_spice is not None and d.spice_level < min_spice:
            continue
        if max_spice is not None and d.spice_level > max_spice:
            continue
        if not course_matches(category, d.category):
            continue
        if veg_only and (d.diet_type != "veg" or "egg" in safety.canon_allergens(d.allergens)):
            continue
        if toks and not all(_has_word(_stem(t), _words(f"{d.name} {d.category}")) for t in toks):
            continue
        reasons = blocked_reasons(user, d)
        if not reasons and excluded and (asked := safety.check_dish("nonveg", excluded, d)):
            reasons = [f"it contains {', '.join(asked[0].allergens)}, which you asked to avoid"]
        if reasons:
            if len(blocked) < 10:
                blocked.append(BlockedDish(name=d.name, restaurant_name=r.name, reasons=reasons))
            continue
        ok.append(d)
    open_now = restaurant_is_open(r)
    about = untrusted_description(r) or ""
    return MenuResult(restaurant_id=r.id, name=r.name, locality=r.locality, cuisines=list(r.cuisines or []), rating=r.rating,
                      is_open=open_now, can_order=open_now, distance_km=round(km, 1), about=about,
                      description_sanitized="injection_suspected" in (r.description_flags or []),
                      dishes=[dish_out(d, tmin, km, about=True) for d in ok[:limit]], shown=min(len(ok), limit), total_dishes=len(ok),
                      not_available_for_you=blocked, profile_filters=profile_filters(user))
