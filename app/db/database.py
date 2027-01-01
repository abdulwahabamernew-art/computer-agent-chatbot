from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

db_url = settings.normalized_database_url
connect_args = {"check_same_thread": False} if db_url.startswith("sqlite") else {}

engine = create_engine(
    db_url,
    connect_args=connect_args,
    pool_pre_ping=True,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def _ensure_optional_columns() -> None:
    """Safely add newly introduced optional columns to existing tables (SQLite & PostgreSQL)."""
    try:
        cols = {c["name"] for c in inspect(engine).get_columns("products")}
    except Exception:
        return
    if "image_url" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE products ADD COLUMN image_url VARCHAR(500) DEFAULT ''"))


def init_db() -> None:
    from app.db import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    _ensure_optional_columns()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
