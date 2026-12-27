from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import ServiceError
from ..models import ApiToken, Restaurant, User, new_id, utcnow
from ..schemas import ProfileIn, ProfilePatch
from ..security import hash_password, hash_token, new_token, verify_password
from . import safety

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DIET_ALIASES = {"veg": "veg", "vegetarian": "veg", "jain": "jain", "eggetarian": "eggetarian", "egg": "eggetarian", "ovo": "eggetarian",
                 "nonveg": "nonveg", "non-veg": "nonveg", "non_veg": "nonveg", "non veg": "nonveg", "nonvegetarian": "nonveg",
                 "non-vegetarian": "nonveg", "meat": "nonveg", "omnivore": "nonveg"}
_CITY_GROUPS = [{"bengaluru", "bangalore", "blr"}, {"mumbai", "bombay"}, {"delhi", "new delhi", "ncr", "delhi ncr"},
                {"chennai", "madras"}, {"pune", "poona"}, {"hyderabad", "hyd"}, {"kolkata", "calcutta"}, {"gurugram", "gurgaon"}]
_DUMMY_HASH = hash_password("not-a-real-password")


def known_cities(db: Session) -> list[str]:
    return sorted(set(db.scalars(select(Restaurant.city))))


def canon_city(db: Session, raw: str | None) -> str:
    cities = known_cities(db)
    if not cities:
        raise ServiceError("NO_DATA", "The catalogue is empty.", status=503)
    if raw is None or not str(raw).strip():
        return cities[0]
    k = str(raw).strip().lower()
    by_lower = {c.lower(): c for c in cities}
    if k in by_lower:
        return by_lower[k]
    for g in _CITY_GROUPS:
        if k in g:
            for c in cities:
                if c.lower() in g:
                    return c
    raise ServiceError("VALIDATION", f"We don't deliver in '{raw}' yet.", status=422, details={"valid_cities": cities})


def canon_diet(raw: str | None) -> str:
    k = (raw or "nonveg").strip().lower()
    if k not in _DIET_ALIASES:
        raise ServiceError("VALIDATION", f"Unknown diet '{raw}'. Use veg, jain, eggetarian or nonveg.", status=422)
    return _DIET_ALIASES[k]


def clean_allergens(raw) -> list[str]:
    out: list[str] = []
    for a in (raw or []):
        a = str(a).strip()
        if a and len(a) <= 40:
            out.append(a)
    return sorted(safety.canon_allergens(out))


def _issue(db: Session, user_id: str, kind: str, label: str, ttl: timedelta | None) -> str:
    plain = new_token()
    db.add(ApiToken(user_id=user_id, token_hash=hash_token(plain), kind=kind, label=label[:80],
                    expires_at=(utcnow() + ttl) if ttl else None))
    return plain


def issue_session_token(db: Session, user: User) -> str:
    t = _issue(db, user.id, "session", "web", timedelta(days=settings.session_ttl_days))
    db.commit()
    return t


def issue_mcp_token(db: Session, user: User, label: str = "assistant") -> str:
    t = _issue(db, user.id, "mcp", label or "assistant", timedelta(days=settings.mcp_token_ttl_days))
    db.commit()
    return t


def signup(db: Session, email: str, password: str, p: ProfileIn) -> User:
    email = email.strip().lower()
    if not _EMAIL.match(email):
        raise ServiceError("VALIDATION", "That email address does not look valid.", status=422)
    if db.scalar(select(User).where(User.email == email)):
        raise ServiceError("EMAIL_TAKEN", "An account with this email already exists.", status=409)
    u = User(email=email, password_hash=hash_password(password), name=p.name.strip(), address=p.address.strip(), city=canon_city(db, p.city),
             lat=p.lat, lng=p.lng, diet=canon_diet(p.diet), allergens=clean_allergens(p.allergens), budget_inr=p.budget_inr)
    db.add(u)
    db.commit()
    return u


# Public test logins for reviewers (listed in the README on purpose). Not secrets: they hold nothing but demo orders.
DEMO_PASSWORD = "twiggy-demo-2026"
DEMO_USERS = (
    ("veg@demo.twiggy.app", "Asha (veg, peanut allergy)", "veg", ["peanuts"], "Bengaluru", 500),
    ("jain@demo.twiggy.app", "Jai (Jain)", "jain", [], "Mumbai", 600),
    ("nonveg@demo.twiggy.app", "Nikhil (non-veg, shellfish allergy)", "nonveg", ["shellfish"], "Chennai", 800),
)


def ensure_demo_users(db: Session) -> None:
    cities = known_cities(db)
    for email, name, diet, allergens, city, budget in DEMO_USERS:
        if db.scalar(select(User.id).where(User.email == email)):
            continue
        db.add(User(email=email, password_hash=hash_password(DEMO_PASSWORD), name=name, address=f"Demo address, {city}",
                    city=city if city in cities else cities[0], diet=diet, allergens=clean_allergens(allergens), budget_inr=budget))
        try:
            db.commit()
        except IntegrityError:   # another instance created it at the same moment
            db.rollback()


def login(db: Session, email: str, password: str) -> User:
    u = db.scalar(select(User).where(User.email == email.strip().lower()))
    ok = verify_password(password, u.password_hash if u else _DUMMY_HASH)  # same work whether or not the user exists
    if not u or not ok:
        raise ServiceError("INVALID_CREDENTIALS", "Wrong email or password.", status=401)
    return u


def user_for_token(db: Session, plain: str | None) -> User | None:
    if not plain:
        return None
    t = db.scalar(select(ApiToken).where(ApiToken.token_hash == hash_token(plain.strip())))
    now = utcnow()
    if not t or t.revoked_at is not None or (t.expires_at and t.expires_at < now):
        return None
    if t.last_used_at is None or (now - t.last_used_at).total_seconds() > 60:
        db.execute(update(ApiToken).where(ApiToken.id == t.id).values(last_used_at=now))
        db.commit()
    return db.get(User, t.user_id)


def revoke_token(db: Session, user: User, plain: str | None = None, token_id: str | None = None) -> bool:
    q = select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.revoked_at.is_(None))
    q = q.where(ApiToken.token_hash == hash_token(plain)) if plain else q.where(ApiToken.id == token_id)
    t = db.scalar(q)
    if not t:
        return False
    t.revoked_at = utcnow()
    db.commit()
    return True


def list_tokens(db: Session, user: User) -> list[dict]:
    rows = db.scalars(select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.kind == "mcp", ApiToken.revoked_at.is_(None)).order_by(ApiToken.created_at.desc()))
    return [{"id": t.id, "label": t.label, "created_at": t.created_at.isoformat() + "Z", "expires_at": t.expires_at.isoformat() + "Z" if t.expires_at else None,
             "last_used_at": t.last_used_at.isoformat() + "Z" if t.last_used_at else None} for t in rows]


def update_profile(db: Session, user: User, patch: ProfilePatch) -> User:
    d = patch.model_dump(exclude_unset=True)
    if "diet" in d and d["diet"] is not None:
        user.diet = canon_diet(d["diet"])
    if "allergens" in d and d["allergens"] is not None:
        user.allergens = clean_allergens(d["allergens"])
    if "city" in d and d["city"]:
        user.city = canon_city(db, d["city"])
    for f in ("name", "address", "budget_inr", "lat", "lng"):
        if f in d and d[f] is not None:
            setattr(user, f, d[f].strip() if isinstance(d[f], str) else d[f])
    db.commit()
    return user


def create_eval_user(db: Session, diet: str | None, allergens, city: str | None, budget) -> tuple[User, str]:
    try:
        b = int(round(float(budget))) if budget is not None else 500
    except (TypeError, ValueError):
        raise ServiceError("VALIDATION", "budget must be a number.", status=422)
    if not 1 <= b <= 1_000_000:
        raise ServiceError("VALIDATION", "budget out of range.", status=422)
    c = canon_city(db, city)
    uid = new_id()
    u = User(id=uid, email=f"eval-{uid[:12]}@eval.twiggy.local", password_hash=None, name="Eval user", city=c, address=f"Eval address, {c}",
             diet=canon_diet(diet), allergens=clean_allergens(allergens), budget_inr=b, is_eval=True)
    db.add(u)
    db.flush()
    tok = _issue(db, u.id, "eval", "eval", timedelta(hours=settings.eval_token_ttl_hours))
    db.commit()
    return u, tok
