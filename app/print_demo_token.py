"""CLI helper to print (and ensure) the demo workspace MCP URL."""

from __future__ import annotations

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select

from app.config import get_settings
from app.db import get_engine, get_session_factory
from app.models import Workspace
from app.security import generate_mcp_token, hash_password


def ensure_demo_workspace_url() -> str:
    """Ensure the demo workspace exists in the configured database and return its MCP URL."""
    settings = get_settings()
    engine = get_engine()
    if "workspaces" not in inspect(engine).get_table_names():
        cfg = Config("alembic.ini")
        cfg.attributes["database_url"] = settings.normalized_database_url
        command.upgrade(cfg, "head")

    SessionFactory = get_session_factory()
    with SessionFactory() as db:
        ws = db.scalar(
            select(Workspace).where(Workspace.owner_username == "demo")
        )
        if ws is None:
            ws = Workspace(
                name="Demo Studio",
                owner_username="demo",
                password_hash=hash_password("demo-collectflow"),
                mcp_token=generate_mcp_token(),
                business_name="Studio Kora Design LLP",
                gstin="99DEMOX0000X1Z5",
                upi_id="demo@upi",
                sender_email="billing@studiokora.in",
                sandbox_mode=True,
                is_demo=True,
            )
            db.add(ws)
            db.commit()
            db.refresh(ws)

        return f"{settings.resolved_public_base_url.rstrip('/')}/mcp/{ws.mcp_token}"


def main() -> None:
    print(ensure_demo_workspace_url())


if __name__ == "__main__":
    main()
