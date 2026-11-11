"""Tests for reminder placeholder rendering after partial payments, DB types, and Alembic."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.domain.invoices import create_invoice, record_payment
from app.domain.reminders import (
    ReminderDraft,
    render_reminder_for_invoice,
    replace_unsent_reminders,
)
from app.models import Workspace
from app.security import verify_password
from app.time_utils import IST


def test_placeholder_rendering_updates_after_partial_payment(
    db_session: Session, workspace: Workspace
) -> None:
    today = date(2026, 11, 10)
    inv = create_invoice(
        db_session,
        workspace,
        client_name="Neha Verma",
        client_email="neha@client.in",
        description="SEO Audit",
        base_amount="100000",
        gst_rate="18",
        tds_rate="0",
        issue_date=today,
        due_date=date(2026, 11, 20),
        reminders=[
            ReminderDraft(
                offset_days=-2,
                subject="Invoice {invoice_number} due {due_date}",
                body=(
                    "Hi {client_name}, {business_name} reminder for {invoice_number}. "
                    "Balance due: {amount_due} (note: {keep_literal}). Pay at {pay_link}"
                ),
            )
        ],
        today=today,
    )
    db_session.commit()

    rem = inv.reminders[0]
    subj1, body1 = render_reminder_for_invoice(rem, inv, workspace, "https://collectflow.app")
    assert subj1 == "Invoice CF-0001 due 20 Nov 2026"
    assert "₹1,18,000" in body1
    assert f"https://collectflow.app/pay/{inv.public_token}" in body1
    assert "{keep_literal}" in body1

    # Record a partial payment of ₹48,000 -> remaining balance ₹70,000
    record_payment(db_session, inv, amount="48000", paid_on=today, today=today)
    db_session.commit()

    _, body2 = render_reminder_for_invoice(rem, inv, workspace, "https://collectflow.app")
    assert "₹70,000" in body2
    assert "₹1,18,000" not in body2


def test_replace_unsent_reminders_preserves_sent_history(
    db_session: Session, workspace: Workspace
) -> None:
    today = date(2026, 11, 10)
    inv = create_invoice(
        db_session,
        workspace,
        client_name="Orion Tech",
        client_email="ap@orion.in",
        description="Cloud setup",
        base_amount="25000",
        issue_date=today,
        due_date=date(2026, 11, 20),
        reminders=[
            ReminderDraft(offset_days=-3, subject="S1", body="B1 {pay_link}"),
            ReminderDraft(offset_days=0, subject="S2", body="B2 {pay_link}"),
        ],
        today=today,
    )
    inv.reminders[0].status = "sent"
    db_session.commit()

    replace_unsent_reminders(
        db_session,
        inv,
        [
            ReminderDraft(offset_days=1, subject="New S1", body="New B1 {pay_link}"),
            ReminderDraft(offset_days=7, subject="New S2", body="New B2 {pay_link}"),
        ],
        actor="claude",
        today=today,
    )
    db_session.commit()
    db_session.refresh(inv)

    statuses = [(r.offset_days, r.status, r.subject) for r in inv.reminders]
    assert statuses == [
        (-3, "sent", "S1"),
        (1, "scheduled", "New S1"),
        (7, "scheduled", "New S2"),
    ]


def test_db_decimal_types_timezone_and_password_hash(
    db_session: Session, workspace: Workspace
) -> None:
    assert workspace.created_at.tzinfo is not None
    assert str(workspace.created_at.tzinfo) == str(IST)
    assert len(workspace.mcp_token) >= 32
    assert verify_password("secret-pass-123", workspace.password_hash) is True
    assert verify_password("wrong", workspace.password_hash) is False

    inv = create_invoice(
        db_session,
        workspace,
        client_name="Type Check Co",
        client_email="tc@example.com",
        description="Check Decimal persistence",
        base_amount="12345.67",
        issue_date=date(2026, 11, 10),
        due_date=date(2026, 11, 20),
        today=date(2026, 11, 10),
    )
    db_session.commit()
    db_session.expire_all()

    loaded = db_session.get(type(inv), inv.id)
    assert loaded is not None
    assert isinstance(loaded.base_amount, Decimal)
    assert loaded.base_amount == Decimal("12345.67")
    assert isinstance(loaded.gst_rate, Decimal)
    assert loaded.gst_rate == Decimal("18.00")

    # Attempting to bind a float directly into ORM money column must fail
    loaded.base_amount = 100.5  # type: ignore[assignment]
    with pytest.raises(Exception, match="float is forbidden"):
        db_session.flush()
    db_session.rollback()


def test_alembic_upgrade_downgrade_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "alembic_roundtrip.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    cfg = Config("alembic.ini")
    cfg.attributes["database_url"] = db_url

    command.upgrade(cfg, "head")
    from app.db import create_engine_from_url

    engine = create_engine_from_url(db_url)
    tables = set(inspect(engine).get_table_names())
    assert {
        "workspaces",
        "invoices",
        "reminders",
        "payments",
        "audit_logs",
        "outbox_emails",
        "alembic_version",
    }.issubset(tables)
    engine.dispose()

    command.downgrade(cfg, "base")
    engine2 = create_engine_from_url(db_url)
    tables_after = set(inspect(engine2).get_table_names())
    assert "workspaces" not in tables_after
    assert "invoices" not in tables_after
    engine2.dispose()

    command.upgrade(cfg, "head")
