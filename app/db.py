from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    kw: dict = {}
    if url.startswith("sqlite"):
        kw["connect_args"] = {"check_same_thread": False, "timeout": 30}
    else:
        kw.update(pool_pre_ping=True, pool_size=3, max_overflow=7, pool_recycle=300)   # each serverless instance has its own
        if url.startswith("postgresql+psycopg"):
            # Neon's pooled endpoint is PgBouncer in transaction mode: server-side prepared statements don't survive it.
            kw["connect_args"] = {"prepare_threshold": None}
    eng = create_engine(url, **kw)
    if url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _pragmas(conn, _rec):  # WAL = readers don't block the single writer
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
    return eng


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def init_db() -> None:
    from . import models  # noqa: F401  (register tables)
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":   # two instances starting together must not race on CREATE TABLE
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('twiggy-ddl'))"))
        Base.metadata.create_all(conn)


@contextmanager
def session_scope():
    """Plain unit-of-work. Services call db.commit() themselves on success; an exception discards the work."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
