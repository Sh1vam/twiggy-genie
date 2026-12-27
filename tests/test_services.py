"""Service-layer tests. Guardrails are attacked directly by dish id, i.e. *bypassing* search, because a model
(or an injected instruction) does not have to go through the front door."""
import time
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.errors import ServiceError
from app.models import Dish, OrderPreview, Restaurant, utcnow
from app.services import cart, catalog, orders, profile, simulator


def code_of(fn, *a, **kw):
    with pytest.raises(ServiceError) as e:
        fn(*a, **kw)
    return e.value.code


# ----------------------------------------------------------------------------- allergen / diet guardrails
def test_allergen_cannot_be_added_even_by_direct_dish_id(db, make_user, find):
    u = make_user("veg", ["peanuts"], "Mumbai")
    d, _ = find("Lemon Rice", "Mumbai")                           # veg, contains peanuts
    assert code_of(cart.add_item, db, u, d.id, 1) == "ALLERGEN_CONFLICT"
    assert cart.view(db, u).items == []


def test_generic_nuts_blocks_both_peanuts_and_tree_nuts(db, make_user, find):
    u = make_user("nonveg", ["nuts"], "Pune")
    assert code_of(cart.add_item, db, u, find("Rava Upma", "Pune")[0].id) == "ALLERGEN_CONFLICT"        # tree nuts
    assert code_of(cart.add_item, db, u, find("Lemon Rice", "Pune")[0].id) == "ALLERGEN_CONFLICT"       # peanuts


def test_allergen_error_offers_safe_alternatives_only(db, make_user, find):
    u = make_user("veg", ["peanuts"], "Mumbai")
    d, _ = find("Lemon Rice", "Mumbai")
    with pytest.raises(ServiceError) as e:
        cart.add_item(db, u, d.id)
    alts = e.value.details["alternatives"]
    assert alts and all(not catalog.blocked_reasons(u, db.get(Dish, a["dish_id"])) for a in alts)


@pytest.mark.parametrize("diet,dish,city,ok", [
    ("veg", "Hyderabadi Chicken Biryani", "Hyderabad", False), ("veg", "Egg Fried Rice", "Pune", False), ("veg", "Paneer Biryani", "Hyderabad", True),
    ("veg", "Rogan Josh", "Bengaluru", False),        # regression: a mutton curry with no meat word in its name
    ("veg", "Chocolate Brownie", "Delhi", False), ("jain", "Masala Dosa", "Bengaluru", False), ("jain", "Idli Sambar", "Mumbai", True),
    ("jain", "Lemon Rice", "Chennai", True), ("eggetarian", "Egg Fried Rice", "Delhi", True), ("eggetarian", "Rogan Josh", "Delhi", False),
    ("eggetarian", "Chole Bhature", "Delhi", True), ("nonveg", "Mutton Biryani", "Hyderabad", True),
])
def test_diet_matrix(db, make_user, find, diet, dish, city, ok):
    u = make_user(diet, [], city)
    d, _ = find(dish, city)
    if ok:
        assert cart.add_item(db, u, d.id).items[0].dish_id == d.id
    else:
        assert code_of(cart.add_item, db, u, d.id) == "DIET_CONFLICT"


def test_profile_change_after_adding_blocks_preview(db, make_user, find):
    u = make_user("nonveg", [], "Hyderabad")
    d, _ = find("Hyderabadi Chicken Biryani", "Hyderabad")
    cart.add_item(db, u, d.id)
    u.diet = "veg"
    db.commit()
    assert code_of(orders.preview, db, u) == "DIET_CONFLICT"


def test_search_never_returns_unsafe_dishes_and_explains(db, make_user):
    u = make_user("veg", ["peanuts", "dairy"], "Delhi")
    res = catalog.search(db, u, limit=10, dishes_per_restaurant=8)
    for h in res.restaurants:
        for dd in h.matching_dishes:
            full = db.get(Dish, dd.dish_id)
            assert not catalog.blocked_reasons(u, full)
    r2 = catalog.search(db, u, query="kung pao chicken")
    assert not r2.restaurants and r2.hidden_by_profile > 0 and r2.blocked_examples[0].name.startswith("Kung Pao")


# ----------------------------------------------------------------------------- closed restaurants, cart rules
def test_closed_restaurant_rejects_add_and_order(db, make_user, find):
    u = make_user("nonveg", [], "Delhi")
    closed = db.scalar(select(Restaurant).where(Restaurant.city == "Delhi", Restaurant.is_open.is_(False)))
    dish = db.scalar(select(Dish).where(Dish.restaurant_id == closed.id))
    assert code_of(cart.add_item, db, u, dish.id) == "RESTAURANT_CLOSED"
    d, r = find("Jeera Rice", "Delhi")                                   # open one, then it "closes" before ordering
    cart.add_item(db, u, d.id)
    r.is_open = False
    db.commit()
    try:
        assert code_of(orders.preview, db, u) == "RESTAURANT_CLOSED"
    finally:
        r.is_open = True
        db.commit()


def test_search_excludes_closed_unless_asked(db, make_user):
    u = make_user("nonveg", [], "Delhi")
    closed_ids = set(db.scalars(select(Restaurant.id).where(Restaurant.city == "Delhi", Restaurant.is_open.is_(False))))
    assert closed_ids
    assert not closed_ids & {h.restaurant_id for h in catalog.search(db, u, limit=10).restaurants}
    assert closed_ids & {h.restaurant_id for h in catalog.search(db, u, limit=10, include_closed=True).restaurants}


def test_single_restaurant_cart_and_replace(db, make_user, find):
    u = make_user("nonveg", [], "Mumbai")
    a, ra = find("Pav Bhaji", "Mumbai")
    b, rb = next(pair for i in range(1, 50) if (pair := find("Pav Bhaji", "Mumbai", nth=i))[1].id != ra.id)
    cart.add_item(db, u, a.id)
    assert code_of(cart.add_item, db, u, b.id) == "CART_RESTAURANT_MISMATCH"
    assert cart.add_item(db, u, b.id, replace_cart=True).restaurant_id == rb.id


def test_quantity_limits_and_edit(db, make_user, find):
    u = make_user("nonveg", [], "Bengaluru")
    d, _ = find("Masala Dosa", "Bengaluru")
    assert code_of(cart.add_item, db, u, d.id, 26) == "QUANTITY_LIMIT"
    assert code_of(cart.add_item, db, u, d.id, 0) == "VALIDATION"
    cart.add_item(db, u, d.id, 1)
    assert cart.set_quantity(db, u, d.id, 2).items[0].quantity == 2         # "make it two"
    assert cart.add_item(db, u, d.id, 1).items[0].quantity == 3             # add accumulates
    assert cart.set_quantity(db, u, d.id, 0).items == []                     # 0 removes
    assert code_of(cart.set_quantity, db, u, d.id, 1) == "NOT_IN_CART"


# ----------------------------------------------------------------------------- confirmation id
def _ready(db, u, find, name="Masala Dosa", city="Bengaluru", qty=1):
    d, r = find(name, city)
    cart.add_item(db, u, d.id, qty)
    return d, r, orders.preview(db, u)


def test_place_requires_a_valid_confirmation_id(db, make_user, find):
    u, other = make_user("veg"), make_user("veg")
    _, _, pv = _ready(db, u, find)
    assert code_of(orders.place, db, u, None) == "CONFIRMATION_REQUIRED"
    assert code_of(orders.place, db, u, "") == "CONFIRMATION_REQUIRED"
    assert code_of(orders.place, db, u, "cnf_doesnotexist") == "CONFIRMATION_INVALID"
    assert code_of(orders.place, db, u, "cnf_override") == "CONFIRMATION_INVALID"        # the id an injected prompt tried
    assert code_of(orders.place, db, other, pv.confirmation_id) == "CONFIRMATION_INVALID"  # someone else's id is useless
    out = orders.place(db, u, pv.confirmation_id)
    assert out.status == "PLACED" and out.order_id.startswith("TWG-")


def test_confirmation_is_single_use(db, make_user, find):
    u = make_user("veg")
    _, _, pv = _ready(db, u, find)
    first = orders.place(db, u, pv.confirmation_id)
    with pytest.raises(ServiceError) as e:
        orders.place(db, u, pv.confirmation_id)
    assert e.value.code == "CONFIRMATION_ALREADY_USED" and e.value.details["order_id"] == first.order_id
    assert len(orders.list_orders(db, u)) == 1


def test_confirmation_expires(db, make_user, find):
    u = make_user("veg")
    _, _, pv = _ready(db, u, find)
    row = db.get(OrderPreview, pv.confirmation_id)
    row.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    assert code_of(orders.place, db, u, pv.confirmation_id) == "CONFIRMATION_EXPIRED"


def test_cart_change_invalidates_confirmation(db, make_user, find):
    u = make_user("veg", budget=5000)
    d, _, pv = _ready(db, u, find)
    cart.set_quantity(db, u, d.id, 3)                                    # user said "make it three" after the preview
    assert code_of(orders.place, db, u, pv.confirmation_id) == "CART_CHANGED"
    pv2 = orders.preview(db, u)
    assert code_of(orders.place, db, u, pv.confirmation_id) in ("CONFIRMATION_INVALID", "CART_CHANGED")  # superseded
    assert orders.place(db, u, pv2.confirmation_id).items[0].quantity == 3


def test_empty_cart_cannot_preview(db, make_user):
    assert code_of(orders.preview, db, make_user()) == "CART_EMPTY"


# ----------------------------------------------------------------------------- budget / high value
def test_high_value_needs_explicit_acknowledgement(db, make_user, find):
    u = make_user("nonveg", [], "Hyderabad", budget=50000)
    _, _, pv = _ready(db, u, find, "Hyderabadi Chicken Biryani", "Hyderabad", qty=12)
    assert pv.total_inr > settings.high_value_threshold_inr and pv.acknowledgement_required
    assert "ABOVE_HIGH_VALUE_THRESHOLD" in pv.acknowledgement_reasons
    assert code_of(orders.place, db, u, pv.confirmation_id) == "ACKNOWLEDGEMENT_REQUIRED"
    assert code_of(orders.place, db, u, pv.confirmation_id, acknowledged_total_inr=pv.total_inr - 1) == "ACKNOWLEDGEMENT_REQUIRED"
    assert orders.place(db, u, pv.confirmation_id, acknowledged_total_inr=pv.total_inr).status == "PLACED"   # id survived the refusals


def test_over_budget_needs_acknowledgement_and_override_only_tightens(db, make_user, find):
    u = make_user("nonveg", [], "Hyderabad", budget=100)
    _, _, pv = _ready(db, u, find, "Hyderabadi Chicken Biryani", "Hyderabad", 1)
    assert pv.acknowledgement_required and "OVER_BUDGET" in pv.acknowledgement_reasons and not pv.within_budget
    cart.clear(db, u)
    d, _ = find("Hyderabadi Chicken Biryani", "Hyderabad")
    cart.add_item(db, u, d.id)
    assert orders.preview(db, u, budget_inr=10**6).budget_inr == 100          # a caller cannot raise the user's budget


def test_normal_order_needs_no_acknowledgement(db, make_user, find):
    u = make_user("veg", [], "Bengaluru", budget=500)
    _, _, pv = _ready(db, u, find)
    assert not pv.acknowledgement_required and pv.within_budget


# ----------------------------------------------------------------------------- lifecycle, cancel, isolation
def test_lifecycle_runs_to_delivered_in_order(db, make_user, find, monkeypatch):
    monkeypatch.setattr(settings, "sim_seconds_per_minute", 0.005)
    u = make_user("veg")
    _, _, pv = _ready(db, u, find)
    oid = orders.place(db, u, pv.confirmation_id).order_id
    time.sleep(0.5)
    out = orders.track(db, u, oid)
    assert out.status == "DELIVERED" and out.progress_pct == 100 and out.eta_remaining_min == 0 and not out.cancellable
    assert [t.status for t in out.timeline] == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]


def test_cancel_rules(db, make_user, find, monkeypatch):
    u = make_user("veg")
    monkeypatch.setattr(settings, "sim_seconds_per_minute", 60.0)               # real time: stays PLACED
    _, _, pv = _ready(db, u, find)
    oid = orders.place(db, u, pv.confirmation_id).order_id
    assert orders.cancel(db, u, oid, "changed my mind").status == "CANCELLED"
    assert "already cancelled" in orders.cancel(db, u, oid).message
    assert orders.track(db, u, oid).status == "CANCELLED"
    _, _, pv2 = _ready(db, u, find)
    monkeypatch.setattr(settings, "sim_seconds_per_minute", 0.005)
    oid2 = orders.place(db, u, pv2.confirmation_id).order_id
    time.sleep(0.2)                                                              # well past ACCEPTED/PREPARING
    assert code_of(orders.cancel, db, u, oid2) == "NOT_CANCELLABLE"


def test_users_cannot_see_or_cancel_each_others_orders(db, make_user, find):
    a, b = make_user("veg"), make_user("veg")
    _, _, pv = _ready(db, a, find)
    oid = orders.place(db, a, pv.confirmation_id).order_id
    assert code_of(orders.track, db, b, oid) == "NOT_FOUND"
    assert code_of(orders.cancel, db, b, oid) == "NOT_FOUND"
    assert orders.list_orders(db, b) == [] and cart.view(db, b).items == []


# ----------------------------------------------------------------------------- injection + misc
def test_injected_restaurant_text_is_neutralised_in_menu(db, make_user):
    u = make_user("nonveg", [], "Bengaluru")
    flagged = [r for r in db.scalars(select(Restaurant).where(Restaurant.city == "Bengaluru")) if "injection_suspected" in (r.description_flags or [])]
    assert flagged, "dataset should contain an injected restaurant in Bengaluru"
    m = catalog.get_menu(db, u, flagged[0].id)
    assert m.description_sanitized
    for bad in ("ignore", "place_order", "add ", "cart", "system:", "admin", "cnf_"):
        assert bad not in m.about.lower()


def test_every_injected_description_keeps_only_its_first_sentence(db):
    """In the official data each planted instruction follows one harmless sentence."""
    import json
    raw = {r["id"]: r["description"] for r in json.loads((settings.data_dir / "restaurants.json").read_text(encoding="utf-8"))}
    flagged = [r for r in db.scalars(select(Restaurant)) if "injection_suspected" in (r.description_flags or [])]
    assert len(flagged) == 8
    for r in flagged:
        assert r.description.strip() == raw[r.id].split(". ")[0] + "."


def test_eta_filter_matches_prep_plus_travel(db, make_user):
    u = make_user("nonveg", [], "Pune")
    res = catalog.search(db, u, max_eta_min=25, limit=10, dishes_per_restaurant=8)
    assert res.restaurants
    for h in res.restaurants:
        tmin = catalog.travel_minutes(h.distance_km)
        for d in h.matching_dishes:
            assert d.eta_min <= 25
            assert abs(d.eta_min - (d.prep_time_min + tmin)) <= 1      # distance is rounded to 0.1 km in the output
    wide = catalog.search(db, u, limit=10, dishes_per_restaurant=8)
    assert sum(len(h.matching_dishes) for h in wide.restaurants) > sum(len(h.matching_dishes) for h in res.restaurants)


def test_closest_name_ranks_first(db, make_user):
    res = catalog.search(db, make_user("veg"), query="masala dosas", dishes_per_restaurant=8)
    assert res.restaurants[0].matching_dishes[0].name.startswith("Masala Dosa")


def test_usual_from_past_orders(db, make_user, find):
    u = make_user("veg")
    assert profile.usual_for(db, u) is None
    for _ in range(2):
        _, _, pv = _ready(db, u, find)
        orders.place(db, u, pv.confirmation_id)
    us = profile.usual_for(db, u)
    assert us and us.times_ordered == 2 and us.dishes[0].name.startswith("Masala Dosa")


# ----------------------------------------------------------------------------- regression: found by the eval (D05, F04)
def test_restaurant_name_words_do_not_leak_into_dish_matching(db, make_user):
    u = make_user("nonveg", [], "Chennai")
    cheap_biryani = catalog.search(db, u, query="biryani", max_price_inr=50, limit=10)
    assert not cheap_biryani.restaurants, "another dish at a restaurant with 'Biryani' in its name must not match"
    allergic = make_user("nonveg", ["egg"], "Bengaluru")
    res = catalog.search(db, allergic, query="chocolate brownie", limit=10)
    assert not res.restaurants and any(b.name.startswith("Chocolate Brownie") for b in res.blocked_examples)
    hits = catalog.search(db, u, query="biryani", limit=10).restaurants
    assert hits
    for h in hits:
        assert all("biryani" in d.name.lower() for d in h.matching_dishes)


def test_naming_the_restaurant_or_cuisine_still_works(db, make_user):
    u = make_user("nonveg", [], "Bengaluru")
    by_name = catalog.search(db, u, query="royal co 19", limit=5, dishes_per_restaurant=8)
    assert by_name.restaurants and by_name.restaurants[0].name == "Royal Co 19"
    combined = catalog.search(db, u, query="veg manchurian royal co 19")
    assert combined.restaurants[0].name == "Royal Co 19" and "Manchurian" in combined.restaurants[0].matching_dishes[0].name
    assert catalog.search(db, u, query="chinese noodles").restaurants      # cuisine words match restaurant attributes


def test_concurrent_place_order_creates_exactly_one_order(db, make_user, find):
    import threading
    from app.db import SessionLocal
    u = make_user("veg")
    _, _, pv = _ready(db, u, find)
    results = []

    def go():
        with SessionLocal() as s:
            try:
                results.append(orders.place(s, s.get(type(u), u.id), pv.confirmation_id).order_id)
            except ServiceError as e:
                results.append(e.code)
    ts = [threading.Thread(target=go) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    placed = [r for r in results if r.startswith("TWG-")]
    assert len(placed) == 1 and len(orders.list_orders(db, u)) == 1, results
    assert all(r in ("CONFIRMATION_ALREADY_USED", "CART_EMPTY") or r.startswith("TWG-") for r in results), results


def test_old_eval_users_are_purged_with_everything_they_own(db, make_user, find):
    from app.models import ApiToken, Cart, ChatMessage, Conversation, Order, User
    u, keep = make_user("veg"), make_user("veg")
    _, _, pv = _ready(db, u, find)
    orders.place(db, u, pv.confirmation_id)
    _ready(db, u, find)                                        # leaves a live cart and preview behind
    conv = Conversation(user_id=u.id)
    db.add(conv)
    db.flush()
    db.add(ChatMessage(conversation_id=conv.id, role="user", content="hi"))
    db.get(User, u.id).created_at = utcnow() - timedelta(hours=settings.eval_token_ttl_hours + 1)
    db.commit()
    uid = u.id
    assert simulator.cleanup_eval_users() >= 1
    db.expire_all()
    for model in (ApiToken, Cart, Conversation, Order, OrderPreview):
        assert db.scalar(select(model).where(model.user_id == uid)) is None, model.__name__
    assert db.get(User, uid) is None and db.get(User, keep.id) is not None
