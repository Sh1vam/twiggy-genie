import os
import tempfile
from pathlib import Path

# Must run before any `app` import: point the app at a throw-away database and fast simulated time.
_TMP = tempfile.mkdtemp(prefix="twiggy-test-")
# set TEST_DATABASE_URL=postgresql://... to run the suite against Postgres (use a fresh, empty database)
os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL") or f"sqlite:///{Path(_TMP) / 'test.db'}"
os.environ.setdefault("SIM_SECONDS_PER_MIN", "0.02")
os.environ.setdefault("ENABLE_EVAL_TOKEN", "1")

import pytest  # noqa: E402
from sqlalchemy import or_, select  # noqa: E402

from app.db import SessionLocal, init_db  # noqa: E402
from app.models import Dish, Restaurant  # noqa: E402
from app.seed import seed_database  # noqa: E402
from app.services import auth  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _seeded():
    init_db()
    with SessionLocal() as db:
        seed_database(db, force=True)
    yield


@pytest.fixture()
def db():
    with SessionLocal() as s:
        yield s


@pytest.fixture()
def make_user(db):
    def _make(diet="nonveg", allergens=(), city="Bengaluru", budget=500):
        u, _tok = auth.create_eval_user(db, diet, list(allergens), city, budget)
        return u
    return _make


@pytest.fixture()
def find(db):
    """find('Masala Dosa', city='Bengaluru') -> (Dish, Restaurant) in an OPEN restaurant of that city."""
    def _find(name, city="Bengaluru", open_only=True, exact=True, nth=0):
        q = select(Dish, Restaurant).join(Restaurant, Restaurant.id == Dish.restaurant_id).where(Restaurant.city == city)
        # dataset names carry variants: "Masala Dosa", "Masala Dosa (Large)", ...
        q = q.where(or_(Dish.name == name, Dish.name.like(f"{name} (%"))) if exact else q.where(Dish.name.ilike(f"%{name}%"))
        if open_only:
            q = q.where(Restaurant.is_open.is_(True))
        rows = db.execute(q.order_by(Dish.id)).all()
        assert rows, f"no dish {name!r} in {city}"
        return rows[nth][0], rows[nth][1]
    return _find


@pytest.fixture(scope="session")
def srv(_seeded):
    from app.main import app
    from tests.helpers import LiveServer
    server = LiveServer(app).start()
    yield server
    server.stop()
