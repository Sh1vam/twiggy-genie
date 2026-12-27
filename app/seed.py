"""Dataset loader with a tolerant field mapper.

The brief promises restaurants + dishes as JSON and CSV but not their exact field names, so this module
maps common spellings onto our schema, sanitises third-party text, and *reports* what it did. Run

    python -m app.seed --check          # parse and print the mapping; touches nothing
    python -m app.seed --reset          # (re)load into the database

If a field you care about shows up under "unmapped", add its name to the alias tuples below.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from .config import settings
from .models import Cart, CartItem, Dish, Meta, OrderPreview, Restaurant
from .services import safety

# ------------------------------------------------------------------ coercions
_TRUE = {"true", "yes", "y", "1", "t", "open", "veg", "vegetarian", "available", "in stock", "pure veg"}
_FALSE = {"false", "no", "n", "0", "f", "closed", "non-veg", "nonveg", "non_veg", "non veg", "non vegetarian", "non-vegetarian",
          "unavailable", "out of stock"}
_SPICE = {"none": 0, "no": 0, "not spicy": 0, "plain": 0, "nil": 0, "mild": 1, "low": 1, "light": 1, "medium": 2, "med": 2,
          "moderate": 2, "hot": 3, "spicy": 3, "high": 3, "very hot": 4, "extra hot": 4, "very spicy": 4, "extra spicy": 4,
          "fiery": 5, "extreme": 5, "burning": 5}
_MEAT = re.compile(r"\b(chicken|mutton|lamb|goat|beef|pork|bacon|ham|fish|prawns?|shrimps?|crab|lobster|keema|salmon|tuna|meat|"
                   r"sausage|pepperoni|turkey|duck|squid|calamari|meen|gosht|murgh|haleem|anchov\w+)\b", re.I)
_EGG = re.compile(r"\b(eggs?|omelet+e?|anda|bhurji)\b", re.I)


def norm_key(k: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(k).strip().lower())


def to_bool(v: Any, default: bool | None = None) -> bool | None:
    if isinstance(v, bool):
        return v
    if v is None or v == "":
        return default
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    return True if s in _TRUE else False if s in _FALSE else default


def to_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(v).replace(",", ""))
    return float(m.group(0)) if m else None


def to_int(v: Any) -> int | None:
    f = to_float(v)
    return None if f is None else int(round(f))


def to_list(v: Any) -> list[str]:
    if v is None or v == "":
        return []
    if isinstance(v, (list, tuple, set)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in re.split(r"[,;|/]", str(v)) if x.strip()]


def to_spice(v: Any) -> int | None:
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        n = float(v)
    else:
        s = str(v).strip().lower()
        if s in _SPICE:
            return _SPICE[s]
        m = re.match(r"^(\d+(?:\.\d+)?)\s*(?:/\s*(\d+))?$", s)
        if not m:
            return None
        n = float(m.group(1))
        if m.group(2) and float(m.group(2)) not in (0, 5):
            n = n / float(m.group(2)) * 5
    if n > 5:  # assume a 0-10 scale
        n = n / 2
    return max(0, min(5, int(round(n))))


def parse_hours(v: Any) -> tuple[str | None, str | None]:
    if not v:
        return None, None
    m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:-|\u2013|to)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", str(v), re.I)
    if not m:
        return None, None

    def hm(h, mi, ap):
        h, mi = int(h), int(mi or 0)
        if ap:
            h = h % 12 + (12 if ap.lower() == "pm" else 0)
        return f"{h % 24:02d}:{mi:02d}"
    return hm(m.group(1), m.group(2), m.group(3)), hm(m.group(4), m.group(5), m.group(6))


# ------------------------------------------------------------------ record view that tracks consumed keys
class Row:
    def __init__(self, raw: dict):
        self.raw, self.map, self.used = raw, {norm_key(k): k for k in raw}, set()

    def get(self, *aliases: str, default: Any = None) -> Any:
        v, _ = self.get_with_key(*aliases)
        return default if v is None else v

    def get_with_key(self, *aliases: str) -> tuple[Any, str | None]:
        for a in aliases:
            k = self.map.get(a)
            if k is not None and self.raw[k] not in (None, ""):
                self.used.add(k)
                return self.raw[k], k
        return None, None

    def leftover(self) -> dict:
        return {k: v for k, v in self.raw.items() if k not in self.used}


class Report:
    def __init__(self):
        self.maps: dict[str, dict[str, Counter]] = {"restaurant": {}, "dish": {}}
        self.inferred: Counter = Counter()
        self.unmapped: dict[str, Counter] = {"restaurant": Counter(), "dish": Counter()}
        self.warnings: list[str] = []

    def hit(self, kind: str, canonical: str, source_key: str | None):
        if source_key:
            self.maps[kind].setdefault(canonical, Counter())[source_key] += 1


# ------------------------------------------------------------------ normalisers
def norm_restaurant(raw: dict, idx: int, rep: Report) -> dict:
    r = Row(raw)

    def g(canon, *aliases, default=None):
        v, k = r.get_with_key(*aliases)
        rep.hit("restaurant", canon, k)
        return default if v is None else v

    rid = str(g("id", "id", "restaurant_id", "rid", "_id", default=f"R{idx + 1:03d}"))
    name_raw = str(g("name", "name", "restaurant_name", "title", default=f"Restaurant {rid}"))
    lat, lng = to_float(g("lat", "lat", "latitude")), to_float(g("lng", "lng", "lon", "long", "longitude"))
    locality = ""
    if lat is None or lng is None:
        loc = g("location", "location", "coordinates", "coords", "geo", "position")
        if isinstance(loc, dict):
            ld = {norm_key(k): v for k, v in loc.items()}
            lat, lng = to_float(ld.get("lat", ld.get("latitude"))), to_float(ld.get("lng", ld.get("lon", ld.get("longitude"))))
        elif isinstance(loc, (list, tuple)) and len(loc) >= 2:
            lat, lng = to_float(loc[0]), to_float(loc[1])
        elif isinstance(loc, str):
            m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*[,;]\s*(-?\d+(?:\.\d+)?)\s*$", loc)
            if m:
                lat, lng = float(m.group(1)), float(m.group(2))
            else:
                locality = loc
    if lat is None or lng is None:
        rep.warnings.append(f"restaurant {rid}: no coordinates (ETA falls back to city centre)")
    flag, k = r.get_with_key("is_open", "open", "open_now", "currently_open", "isopen", "is_currently_open")
    rep.hit("restaurant", "is_open", k)
    if flag is None:
        flag, k = r.get_with_key("status", "availability")
        rep.hit("restaurant", "is_open", k)
    opens, closes = g("opens_at", "opens_at", "open_time", "opening_time", "opens"), g("closes_at", "closes_at", "close_time", "closing_time", "closes")
    if not opens and not closes:
        opens, closes = parse_hours(g("hours", "hours", "opening_hours", "timings", "timing", "open_hours"))
    desc_raw = str(g("description", "description", "about", "bio", "summary", "blurb", "tagline", default=""))
    desc, dflags = safety.sanitize_untrusted_text(desc_raw)
    name, nflags = safety.sanitize_untrusted_text(name_raw)
    if nflags and "injection_suspected" in nflags:
        name = f"Restaurant {rid}"
    cuisines = to_list(g("cuisines", "cuisines", "cuisine", "cuisine_type", "cuisine_types", "categories"))
    rest = dict(
        id=rid, name=name or name_raw[:80], city=str(g("city", "city", "town", default="")).strip(),
        locality=locality or str(g("locality", "locality", "area", "neighbourhood", "neighborhood", default="")),
        address=str(g("address", "address", default="")), cuisines=cuisines, rating=to_float(g("rating", "rating", "avg_rating", "stars")) or 0.0,
        rating_count=to_int(g("rating_count", "rating_count", "reviews", "num_ratings", "votes")) or 0,
        lat=lat if lat is not None else 0.0, lng=lng if lng is not None else 0.0, has_coords=lat is not None and lng is not None,
        is_open=to_bool(flag), opens_at=opens, closes_at=closes,
        veg_only=bool(to_bool(g("veg_only", "veg_only", "pure_veg", "is_pure_veg"), False)),
        price_for_two=to_int(g("price_for_two", "price_for_two", "cost_for_two", "avg_cost_for_two")),
        description_raw=desc_raw, description=desc, description_flags=dflags,
    )
    rest["extra"] = {k: v for k, v in r.leftover().items() if isinstance(v, (str, int, float, bool, list, dict))}
    for k in r.leftover():
        rep.unmapped["restaurant"][k] += 1
    return rest


# The official dataset has no course column. This only powers search ("a dessert under 150"), never a safety rule.
# Order matters: "vada pav" is a snack before "vada" is breakfast.
_COURSES = [(course, re.compile(rx, re.I)) for course, rx in (
    ("dessert", r"gulab jamun|rasmalai|rasgulla|brownie|custard|chikki|kheer|kulfi|ice ?cream|halwa|jalebi|ladd?oo|payasam|cake|pastry"),
    ("biryani", r"biryani|pulao"),
    ("snack", r"pani puri|bhel|sev puri|dabeli|vada pav|pav bhaji|samosa|pakora|chaat|\broll\b|momos?|fries"),
    ("salad", r"salad|\bbowl\b"),
    ("breakfast", r"dosa|idli|\bvada\b|upma|poha|paratha|uttapam"),
    ("rice", r"\brice\b|khichdi"),
    ("noodles", r"noodles|pasta"),
    ("meal", r"thali|bhature|\bcombo meal\b"),
    ("curry", r"masala|curry|paneer|chicken|mutton|josh|\bdal\b|manchurian|fish|prawn|crab"),
)]


def course_of(name: str) -> str:
    return next((course for course, rx in _COURSES if rx.search(name)), "")


def _diet(row: Row, name: str, allergens: set[str], rep: Report) -> tuple[str, bool | None]:
    dtype, k1 = row.get_with_key("veg_type", "diet_type", "food_type", "veg_nonveg", "veg_or_non_veg", "dietary_type", "diet",
                                 "veg_or_nonveg")
    veg, k2 = row.get_with_key("is_veg", "veg", "vegetarian", "isveg", "is_vegetarian")
    rep.hit("dish", "diet_type", k1 or k2)
    egg_flag = to_bool(row.get("contains_egg", "has_egg", "egg", "eggetarian_ok", "egg_ok"))
    jain_hint = None
    diet = None
    for v in (dtype, veg):
        if v is None:
            continue
        if isinstance(v, str):
            s = v.strip().lower()
            if s in ("true", "yes", "y", "1", "t"):          # CSV booleans arrive as strings
                diet = "veg"
            elif s in ("false", "no", "0", "f"):
                diet = "nonveg"
            elif "non" in s or s in ("nv", "n"):
                diet = "nonveg"
            elif "egg" in s:
                diet = "egg"
            elif "veg" in s or "jain" in s or s == "v":
                diet = "veg"
                jain_hint = True if "jain" in s else None
            if diet:
                break
        else:
            diet = "veg" if v else "nonveg"
            break
    if diet is None:
        # Never guess what a person may eat: "Rogan Josh" has no meat word in its name. Unknown = the strictest label,
        # so a missing or renamed column hides dishes from veg/jain/eggetarian users instead of feeding them meat.
        rep.inferred["diet_type (UNKNOWN -> treated as non-veg)"] += 1
        diet = "nonveg"
    meat = bool(_MEAT.search(name))
    if diet == "nonveg" and not meat and ((egg_flag and True) or (_EGG.search(name) and "egg" in allergens)):
        diet = "egg"          # eggs are "non-veg" on Indian labels, but eggetarians can eat them
    if diet == "veg" and egg_flag:
        allergens.add("egg")  # labelled veg yet contains egg -> the allergen rule keeps veg/jain users away
    return diet, jain_hint


def norm_dish(raw: dict, idx: int, rep: Report) -> dict:
    r = Row(raw)

    def g(canon, *aliases, default=None):
        v, k = r.get_with_key(*aliases)
        rep.hit("dish", canon, k)
        return default if v is None else v

    did = str(g("id", "id", "dish_id", "item_id", "_id", default=f"D{idx + 1:04d}"))
    rv = g("restaurant_id", "restaurant_id", "rid", "restaurant", "restaurantid")
    if isinstance(rv, dict):
        rv = rv.get("id") or rv.get("restaurant_id")
    name_raw = str(g("name", "name", "dish_name", "item_name", "title", default=f"Dish {did}"))
    allergens = safety.canon_allergens(to_list(g("allergens", "allergens", "allergen", "contains", "allergy_info")))
    diet, jain_hint = _diet(r, name_raw, allergens, rep)
    jain = to_bool(g("jain_friendly", "jain_friendly", "jain", "is_jain", "jain_ok"))
    if jain is None:
        jain = bool(jain_hint) or (diet == "veg" and "jain" in name_raw.lower())
        rep.inferred["jain_friendly (default false / name contains 'jain')"] += 1
    spice = to_spice(g("spice_level", "spice_level", "spice", "spiciness", "heat", "heat_level", "spice_rating"))
    if spice is None:
        spice = 0
        rep.inferred["spice_level (missing -> 0)"] += 1
    desc, dflags = safety.sanitize_untrusted_text(str(g("description", "description", "desc", "about", default="")))
    name, nflags = safety.sanitize_untrusted_text(name_raw)
    if "injection_suspected" in nflags:
        name = f"Dish {did}"
    dish = dict(
        id=did, restaurant_id=str(rv) if rv is not None else "", name=name or name_raw[:80], description=desc, description_flags=dflags,
        category=str(g("category", "category", "course", "section", "dish_type", default="") or course_of(name_raw)).lower(),
        cuisine=str(g("cuisine", "cuisine", default="")),
        diet_type=diet, jain_friendly=bool(jain), spice_level=spice, allergens=sorted(allergens),
        price_inr=to_int(g("price_inr", "price", "price_inr", "cost", "mrp", "amount")) or 0,
        prep_time_min=to_int(g("prep_time_min", "prep_time_min", "prep_time", "prep_minutes", "preparation_time", "cook_time", "prep_time_minutes")) or 15,
        rating=to_float(g("rating", "rating", "avg_rating", "stars")) or 0.0,
        available=bool(to_bool(g("available", "available", "is_available", "in_stock"), True)),
    )
    dish["extra"] = {k: v for k, v in r.leftover().items() if isinstance(v, (str, int, float, bool, list, dict))}
    for k in r.leftover():
        rep.unmapped["dish"][k] += 1
    return dish


# ------------------------------------------------------------------ file discovery + loading
def _read(path: Path) -> list[dict]:
    if path.suffix.lower() == ".csv":
        with open(path, newline="", encoding="utf-8-sig") as f:
            return [dict(r) for r in csv.DictReader(f)]
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        for key in ("restaurants", "dishes", "items", "menu", "data", "results", "records"):
            if isinstance(data.get(key), list):
                return data[key]
        vals = list(data.values())
        if vals and all(isinstance(v, dict) for v in vals):
            return [{"id": k, **v} for k, v in data.items()]
        return []
    return data


def find_files(data_dir: Path) -> tuple[Path | None, Path | None]:
    def pick(globs: list[str]) -> Path | None:
        for pat in globs:
            hits = sorted(p for p in data_dir.glob(pat) if p.is_file())
            if hits:
                return hits[0]
        return None
    rest = pick(["restaurants.json", "restaurants.csv", "restaurant*.json", "restaurant*.csv"])
    dish = pick(["dishes.json", "dishes.csv", "dish*.json", "dish*.csv", "menu*.json", "menu*.csv", "items*.json", "items*.csv"])
    return rest, dish


def load_records(data_dir: Path) -> tuple[list[dict], list[dict], Report, str]:
    rep = Report()
    rpath, dpath = find_files(data_dir)
    if not rpath:
        raise FileNotFoundError(f"no restaurants file found in {data_dir} (expected restaurants.json or restaurants.csv)")
    raw_r = _read(rpath)
    raw_d = _read(dpath) if dpath else []
    if not raw_d:  # some datasets nest the menu inside each restaurant
        for r in raw_r:
            for key in ("menu", "dishes", "items"):
                if isinstance(r.get(key), list):
                    for d in r[key]:
                        raw_d.append({**d, "restaurant_id": d.get("restaurant_id", r.get("id", r.get("restaurant_id")))})
    rests = [norm_restaurant(x, i, rep) for i, x in enumerate(raw_r)]
    dishes = [norm_dish(x, i, rep) for i, x in enumerate(raw_d)]
    # restaurants without coordinates get their city's mean position so ETA stays defined
    by_city: dict[str, list[dict]] = {}
    for r in rests:
        if r["has_coords"]:
            by_city.setdefault(r["city"], []).append(r)
    for r in rests:
        if not r.pop("has_coords"):
            pts = by_city.get(r["city"]) or [r]
            r["lat"], r["lng"] = sum(p["lat"] for p in pts) / len(pts), sum(p["lng"] for p in pts) / len(pts)
    ids = {r["id"] for r in rests}
    orphans = [d["id"] for d in dishes if d["restaurant_id"] not in ids]
    if orphans:
        rep.warnings.append(f"{len(orphans)} dishes reference unknown restaurants and were skipped (first: {orphans[:3]})")
        dishes = [d for d in dishes if d["restaurant_id"] in ids]
    return rests, dishes, rep, data_fingerprint(data_dir)


def data_fingerprint(data_dir: Path) -> str:
    """Changes when the data, the sanitiser or this loader changes: the three reasons to re-seed."""
    fp = hashlib.sha256()
    for p in (*find_files(data_dir), Path(safety.__file__), Path(__file__)):
        if p:
            fp.update(p.read_bytes())
    return fp.hexdigest()


def seed_database(db: Session, data_dir: Path | None = None, force: bool = False) -> dict:
    data_dir = Path(data_dir or settings.data_dir)
    if db.get_bind().dialect.name == "postgresql":   # serverless: several instances may cold-start at once
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('twiggy-seed'))"))
    old = db.get(Meta, "dataset_fingerprint")
    have = db.scalar(select(func.count()).select_from(Restaurant)) or 0
    if not force and old and have and old.value == data_fingerprint(data_dir):
        db.commit()   # releases the lock
        return {"status": "unchanged", "restaurants": have}
    rests, dishes, rep, fingerprint = load_records(data_dir)
    db.execute(delete(CartItem))
    db.execute(delete(Cart))
    db.execute(delete(OrderPreview))
    db.execute(delete(Dish))
    db.execute(delete(Restaurant))
    db.add_all([Restaurant(**r) for r in rests])
    db.flush()
    db.add_all([Dish(**d) for d in dishes])
    if old:
        old.value = fingerprint
    else:
        db.add(Meta(key="dataset_fingerprint", value=fingerprint))
    db.commit()
    return {"status": "seeded", "restaurants": len(rests), "dishes": len(dishes), "warnings": rep.warnings[:5]}


def print_report(data_dir: Path) -> None:
    rests, dishes, rep, _ = load_records(data_dir)
    print(f"data dir: {data_dir}\nrestaurants: {len(rests)}   dishes: {len(dishes)}\n")
    for kind in ("restaurant", "dish"):
        print(f"[{kind}] canonical field <- source column")
        for canon, c in sorted(rep.maps[kind].items()):
            print(f"  {canon:16} <- {', '.join(f'{k} ({n})' for k, n in c.most_common(2))}")
        if rep.unmapped[kind]:
            print(f"  unmapped columns (kept in `extra`): {', '.join(k for k, _ in rep.unmapped[kind].most_common(12))}")
        print()
    if rep.inferred:
        print("inferred (field missing, heuristic used):", dict(rep.inferred))
    cities = Counter(r["city"] for r in rests)
    print("cities:", dict(cities))
    print("diet_type:", dict(Counter(d["diet_type"] for d in dishes)), "| jain-friendly:", sum(d["jain_friendly"] for d in dishes))
    print("spice_level histogram:", dict(sorted(Counter(d["spice_level"] for d in dishes).items())))
    print("allergen tags:", dict(Counter(a for d in dishes for a in d["allergens"]).most_common(12)))
    print("closed restaurants:", sum(r["is_open"] is False for r in rests), "| with hours only:", sum(r["is_open"] is None and bool(r["opens_at"]) for r in rests))
    flagged = [r for r in rests if "injection_suspected" in r["description_flags"]]
    print(f"descriptions sanitised: {len(flagged)} restaurants, {sum('injection_suspected' in d['description_flags'] for d in dishes)} dishes")
    for w in rep.warnings[:8]:
        print("WARNING:", w)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="parse and report the field mapping only")
    ap.add_argument("--reset", action="store_true", help="reload the database from the data files")
    ap.add_argument("--data", default=str(settings.data_dir))
    a = ap.parse_args()
    if a.check or not a.reset:
        print_report(Path(a.data))
    if a.reset:
        from .db import SessionLocal, init_db
        init_db()
        with SessionLocal() as s:
            print(seed_database(s, Path(a.data), force=True))
