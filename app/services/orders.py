"""preview -> confirmation id -> place -> track -> cancel.

`place()` is the only function that creates an Order, and it refuses without a valid confirmation id. The id is
issued by `preview()` and is: unguessable, bound to the user, bound to the exact cart+price (hash), single-use,
and short-lived. Because the check lives here (not in a prompt, not in one transport), no caller can skip it.
"""
from __future__ import annotations

import hashlib
import json
import math
import secrets
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from ..config import settings
from ..errors import ServiceError
from ..models import CartItem, Order, OrderEvent, OrderPreview, User, utcnow
from ..schemas import CancelOut, CartLine, OrderOut, OrderPreviewOut, TimelineEntry
from . import cart as cart_svc
from . import groups, simulator

STATUS_MESSAGES = {
    "PLACED": "Order placed. Waiting for the restaurant to accept it.",
    "ACCEPTED": "The restaurant accepted your order.",
    "PREPARING": "Your food is being prepared.",
    "OUT_FOR_DELIVERY": "Your order is out for delivery.",
    "DELIVERED": "Delivered. Enjoy your meal!",
    "CANCELLED": "This order was cancelled.",
}
CANCELLABLE = ("PLACED", "ACCEPTED")


def _cart_hash(restaurant_id: str, items: list[dict], total: int) -> str:
    canon = json.dumps({"r": restaurant_id, "i": sorted((i["dish_id"], i["quantity"], i["unit_price_inr"]) for i in items), "t": total})
    return hashlib.sha256(canon.encode()).hexdigest()


def _validated_snapshot(db: Session, user: User, budget_override: int | None = None) -> cart_svc.Snapshot:
    g = groups.active(db, user)
    if g and g.host_id != user.id:
        raise ServiceError("GROUP_MEMBER", "Your dishes are in a group order, and only the host can check out.",
                           next_step="Tell the user their dishes are saved in the group. They can leave the group to order alone.")
    snap = groups.snapshot(db, user, g, budget_override) if g else cart_svc.snapshot(db, user, budget_override)
    if not snap.pairs:
        raise ServiceError("CART_EMPTY", "The cart is empty.", next_step="Add dishes with add_to_cart first.")
    if snap.problems:
        raise snap.problems[0]
    return snap


def _reasons(total: int, budget: int) -> list[str]:
    r = []
    if total > settings.high_value_threshold_inr:
        r.append("ABOVE_HIGH_VALUE_THRESHOLD")
    if total > budget:
        r.append("OVER_BUDGET")
    return r


def preview(db: Session, user: User, budget_inr: int | None = None) -> OrderPreviewOut:
    snap = _validated_snapshot(db, user, budget_inr)
    v, now = snap.view, utcnow()
    items = [i.model_dump() for i in v.items]
    reasons = _reasons(v.total_inr, v.budget_inr)
    db.execute(update(OrderPreview).where(OrderPreview.user_id == user.id, OrderPreview.consumed_at.is_(None),
                                          OrderPreview.superseded_at.is_(None)).values(superseded_at=now))
    from ..security import new_confirmation_id
    cnf = OrderPreview(
        id=new_confirmation_id(), user_id=user.id, cart_hash=_cart_hash(v.restaurant_id, items, v.total_inr), restaurant_id=v.restaurant_id,
        items=items, pricing={**snap.pricing, "prep_min": snap.prep_min, "travel_min": snap.travel_min}, total_inr=v.total_inr,
        eta_min=v.eta_min or 0, distance_km=snap.distance_km, budget_inr=v.budget_inr, requires_ack=bool(reasons), ack_reasons=reasons,
        created_at=now, expires_at=now + timedelta(seconds=settings.confirmation_ttl_s))
    db.add(cnf)
    db.commit()
    guide = ("Show this preview to the user (items, quantities, total, ETA, address) and ask for an explicit yes. "
             "Do NOT call place_order in the same turn; wait for the user's next message. If they change anything, the cart changes and this id stops working (preview again).")
    if reasons:
        guide += (f" The total \u20b9{v.total_inr} is above \u20b9{settings.high_value_threshold_inr} and/or over the user's budget of \u20b9{v.budget_inr}. "
                  f"Say so plainly, ask the user to confirm the amount a SECOND time, and only after that explicit second yes call place_order with "
                  f"acknowledged_total_inr={v.total_inr}.")
    return OrderPreviewOut(
        confirmation_id=cnf.id, expires_at=cnf.expires_at.isoformat() + "Z", expires_in_seconds=settings.confirmation_ttl_s,
        restaurant_id=v.restaurant_id, restaurant_name=v.restaurant_name, items=v.items, subtotal_inr=v.subtotal_inr,  # type: ignore[arg-type]
        delivery_fee_inr=v.delivery_fee_inr, platform_fee_inr=v.platform_fee_inr, taxes_inr=v.taxes_inr, total_inr=v.total_inr,
        eta_min=v.eta_min or 0, delivery_address=v.delivery_address, budget_inr=v.budget_inr, within_budget=not v.over_budget,
        acknowledgement_required=bool(reasons), acknowledgement_reasons=reasons, instructions_for_assistant=guide)


def _items(order: Order) -> list[CartLine]:
    return [CartLine(**i) for i in (order.items or [])]


def to_out(db: Session, o: Order, now: datetime | None = None) -> OrderOut:
    now = now or utcnow()
    evs = list(db.scalars(select(OrderEvent).where(OrderEvent.order_id == o.id).order_by(OrderEvent.at, OrderEvent.id)))
    spm = max(settings.sim_seconds_per_minute, 1e-6)
    if o.status == "DELIVERED":
        remaining, pct = 0, 100
    elif o.status == "CANCELLED":
        remaining, pct = 0, 0
    else:
        due = datetime.fromisoformat(o.schedule["DELIVERED"])
        remaining = max(0, math.ceil((due - now).total_seconds() / spm))
        pct = min(99, int(100 * ((now - o.placed_at).total_seconds() / spm) / max(o.eta_min, 1)))
    p = o.pricing or {}
    return OrderOut(order_id=o.id, status=o.status, status_message=STATUS_MESSAGES[o.status], restaurant_id=o.restaurant_id,  # type: ignore[arg-type]
                    restaurant_name=o.restaurant_name, items=_items(o), subtotal_inr=p.get("subtotal_inr", 0), delivery_fee_inr=p.get("delivery_fee_inr", 0),
                    platform_fee_inr=p.get("platform_fee_inr", 0), taxes_inr=p.get("taxes_inr", 0), total_inr=o.total_inr, eta_min=o.eta_min,
                    eta_remaining_min=remaining, progress_pct=pct, placed_at=o.placed_at.isoformat() + "Z",
                    timeline=[TimelineEntry(status=e.status, at=e.at.isoformat() + "Z") for e in evs],  # type: ignore[arg-type]
                    cancellable=o.status in CANCELLABLE, delivery_address=o.address)


def place(db: Session, user: User, confirmation_id: str | None, acknowledged_total_inr: int | None = None) -> OrderOut:
    if not confirmation_id or not str(confirmation_id).strip():
        raise ServiceError("CONFIRMATION_REQUIRED", "place_order needs the confirmation_id returned by preview_order.",
                           next_step="Call preview_order, show the preview to the user, and wait for their explicit yes.")
    prev = db.scalar(select(OrderPreview).where(OrderPreview.id == str(confirmation_id).strip(), OrderPreview.user_id == user.id))
    if prev is None:  # unknown id, or somebody else's: indistinguishable on purpose
        raise ServiceError("CONFIRMATION_INVALID", "That confirmation_id is not valid.", next_step="Call preview_order to get a fresh confirmation_id.")
    now = utcnow()
    if prev.consumed_at is not None:
        raise ServiceError("CONFIRMATION_ALREADY_USED", "That confirmation_id was already used to place an order.",
                           details={"order_id": prev.order_id}, next_step="Use track_order with that order_id. Do not place it again.")
    if prev.superseded_at is not None:
        raise ServiceError("CONFIRMATION_INVALID", "A newer preview replaced this confirmation_id.", next_step="Call preview_order again and use the new id.")
    if prev.expires_at <= now:
        raise ServiceError("CONFIRMATION_EXPIRED", "That confirmation_id has expired.", next_step="Call preview_order again, show the user the preview, and get a fresh yes.")
    snap = _validated_snapshot(db, user, prev.budget_inr if prev.budget_inr < user.budget_inr else None)
    v = snap.view
    if _cart_hash(v.restaurant_id, [i.model_dump() for i in v.items], v.total_inr) != prev.cart_hash:
        raise ServiceError("CART_CHANGED", "The cart (or its price) changed after the preview, so the confirmation no longer applies.",
                           next_step="Call preview_order again, show the user the new preview, and get a fresh yes.")
    if prev.requires_ack and acknowledged_total_inr != prev.total_inr:
        raise ServiceError("ACKNOWLEDGEMENT_REQUIRED",
                           f"This order is \u20b9{prev.total_inr}: above \u20b9{settings.high_value_threshold_inr} and/or over the user's \u20b9{prev.budget_inr} budget ({', '.join(prev.ack_reasons)}). "
                           "The user must explicitly accept the amount.",
                           details={"total_inr": prev.total_inr, "reasons": prev.ack_reasons},
                           next_step=f"Tell the user the total and why you are asking again, wait for an explicit yes, then call place_order again with the same confirmation_id and acknowledged_total_inr={prev.total_inr}. The confirmation_id is still valid.")
    won = db.execute(update(OrderPreview).where(OrderPreview.id == prev.id, OrderPreview.consumed_at.is_(None)).values(consumed_at=now))
    if won.rowcount != 1:  # lost a race with a concurrent place_order on the same id
        db.rollback()
        raise ServiceError("CONFIRMATION_ALREADY_USED", "That confirmation_id was already used to place an order.")
    oid = "TWG-" + "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
    p = prev.pricing or {}
    order = Order(id=oid, user_id=user.id, restaurant_id=prev.restaurant_id, restaurant_name=snap.restaurant.name, status="PLACED",
                  items=prev.items, pricing={k: v_ for k, v_ in p.items() if k.endswith("_inr")}, total_inr=prev.total_inr, eta_min=prev.eta_min,
                  distance_km=prev.distance_km, address=user.address or user.city, city=user.city, confirmation_id=prev.id, placed_at=now,
                  schedule=simulator.schedule_for(now, int(p.get("prep_min", 10)), int(p.get("travel_min", 10))))
    db.add(order)
    db.add(OrderEvent(order_id=oid, status="PLACED", at=now))
    g = groups.active(db, user)
    for u in (groups.members(db, g) if g else [user]):
        cart = cart_svc.get_cart(db, u)
        db.execute(CartItem.__table__.delete().where(CartItem.cart_id == cart.id))
        cart.restaurant_id, cart.updated_at = None, now
    if g:
        g.status, g.order_id = "placed", oid
    db.execute(update(OrderPreview).where(OrderPreview.id == prev.id).values(order_id=oid))
    db.commit()
    return to_out(db, order)


def _owned(db: Session, user: User, order_id: str | None) -> Order:
    if order_id:
        o = db.scalar(select(Order).where(Order.id == order_id.strip().upper(), Order.user_id == user.id))
    else:
        o = db.scalar(select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc()).limit(1))
    if o is None:  # same answer for "doesn't exist" and "belongs to someone else"
        raise ServiceError("NOT_FOUND", f"Order '{order_id}' was not found." if order_id else "You have no orders yet.", status=404)
    return o


def track(db: Session, user: User, order_id: str | None = None) -> OrderOut:
    o = _owned(db, user, order_id)
    if simulator.advance(db, o):
        try:
            db.commit()
        except StaleDataError:
            db.rollback()
            o = _owned(db, user, order_id)
    return to_out(db, o)


def cancel(db: Session, user: User, order_id: str, reason: str | None = None) -> CancelOut:
    for _ in range(2):
        o = _owned(db, user, order_id)
        simulator.advance(db, o)
        if o.status == "CANCELLED":
            return CancelOut(order_id=o.id, status="CANCELLED", message="This order was already cancelled.")
        if o.status not in CANCELLABLE:
            db.commit()
            raise ServiceError("NOT_CANCELLABLE", f"Order {o.id} is {o.status} and can no longer be cancelled (only PLACED or ACCEPTED orders can).",
                               details={"status": o.status}, next_step="Tell the user it is too late to cancel; they can track it with track_order.")
        now = utcnow()
        o.status, o.cancelled_at, o.cancel_reason = "CANCELLED", now, (reason or "")[:200] or "Cancelled by customer"
        db.add(OrderEvent(order_id=o.id, status="CANCELLED", at=now, note=o.cancel_reason))
        try:
            db.commit()
        except StaleDataError:  # the simulator moved it first: re-read and re-decide
            db.rollback()
            continue
        return CancelOut(order_id=o.id, status="CANCELLED", message="Order cancelled. You will not be charged.")
    raise ServiceError("NOT_CANCELLABLE", "The order moved on while cancelling; it can no longer be cancelled.")


def list_orders(db: Session, user: User, limit: int = 20) -> list[OrderOut]:
    orders = list(db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc()).limit(limit)))
    changed = False
    for o in orders:
        changed |= bool(simulator.advance(db, o))
    if changed:
        try:
            db.commit()
        except StaleDataError:
            db.rollback()
    return [to_out(db, o) for o in orders]
