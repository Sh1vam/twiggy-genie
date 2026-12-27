"""Cart operations. Every add re-checks the user's allergens and diet: this is where "never adds a dish with the
user's allergen" is enforced, for every caller (REST, MCP, Genie)."""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import ServiceError
from ..models import Cart, CartItem, Dish, Restaurant, User, utcnow
from ..schemas import CartLine, CartView
from . import catalog, pricing, safety


def get_cart(db: Session, user: User) -> Cart:
    cart = db.scalar(select(Cart).where(Cart.user_id == user.id))
    if cart is None:
        cart = Cart(user_id=user.id)
        db.add(cart)
        db.flush()
    return cart


def _pairs(db: Session, cart: Cart) -> list[tuple[CartItem, Dish]]:
    rows = db.execute(select(CartItem, Dish).join(Dish, Dish.id == CartItem.dish_id)
                      .where(CartItem.cart_id == cart.id).order_by(CartItem.id)).all()
    return [(ci, d) for ci, d in rows]


def line_of(quantity: int, d: Dish) -> CartLine:
    return CartLine(dish_id=d.id, name=d.name, quantity=quantity, unit_price_inr=d.price_inr, line_total_inr=quantity * d.price_inr,
                    spice_level=d.spice_level, diet=d.diet_type, allergens=list(d.allergens or []))  # type: ignore[arg-type]


@dataclass
class Snapshot:
    view: CartView
    pairs: list
    restaurant: Restaurant | None
    pricing: dict
    prep_min: int
    travel_min: int
    distance_km: float
    problems: list[ServiceError] = field(default_factory=list)  # blocking: closed, unavailable, profile conflict


def snapshot(db: Session, user: User, budget_override: int | None = None) -> Snapshot:
    cart = get_cart(db, user)
    pairs = _pairs(db, cart)
    budget = min(user.budget_inr, int(budget_override)) if budget_override else user.budget_inr
    addr = user.address or user.city
    if not pairs:
        if cart.restaurant_id:
            cart.restaurant_id = None
        return Snapshot(CartView(items=[], item_count=0, subtotal_inr=0, delivery_fee_inr=0, platform_fee_inr=0, taxes_inr=0, total_inr=0,
                                 delivery_address=addr, budget_inr=budget, over_budget=False, above_high_value_threshold=False),
                        [], None, {}, 0, 0, 0.0)
    r = db.get(Restaurant, cart.restaurant_id or pairs[0][1].restaurant_id)
    ulat, ulng = catalog.user_latlng(db, user)
    km = catalog.haversine_km(ulat, ulng, r.lat, r.lng)
    travel, prep = catalog.travel_minutes(km), max(d.prep_time_min for _, d in pairs)
    pr = pricing.breakdown(sum(ci.quantity * d.price_inr for ci, d in pairs), km)
    problems: list[ServiceError] = []
    if not catalog.restaurant_is_open(r):
        problems.append(ServiceError("RESTAURANT_CLOSED", f"{r.name} is closed right now, so this cart cannot be ordered.",
                                     details={"restaurant": r.name}, next_step="Tell the user. Offer to search for an open restaurant (use add_to_cart with replace_cart=true to switch)."))
    for ci, d in pairs:
        if not d.available:
            problems.append(ServiceError("DISH_UNAVAILABLE", f"{d.name} is no longer available.", details={"dish": d.name},
                                         next_step="Remove it with update_cart_item(quantity=0) and offer an alternative."))
        viol = safety.check_dish(user.diet, user.allergens, d)
        if viol:
            code = "ALLERGEN_CONFLICT" if any(v.code == "ALLERGEN_CONFLICT" for v in viol) else "DIET_CONFLICT"
            problems.append(ServiceError(code, f"{d.name} does not fit the user's profile: {viol[0].message}.", details={"dish": d.name},
                                         next_step="Remove it with update_cart_item(quantity=0) and tell the user why."))
    total = pr["total_inr"]
    warnings = [p.message for p in problems]
    if total > budget:
        warnings.append(f"Total \u20b9{total} is above the budget of \u20b9{budget}.")
    if total > settings.high_value_threshold_inr:
        warnings.append(f"Total \u20b9{total} is above \u20b9{settings.high_value_threshold_inr}: the user must confirm the amount twice.")
    view = CartView(restaurant_id=r.id, restaurant_name=r.name, restaurant_open=catalog.restaurant_is_open(r),
                    items=[line_of(ci.quantity, d) for ci, d in pairs], item_count=sum(ci.quantity for ci, _ in pairs), eta_min=prep + travel,
                    distance_km=round(km, 1), delivery_address=addr, budget_inr=budget, over_budget=total > budget,
                    above_high_value_threshold=total > settings.high_value_threshold_inr, warnings=warnings, **pr)
    return Snapshot(view, pairs, r, pr, prep, travel, km, problems)


def view(db: Session, user: User) -> CartView:
    from . import groups
    v = snapshot(db, user).view
    if g := groups.active(db, user):
        v.warnings.append(f"Group order {g.code}: " + ("checkout covers every member's dishes." if g.host_id == user.id else "only the host checks out."))
    db.commit()  # snapshot() may normalise an empty cart's restaurant_id
    return v


def _alternatives(db: Session, user: User, bad: Dish, limit: int = 3) -> list[dict]:
    rows = db.scalars(select(Dish).where(Dish.restaurant_id == bad.restaurant_id, Dish.available.is_(True), Dish.id != bad.id)
                      .order_by(Dish.rating.desc())).all()
    same_cat = [d for d in rows if d.category == bad.category and not catalog.blocked_reasons(user, d)]
    other = [d for d in rows if d.category != bad.category and not catalog.blocked_reasons(user, d)]
    return [{"dish_id": d.id, "name": d.name, "price_inr": d.price_inr} for d in (same_cat + other)[:limit]]


def add_item(db: Session, user: User, dish_id: str, quantity: int = 1, replace_cart: bool = False) -> CartView:
    try:
        return _add_item(db, user, dish_id, quantity, replace_cart)
    except IntegrityError:      # a parallel request inserted the same cart/line first: re-read and apply on top of it
        db.rollback()
        return _add_item(db, user, dish_id, quantity, replace_cart)


def _add_item(db: Session, user: User, dish_id: str, quantity: int, replace_cart: bool) -> CartView:
    qty = int(quantity)
    if qty < 1:
        raise ServiceError("VALIDATION", "quantity must be at least 1.")
    d = db.get(Dish, dish_id)
    r = db.get(Restaurant, d.restaurant_id) if d else None
    if not d or not r or r.city != user.city:
        raise ServiceError("NOT_FOUND", f"Dish '{dish_id}' was not found for delivery to {user.city}.", status=404,
                           next_step="Use search_restaurants or get_menu to get valid dish_id values.")
    if not d.available:
        raise ServiceError("DISH_UNAVAILABLE", f"{d.name} is not available right now.", details={"alternatives": _alternatives(db, user, d)},
                           next_step="Offer one of the alternatives or search again.")
    if not catalog.restaurant_is_open(r):
        raise ServiceError("RESTAURANT_CLOSED", f"{r.name} is closed right now and cannot take orders.", details={"restaurant": r.name},
                           next_step="Tell the user and offer to search for an open restaurant.")
    viol = safety.check_dish(user.diet, user.allergens, d)
    if viol:  # HARD RULE. No parameter, token, tool or prompt can override this.
        code = "ALLERGEN_CONFLICT" if any(v.code == "ALLERGEN_CONFLICT" for v in viol) else "DIET_CONFLICT"
        raise ServiceError(code, f"{d.name} was NOT added: " + "; ".join(v.message for v in viol) + ". This safety rule cannot be overridden.",
                           details={"dish": d.name, "restaurant": r.name, "alternatives": _alternatives(db, user, d)},
                           next_step="Do not retry this dish. Tell the user why in one sentence and offer one of the alternatives, or search again.")
    from . import groups
    groups.check_restaurant(db, user, r)
    cart = get_cart(db, user)
    existing = _pairs(db, cart)
    if existing and cart.restaurant_id and cart.restaurant_id != r.id:
        if not replace_cart:
            other = db.get(Restaurant, cart.restaurant_id)
            raise ServiceError("CART_RESTAURANT_MISMATCH", f"The cart already has items from {other.name if other else 'another restaurant'}; a cart holds one restaurant.",
                               details={"cart_restaurant": other.name if other else cart.restaurant_id, "requested_restaurant": r.name},
                               next_step=f"Ask the user whether to start a new cart from {r.name}. Only if they agree, call add_to_cart again with replace_cart=true.")
        db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
        existing = []
    line = next((ci for ci, dd in existing if dd.id == d.id), None)
    new_line_qty = qty + (line.quantity if line else 0)
    total_qty = qty + sum(ci.quantity for ci, _ in existing)
    if new_line_qty > settings.max_qty_per_line or total_qty > settings.max_total_qty:
        raise ServiceError("QUANTITY_LIMIT", f"Limit is {settings.max_qty_per_line} per dish and {settings.max_total_qty} items per order.",
                           details={"requested_line_quantity": new_line_qty, "requested_total_items": total_qty},
                           next_step="Ask the user to reduce the quantity or split the order.")
    if line:
        line.quantity = new_line_qty
    else:
        db.add(CartItem(cart_id=cart.id, dish_id=d.id, quantity=qty))
    cart.restaurant_id, cart.updated_at = r.id, utcnow()
    db.commit()
    v = snapshot(db, user).view
    return v


def set_quantity(db: Session, user: User, dish_id: str, quantity: int) -> CartView:
    q = int(quantity)
    if q < 0:
        raise ServiceError("VALIDATION", "quantity cannot be negative (use 0 to remove).")
    cart = get_cart(db, user)
    pairs = _pairs(db, cart)
    line = next((ci for ci, d in pairs if d.id == dish_id), None)
    if line is None:
        raise ServiceError("NOT_IN_CART", f"Dish '{dish_id}' is not in the cart.", next_step="Use add_to_cart to add it first.")
    others = sum(ci.quantity for ci, _ in pairs if ci.id != line.id)
    if q > settings.max_qty_per_line or q + others > settings.max_total_qty:
        raise ServiceError("QUANTITY_LIMIT", f"Limit is {settings.max_qty_per_line} per dish and {settings.max_total_qty} items per order.")
    if q == 0:
        db.delete(line)
    else:
        line.quantity = q
    cart.updated_at = utcnow()
    db.commit()
    v = snapshot(db, user).view
    db.commit()
    return v


def clear(db: Session, user: User) -> CartView:
    cart = get_cart(db, user)
    db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
    cart.restaurant_id, cart.updated_at = None, utcnow()
    db.commit()
    v = snapshot(db, user).view
    return v
