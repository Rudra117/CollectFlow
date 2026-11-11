"""Shared pytest fixtures for CollectFlow tests."""

from __future__ import annotations

from pathlib import Path
from typing import Generator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session, sessionmaker

from app.db import create_engine_from_url
from app.models import Workspace
from app.security import generate_mcp_token, hash_password


@pytest.fixture()
def db_session(tmp_path: Path) -> Generator[Session, None, None]:
    """Create a fresh SQLite DB migrated with Alembic for each test."""
    db_path = tmp_path / "test_collectflow.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.attributes["database_url"] = db_url
    command.upgrade(alembic_cfg, "head")

    engine = create_engine_from_url(db_url)
    SessionLocal = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def workspace(db_session: Session) -> Workspace:
    """Create a standard non-demo freelancer workspace."""
    ws = Workspace(
        name="PixelCraft Studio",
        owner_username="arjun",
        password_hash=hash_password("secret-pass-123"),
        mcp_token=generate_mcp_token(),
        business_name="PixelCraft Design LLP",
        gstin="27AABCU9603R1ZM",
        upi_id="pixelcraft@icici",
        sender_email="billing@pixelcraft.in",
        sandbox_mode=False,
        is_demo=False,
    )
    db_session.add(ws)
    db_session.commit()
    db_session.refresh(ws)
    return ws
