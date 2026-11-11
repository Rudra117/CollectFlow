"""Database engine, session helpers, and custom SQLAlchemy column types."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Generator

from sqlalchemy import BigInteger, DateTime, Integer, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator

from app.config import get_settings
from app.time_utils import IST, to_ist

_TWO_PLACES = Decimal("0.01")


def _parse_strict_decimal(value: object, field_name: str) -> Decimal:
    """Parse value into Decimal while forbidding float."""
    if isinstance(value, float):
        raise TypeError(f"float is forbidden for {field_name}; use Decimal or str.")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, str)):
        try:
            d = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Invalid decimal value for {field_name}: {value!r}") from exc
    else:
        raise TypeError(f"Unsupported type for {field_name}: {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"Non-finite decimal value for {field_name}: {value!r}")
    return d


class PaiseDecimal(TypeDecorator):
    """Store monetary INR amounts as exact integer paise in SQL, returning Decimal."""

    impl = BigInteger
    cache_ok = True

    def process_bind_param(self, value: object, dialect) -> int | None:
        if value is None:
            return None
        d = _parse_strict_decimal(value, "money")
        quantized = d.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
        return int((quantized * 100).to_integral_value(rounding=ROUND_HALF_UP))

    def process_result_value(self, value: object, dialect) -> Decimal | None:
        if value is None:
            return None
        return (Decimal(int(value)) / Decimal(100)).quantize(_TWO_PLACES)


class RateDecimal(TypeDecorator):
    """Store percentage rates as exact hundredths of a percent in SQL, returning Decimal."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: object, dialect) -> int | None:
        if value is None:
            return None
        d = _parse_strict_decimal(value, "rate")
        quantized = d.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
        return int((quantized * 100).to_integral_value(rounding=ROUND_HALF_UP))

    def process_result_value(self, value: object, dialect) -> Decimal | None:
        if value is None:
            return None
        return (Decimal(int(value)) / Decimal(100)).quantize(_TWO_PLACES)


class TZDateTime(TypeDecorator):
    """Store UTC timestamps and consistently return Asia/Kolkata aware datetimes."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            aware = value.replace(tzinfo=IST)
        else:
            aware = value
        utc_dt = aware.astimezone(timezone.utc)
        if dialect.name == "sqlite":
            return utc_dt.replace(tzinfo=None)
        return utc_dt

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        return to_ist(value)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


def create_engine_from_url(database_url: str) -> Engine:
    """Create a configured SQLAlchemy engine for SQLite or PostgreSQL."""
    is_sqlite = database_url.startswith("sqlite")
    kwargs: dict[str, object] = {}
    if is_sqlite:
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_pre_ping"] = True

    engine = create_engine(database_url, **kwargs)

    if is_sqlite:
        is_memory = ":memory:" in database_url

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _conn_record) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON;")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.close()

    return engine


_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    """Return the singleton SQLAlchemy engine."""
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_engine_from_url(settings.normalized_database_url)
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    """Return the singleton sessionmaker."""
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(
            bind=get_engine(),
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
    return _SessionLocal


def reset_db_globals() -> None:
    """Reset cached engine/sessionmaker (useful in tests)."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped DB session."""
    SessionFactory = get_session_factory()
    db = SessionFactory()
    try:
        yield db
    finally:
        db.close()
