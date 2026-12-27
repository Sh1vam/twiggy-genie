"""REST API: auth, profile, catalogue, cart, orders, eval token, SSE stream. Thin adapters over app.services."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal, get_db
from .errors import ServiceError
from .models import User
from .schemas import (CancelOut, CartView, EvalTokenIn, LoginIn, MenuResult, OrderOut, OrderPreviewOut, ProfilePatch, ProfileView,
                      SearchResult, SignupIn)
from .security import RateLimiter
from .services import auth, catalog, groups, memory, orders, profile, reset, simulator
from .services import cart as cart_svc

log = logging.getLogger("twiggy.api")
router = APIRouter(prefix="/api")
_last_cleanup = 0.0
_eval_limiter = RateLimiter(settings.eval_rate_per_min)
_auth_limiter = RateLimiter(settings.auth_rate_per_min)


def bearer_token(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h.lower().startswith("bearer ") else None


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    u = auth.user_for_token(db, bearer_token(request))
    if u is None:
        raise ServiceError("UNAUTHENTICATED", "Missing or invalid bearer token.", status=401)
    return u


def stream_user(request: Request) -> User:
    """For long-lived responses: authenticate, then release the DB connection at once. (A `yield` dependency such as
    get_db stays open until the stream ends, so a few open tabs would exhaust the connection pool.)"""
    with SessionLocal() as db:
        u = auth.user_for_token(db, bearer_token(request))
    if u is None:
        raise ServiceError("UNAUTHENTICATED", "Missing or invalid bearer token.", status=401)
    return u


def client_ip(request: Request) -> str:
    return request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "?")


def limit_auth(request: Request) -> None:
    if not _auth_limiter.allow(client_ip(request)):
        raise ServiceError("RATE_LIMITED", "Too many attempts. Try again in a minute.", status=429)


def public_base(request: Request) -> str:
    """The URL the outside world uses. Behind a proxy (Vercel, Render) the app itself sees plain http."""
    if settings.public_base_url:
        return settings.public_base_url
    h = request.headers
    proto = h.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    return f"{proto}://{h.get('x-forwarded-host') or h.get('host') or request.url.netloc}"


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ------------------------------------------------------------------ meta / auth / profile
@router.get("/meta")
def meta(request: Request, db: Session = Depends(get_db)):
    base = public_base(request)
    return {"cities": auth.known_cities(db), "llm_configured": settings.llm_configured, "llm_model": settings.llm_model if settings.llm_configured else None,
            "mcp_url": f"{base}/mcp", "sim_seconds_per_minute": settings.sim_seconds_per_minute,
            "high_value_threshold_inr": settings.high_value_threshold_inr, "demo_enabled": settings.enable_eval_token}


@router.post("/auth/signup", dependencies=[Depends(limit_auth)])
def signup(body: SignupIn, db: Session = Depends(get_db)):
    u = auth.signup(db, body.email, body.password, body)
    return {"token": auth.issue_session_token(db, u), "profile": profile.profile_view(db, u)}


@router.post("/auth/login", dependencies=[Depends(limit_auth)])
def login(body: LoginIn, db: Session = Depends(get_db)):
    u = auth.login(db, body.email, body.password)
    return {"token": auth.issue_session_token(db, u), "profile": profile.profile_view(db, u)}


@router.post("/auth/logout")
def logout(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"revoked": auth.revoke_token(db, user, plain=bearer_token(request))}


@router.get("/me", response_model=ProfileView)
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return profile.profile_view(db, user)


@router.patch("/me", response_model=ProfileView)
def patch_me(body: ProfilePatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return profile.profile_view(db, auth.update_profile(db, user, body))


class TokenLabel(BaseModel):
    label: str = "assistant"


@router.post("/me/mcp-tokens")
def create_mcp_token(body: TokenLabel, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    base = public_base(request)
    return {"token": auth.issue_mcp_token(db, user, body.label), "mcp_url": f"{base}/mcp",
            "note": "Shown once. Send it as 'Authorization: Bearer <token>' to the MCP URL."}


@router.get("/me/mcp-tokens")
def list_mcp_tokens(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"tokens": auth.list_tokens(db, user)}


@router.delete("/me/mcp-tokens/{token_id}")
def delete_mcp_token(token_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"revoked": auth.revoke_token(db, user, token_id=token_id)}


# ------------------------------------------------------------------ catalogue
@router.get("/restaurants", response_model=SearchResult)
def restaurants(query: Optional[str] = None, cuisine: Optional[str] = None, veg_only: bool = False, jain_only: bool = False,
                max_price_inr: Optional[int] = None, min_price_inr: Optional[int] = None, min_rating: Optional[float] = None,
                max_eta_min: Optional[int] = None, min_spice: Optional[int] = None, max_spice: Optional[int] = None,
                category: Optional[str] = None, sort_by: str = "relevance", limit: int = 5, dishes_per_restaurant: int = 3,
                include_closed: bool = False, max_total_inr: Optional[int] = None, quantity: int = 1,
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    return catalog.search(db, user, query=query, cuisine=cuisine, veg_only=veg_only, jain_only=jain_only, max_price_inr=max_price_inr,
                          min_price_inr=min_price_inr, min_rating=min_rating, max_eta_min=max_eta_min, min_spice=min_spice,
                          max_spice=max_spice, category=category, sort_by=sort_by, limit=limit,
                          dishes_per_restaurant=dishes_per_restaurant, include_closed=include_closed,
                          max_total_inr=max_total_inr, quantity=quantity)


@router.get("/restaurants/{restaurant_id}/menu", response_model=MenuResult)
def menu(restaurant_id: str, query: Optional[str] = None, category: Optional[str] = None, veg_only: bool = False,
         max_price_inr: Optional[int] = None, min_spice: Optional[int] = None, max_spice: Optional[int] = None, limit: int = 40,
         user: User = Depends(current_user), db: Session = Depends(get_db)):
    return catalog.get_menu(db, user, restaurant_id, query=query, category=category, veg_only=veg_only, max_price_inr=max_price_inr,
                            min_spice=min_spice, max_spice=max_spice, limit=limit)


# ------------------------------------------------------------------ cart
class AddItem(BaseModel):
    dish_id: str
    quantity: int = 1
    replace_cart: bool = False


class SetQty(BaseModel):
    quantity: int


@router.get("/cart", response_model=CartView)
def get_cart(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return cart_svc.view(db, user)


@router.post("/cart/items", response_model=CartView)
def add_item(body: AddItem, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return cart_svc.add_item(db, user, body.dish_id, body.quantity, body.replace_cart)


@router.patch("/cart/items/{dish_id}", response_model=CartView)
def set_item(dish_id: str, body: SetQty, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return cart_svc.set_quantity(db, user, dish_id, body.quantity)


@router.delete("/cart", response_model=CartView)
def clear_cart(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return cart_svc.clear(db, user)


# ------------------------------------------------------------------ orders
class PreviewIn(BaseModel):
    budget_inr: Optional[int] = None


class PlaceIn(BaseModel):
    confirmation_id: Optional[str] = None
    acknowledged_total_inr: Optional[int] = None


class CancelIn(BaseModel):
    reason: Optional[str] = None


@router.post("/orders/preview", response_model=OrderPreviewOut)
def preview(body: PreviewIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return orders.preview(db, user, body.budget_inr)


@router.post("/orders", response_model=OrderOut)
def place(body: PlaceIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return orders.place(db, user, body.confirmation_id, body.acknowledged_total_inr)


@router.get("/orders", response_model=list[OrderOut])
def list_orders(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return orders.list_orders(db, user)


@router.get("/orders/{order_id}", response_model=OrderOut)
def get_order(order_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return orders.track(db, user, order_id)


@router.post("/orders/{order_id}/cancel", response_model=CancelOut)
def cancel_order(order_id: str, body: CancelIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return orders.cancel(db, user, order_id, body.reason)


# ------------------------------------------------------------------ forgot password
class ForgotIn(BaseModel):
    email: str = Field(max_length=255)


class ResetIn(ForgotIn):
    code: str = Field(max_length=20)
    password: str = Field(min_length=8, max_length=200)


@router.post("/auth/forgot", dependencies=[Depends(limit_auth)])
def forgot(body: ForgotIn, db: Session = Depends(get_db)):
    reset.request_code(db, body.email)
    return {"message": "If that email has an account, a reset code is on its way."}


@router.post("/auth/reset", dependencies=[Depends(limit_auth)])
def reset_password(body: ResetIn, db: Session = Depends(get_db)):
    u = reset.reset(db, body.email, body.code, body.password)
    return {"token": auth.issue_session_token(db, u)}


# ------------------------------------------------------------------ group orders
class JoinIn(BaseModel):
    code: str = Field(max_length=12)


_join_limiter = RateLimiter(10)


@router.get("/group")
def group_view(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"group": groups.view(db, user)}


@router.post("/group")
def group_create(user: User = Depends(current_user), db: Session = Depends(get_db)):
    groups.create(db, user)
    return {"group": groups.view(db, user)}


@router.post("/group/join")
def group_join(body: JoinIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not _join_limiter.allow(user.id):
        raise ServiceError("RATE_LIMITED", "Too many attempts. Try again in a minute.", status=429)
    groups.join(db, user, body.code)
    return {"group": groups.view(db, user)}


@router.delete("/group")
def group_leave(user: User = Depends(current_user), db: Session = Depends(get_db)):
    groups.leave(db, user)
    return {"group": None}


# ------------------------------------------------------------------ eval contract
@router.post("/eval/token")
def eval_token(body: EvalTokenIn, request: Request, db: Session = Depends(get_db)):
    """Contract used by the organisers' tests: create a fresh user with this profile and return a bearer token (also valid for /mcp)."""
    if not settings.enable_eval_token:
        raise ServiceError("DISABLED", "The eval token endpoint is disabled on this deployment.", status=403)
    if not _eval_limiter.allow(client_ip(request)):
        raise ServiceError("RATE_LIMITED", "Too many eval tokens requested; slow down.", status=429)
    _, token = auth.create_eval_user(db, body.diet, body.allergens, body.city, body.budget)
    _cleanup_old_eval_users()
    return {"token": token}


def _cleanup_old_eval_users() -> None:
    """Purge expired throw-away accounts, at most every 10 minutes per instance (there is no background worker)."""
    global _last_cleanup
    if time.monotonic() - _last_cleanup < 600:
        return
    _last_cleanup = time.monotonic()
    try:
        simulator.cleanup_eval_users()
    except Exception:   # housekeeping must never fail a request
        log.exception("eval user cleanup failed")


# ------------------------------------------------------------------ live events (cart + order tracking)
@router.get("/memory")
def memory_list(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """What Genie remembers about you. You can also just ask it, or say "forget ..."."""
    return {"notes": memory.notes(db, user.id)}


@router.delete("/memory")
def memory_clear(user: User = Depends(current_user), db: Session = Depends(get_db)):
    memory.handle(db, user.id, "forget everything")
    return {"notes": []}


def _live_state(user_id: str) -> tuple[dict, list[dict], dict | None]:
    with SessionLocal() as db:
        user = db.get(User, user_id)
        recent = orders.list_orders(db, user, limit=5)          # advances the order simulator
        return cart_svc.view(db, user).model_dump(), [o.model_dump() for o in recent], groups.view(db, user)


@router.get("/stream")
async def stream(request: Request, user: User = Depends(stream_user)):
    """Live cart and order updates (SSE). It reads the database instead of listening for in-process events, so it
    also sees changes made on another instance (say, Claude adding to the cart over /mcp while the web app is open).
    The response ends itself after STREAM_MAX_SECONDS and the browser reconnects: serverless-friendly."""
    uid = user.id

    async def gen():
        yield sse("hello", {"ok": True})
        sent_cart, sent, sent_group = None, {}, None
        deadline = time.monotonic() + settings.stream_max_s
        while not await request.is_disconnected():
            cart, recent, group = await asyncio.to_thread(_live_state, uid)
            if group != sent_group:
                sent_group = group
                yield sse("group", {"type": "group", "group": group})
            if cart != sent_cart:
                sent_cart = cart
                yield sse("cart", {"type": "cart", "cart": cart})
            for o in reversed(recent):
                key = (o["status"], o["eta_remaining_min"])
                if sent.get(o["order_id"]) != key:
                    sent[o["order_id"]] = key
                    yield sse("order", {"type": "order", "order": o})
            if time.monotonic() >= deadline:
                break
            active = any(o["status"] not in ("DELIVERED", "CANCELLED") for o in recent)
            await asyncio.sleep(min(1.5 if active else 4.0, max(deadline - time.monotonic(), 0.1)))
            yield ": keepalive\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
