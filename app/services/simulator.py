"""Order lifecycle simulator: PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED.

Time-driven and *lazy*: each order stores the due time of every stage, and `advance()` moves it forward
to wherever the clock says it should be. It runs on every read (track, list, the live stream), so there is no
background process to keep alive: the state is right even on serverless, where nothing runs between requests.
One simulated minute = `settings.sim_seconds_per_minute` real seconds (60 = real time).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, select

from ..config import settings
from ..db import SessionLocal
from ..models import ApiToken, Order, OrderEvent, OrderPreview, User, utcnow

STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
TERMINAL = ("DELIVERED", "CANCELLED")


def schedule_for(placed_at: datetime, prep_min: int, travel_min: int) -> dict[str, str]:
    spm = settings.sim_seconds_per_minute
    out_for_delivery = max(prep_min, 3)
    offsets = {"ACCEPTED": 1, "PREPARING": 2, "OUT_FOR_DELIVERY": out_for_delivery, "DELIVERED": out_for_delivery + travel_min}
    return {k: (placed_at + timedelta(seconds=v * spm)).isoformat() for k, v in offsets.items()}


def advance(db, order: Order, now: datetime | None = None) -> list[OrderEvent]:
    """Move `order` to the stage the clock says it is in. Caller commits."""
    if order.status in TERMINAL:
        return []
    now = now or utcnow()
    new: list[OrderEvent] = []
    for stage in STAGES[STAGES.index(order.status) + 1:]:
        due = datetime.fromisoformat(order.schedule[stage])
        if due > now:
            break
        order.status = stage
        ev = OrderEvent(order_id=order.id, status=stage, at=due)
        db.add(ev)
        new.append(ev)
        if stage == "DELIVERED":
            order.delivered_at = due
    return new


def cleanup_eval_users() -> int:
    """Throw-away accounts made by /api/eval/token are purged after `eval_token_ttl_hours`."""
    cutoff = utcnow() - timedelta(hours=settings.eval_token_ttl_hours)
    with SessionLocal() as db:
        ids = list(db.scalars(select(User.id).where(User.is_eval.is_(True), User.created_at < cutoff)))
        if not ids:
            return 0
        db.execute(delete(OrderPreview).where(OrderPreview.user_id.in_(ids)))
        order_ids = list(db.scalars(select(Order.id).where(Order.user_id.in_(ids))))
        if order_ids:
            db.execute(delete(OrderEvent).where(OrderEvent.order_id.in_(order_ids)))
            db.execute(delete(Order).where(Order.id.in_(order_ids)))
        db.execute(delete(ApiToken).where(ApiToken.user_id.in_(ids)))
        from ..models import Cart, CartItem, ChatMessage, Conversation, UserMemory
        db.execute(delete(UserMemory).where(UserMemory.user_id.in_(ids)))
        cart_ids = list(db.scalars(select(Cart.id).where(Cart.user_id.in_(ids))))
        if cart_ids:
            db.execute(delete(CartItem).where(CartItem.cart_id.in_(cart_ids)))
            db.execute(delete(Cart).where(Cart.id.in_(cart_ids)))
        conv_ids = list(db.scalars(select(Conversation.id).where(Conversation.user_id.in_(ids))))
        if conv_ids:
            db.execute(delete(ChatMessage).where(ChatMessage.conversation_id.in_(conv_ids)))
            db.execute(delete(Conversation).where(Conversation.id.in_(conv_ids)))
        db.execute(delete(User).where(User.id.in_(ids)))
        db.commit()
        return len(ids)
