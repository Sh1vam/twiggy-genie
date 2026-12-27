"""Group orders. A host creates a group and friends join with its code. Everyone fills their OWN cart (web, Genie
or MCP), so each person's diet and allergy rules apply to their dishes. The host checks out all carts as one order
through the usual preview -> confirmation id -> place flow."""
from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import ServiceError
from ..models import Cart, CartItem, GroupMember, GroupOrder, Restaurant, User, utcnow
from ..schemas import CartView
from . import cart as cart_svc
from . import catalog, pricing

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O or 1/I
TTL = timedelta(hours=6)                        # a forgotten group must not block personal orders forever
MAX_MEMBERS = 10


def current(db: Session, user: User) -> GroupOrder | None:
    m = db.get(GroupMember, user.id)
    g = db.get(GroupOrder, m.code) if m else None
    return g if g and g.status != "closed" and g.created_at > utcnow() - TTL else None


def active(db: Session, user: User) -> GroupOrder | None:
    g = current(db, user)
    return g if g and g.status == "open" else None


def members(db: Session, g: GroupOrder) -> list[User]:
    return list(db.scalars(select(User).join(GroupMember, GroupMember.user_id == User.id)
                           .where(GroupMember.code == g.code).order_by(GroupMember.joined_at)))


def labels(users: list[User]) -> dict[str, str]:
    out: dict[str, str] = {}
    for u in users:
        base = name = (u.name or u.email.split("@")[0])[:30]
        n = 1
        while name in out.values():
            n += 1
            name = f"{base} {n}"
        out[u.id] = name
    return out


def restaurant_of(db: Session, g: GroupOrder, exclude: str | None = None) -> str | None:
    q = (select(Cart.restaurant_id).join(CartItem, CartItem.cart_id == Cart.id)
         .join(GroupMember, GroupMember.user_id == Cart.user_id).where(GroupMember.code == g.code))
    if exclude:
        q = q.where(Cart.user_id != exclude)
    return db.scalar(q.order_by(GroupMember.joined_at).limit(1))


def check_restaurant(db: Session, user: User, r: Restaurant) -> None:
    """Called on every add-to-cart: a group order has one restaurant."""
    g = active(db, user)
    if not g:
        return
    if r.city != g.city:
        raise ServiceError("GROUP_CITY", f"Your group orders in {g.city}. Leave the group to order in {r.city}.")
    rid = restaurant_of(db, g, exclude=user.id)
    if rid and rid != r.id:
        name = db.get(Restaurant, rid).name
        raise ServiceError("GROUP_RESTAURANT_MISMATCH", f"Your group is ordering from {name}, and a group order has one restaurant.",
                           details={"restaurant_id": rid}, next_step=f"Offer dishes from {name} (get_menu), or ask the user to leave the group.")


def leave(db: Session, user: User, commit: bool = True) -> None:
    m = db.get(GroupMember, user.id)
    if not m:
        return
    g = db.get(GroupOrder, m.code)
    if g and g.host_id == user.id and g.status == "open":
        g.status = "closed"   # the host leaving ends the group; everyone keeps their own cart
    db.delete(m)
    db.flush()
    if commit:
        db.commit()


def create(db: Session, user: User) -> GroupOrder:
    leave(db, user, commit=False)
    g = GroupOrder(code="".join(secrets.choice(ALPHABET) for _ in range(6)), host_id=user.id, city=user.city)
    db.add(g)
    db.flush()
    db.add(GroupMember(user_id=user.id, code=g.code))
    cart_svc.get_cart(db, user)
    db.commit()
    return g


def join(db: Session, user: User, code: str) -> GroupOrder:
    g = db.get(GroupOrder, (code or "").strip().upper())
    if not g or g.status != "open" or g.created_at <= utcnow() - TTL:
        raise ServiceError("GROUP_NOT_FOUND", "No open group has that code.", status=404)
    if g.city != user.city:
        raise ServiceError("GROUP_CITY", f"That group orders in {g.city}. Change your city in Profile to join.")
    m = db.get(GroupMember, user.id)
    if m and m.code == g.code:
        return g
    if len(members(db, g)) >= MAX_MEMBERS:
        raise ServiceError("GROUP_FULL", f"A group can have at most {MAX_MEMBERS} people.")
    rid, mine = restaurant_of(db, g), cart_svc.get_cart(db, user)
    if rid and cart_svc._pairs(db, mine) and mine.restaurant_id != rid:
        raise ServiceError("GROUP_RESTAURANT_MISMATCH", f"This group is ordering from {db.get(Restaurant, rid).name}. Clear your cart, then join.")
    leave(db, user, commit=False)
    db.add(GroupMember(user_id=user.id, code=g.code))
    db.commit()
    return g


def snapshot(db: Session, host: User, g: GroupOrder, budget_override: int | None = None) -> cart_svc.Snapshot:
    """Everyone's cart as one bill, delivered to the host. Each member's dishes are checked against that member."""
    users = members(db, g)
    names = labels(users)
    parts = [(u, s) for u in users if (s := cart_svc.snapshot(db, u)).pairs]
    if not parts:
        raise ServiceError("CART_EMPTY", "Nobody in the group has added a dish yet.")
    r = parts[0][1].restaurant
    problems = [ServiceError(p.code, f"{names[u.id]}: {p.message}", details=p.details) for u, s in parts for p in s.problems]
    if any(s.restaurant.id != r.id for _, s in parts):
        problems.append(ServiceError("GROUP_RESTAURANT_MISMATCH", "Members have dishes from different restaurants."))
    if host.city != g.city:
        problems.append(ServiceError("GROUP_CITY", f"This group orders in {g.city}; the host's city is now {host.city}."))
    pairs = [x for _, s in parts for x in s.pairs]
    qty = sum(ci.quantity for ci, _ in pairs)
    if qty > settings.max_total_qty:
        problems.append(ServiceError("QUANTITY_LIMIT", f"The group has {qty} items; the limit is {settings.max_total_qty}."))
    lines = [i.model_copy(update={"member": None if u.id == host.id else names[u.id]}) for u, s in parts for i in s.view.items]
    km = catalog.haversine_km(*catalog.user_latlng(db, host), r.lat, r.lng)
    travel, prep = catalog.travel_minutes(km), max(d.prep_time_min for _, d in pairs)
    pr = pricing.breakdown(sum(i.line_total_inr for i in lines), km)
    total = pr["total_inr"]
    budget = sum(u.budget_inr for u, _ in parts)   # what the members would spend between them
    if budget_override:
        budget = min(budget, int(budget_override))
    view = CartView(restaurant_id=r.id, restaurant_name=r.name, restaurant_open=catalog.restaurant_is_open(r), items=lines,
                    item_count=qty, eta_min=prep + travel, distance_km=round(km, 1), delivery_address=host.address or host.city,
                    budget_inr=budget, over_budget=total > budget,
                    above_high_value_threshold=total > settings.high_value_threshold_inr, **pr)
    return cart_svc.Snapshot(view, pairs, r, pr, prep, travel, km, problems)


def view(db: Session, user: User) -> dict | None:
    g = current(db, user)
    if not g:
        return None
    users = members(db, g)
    names = labels(users)
    order, placed = None, []
    if g.status == "placed":
        from . import orders
        o = orders.track(db, db.get(User, g.host_id), g.order_id)
        order = {"order_id": o.order_id, "status": o.status, "eta_remaining_min": o.eta_remaining_min}
        placed, restaurant = o.items, o.restaurant_name
    else:
        rid = restaurant_of(db, g)
        restaurant = db.get(Restaurant, rid).name if rid else None
    rows = []
    for u in users:
        if order:
            want = None if u.id == g.host_id else names[u.id]
            lines = [(i.name, i.quantity, i.line_total_inr) for i in placed if i.member == want]
        else:
            lines = [(d.name, ci.quantity, ci.quantity * d.price_inr) for ci, d in cart_svc._pairs(db, cart_svc.get_cart(db, u))]
        rows.append({"name": names[u.id], "you": u.id == user.id, "host": u.id == g.host_id,
                     "lines": [{"name": n, "quantity": q} for n, q, _ in lines], "subtotal_inr": sum(t for *_, t in lines)})
    db.commit()
    return {"code": g.code, "status": g.status, "is_host": g.host_id == user.id, "restaurant_name": restaurant,
            "members": rows, "total_inr": sum(m["subtotal_inr"] for m in rows), "order": order}
