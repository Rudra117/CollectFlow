"""Tests for Item 3 reminder engine: idempotency, skips, partial balance, retries, and Settings trigger."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from starlette.testclient import TestClient

from app.config import get_settings
from app.db import get_session_factory, reset_db_globals
from app.domain.invoices import (
    cancel_invoice,
    create_invoice,
    mark_invoice_paid,
    record_payment,
    update_invoice,
)
from app.domain.reminders import ReminderDraft
from app.main import create_app
from app.models import AuditLog, Invoice, OutboxEmail, Workspace
from app.scheduler import run_due_reminders
from app.security import generate_mcp_token, hash_password
from app.time_utils import today_ist


@pytest.fixture()
def sched_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    db_path = tmp_path / "sched_test.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://collectflow.example")
    monkeypatch.setenv("SESSION_SECRET", "test-scheduler-secret-key-123")
    get_settings.cache_clear()
    reset_db_globals()

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.attributes["database_url"] = db_url
    command.upgrade(alembic_cfg, "head")

    SessionFactory = get_session_factory()
    with SessionFactory() as db:
        demo_ws = Workspace(
            name="Demo Studio",
            owner_username="demo",
            password_hash=hash_password("demo-collectflow"),
            mcp_token=generate_mcp_token(),
            business_name="Studio Kora Demo",
            upi_id="demo@upi",
            sender_email="billing@studiokora.in",
            sandbox_mode=True,
            is_demo=True,
        )
        prod_ws = Workspace(
            name="Live Studio",
            owner_username="liveowner",
            password_hash=hash_password("live-pass-123"),
            mcp_token=generate_mcp_token(),
            business_name="Live Studio LLP",
            upi_id="live@upi",
            sender_email="billing@livestudio.in",
            sandbox_mode=False,
            is_demo=False,
        )
        db.add_all([demo_ws, prod_ws])
        db.commit()
        db.refresh(demo_ws)
        db.refresh(prod_ws)
        demo_id = demo_ws.id
        prod_id = prod_ws.id

    try:
        yield {
            "session_factory": SessionFactory,
            "demo_id": demo_id,
            "prod_id": prod_id,
        }
    finally:
        reset_db_globals()
        get_settings.cache_clear()


def test_reminder_engine_sends_due_skips_inactive_idempotent_and_renders_partial(
    sched_env: dict,
) -> None:
    today = today_ist()
    SessionFactory = sched_env["session_factory"]

    with SessionFactory() as db:
        ws = db.get(Workspace, sched_env["demo_id"])
        assert ws is not None

        # 1. Due today + partial payment (₹10,000 + 18% GST = ₹11,800, pay ₹5,000 -> ₹6,800 due)
        inv_due = create_invoice(
            db,
            ws,
            client_name="Due Client",
            client_email="due@client.in",
            description="Sprint",
            base_amount="10000",
            due_date=today + timedelta(days=2),
            reminders=[
                ReminderDraft(
                    offset_days=-2,  # Due today!
                    subject="Reminder {invoice_number}",
                    body="Please pay {amount_due} via {pay_link}",
                ),
                ReminderDraft(
                    offset_days=5,  # Future (due + 5d) -> must NOT send yet
                    subject="Follow-up {invoice_number}",
                    body="Overdue {amount_due}: {pay_link}",
                ),
            ],
            today=today,
        )
        record_payment(db, inv_due, amount="5000", paid_on=today, today=today)

        # 2. Paid invoice -> due reminder must be skipped
        inv_paid = create_invoice(
            db,
            ws,
            client_name="Paid Client",
            client_email="paid@client.in",
            description="Paid work",
            base_amount="10000",
            due_date=today,
            reminders=[
                ReminderDraft(offset_days=0, subject="S", body="Pay {pay_link}"),
            ],
            today=today,
        )
        mark_invoice_paid(db, inv_paid, today=today)

        # 3. Paused invoice -> must NOT send
        inv_paused = create_invoice(
            db,
            ws,
            client_name="Paused Client",
            client_email="paused@client.in",
            description="Paused work",
            base_amount="10000",
            due_date=today,
            reminders=[
                ReminderDraft(offset_days=0, subject="S", body="Pay {pay_link}"),
            ],
            today=today,
        )
        update_invoice(db, inv_paused, reminders_paused=True, today=today)

        # 4. Cancelled invoice -> skipped
        inv_cancelled = create_invoice(
            db,
            ws,
            client_name="Cancelled Client",
            client_email="cancel@client.in",
            description="Cancelled work",
            base_amount="10000",
            due_date=today,
            reminders=[
                ReminderDraft(offset_days=0, subject="S", body="Pay {pay_link}"),
            ],
            today=today,
        )
        cancel_invoice(db, inv_cancelled)
        db.commit()

    # First run: sends ONLY the 1 due reminder for inv_due with ₹6,800 balance
    with SessionFactory() as db:
        res1 = run_due_reminders(db, workspace_id=sched_env["demo_id"])
        assert res1["sent"] == 1
        assert res1["failed"] == 0

        outbox = db.scalars(
            select(OutboxEmail).where(OutboxEmail.workspace_id == sched_env["demo_id"])
        ).all()
        assert len(outbox) == 1
        assert outbox[0].to_email == "due@client.in"
        assert outbox[0].kind == "reminder"
        assert outbox[0].delivery_mode == "sandbox"
        assert outbox[0].reminder_offset_days == -2
        assert "₹6,800" in outbox[0].body
        assert "https://collectflow.example/pay/" in outbox[0].body

    # Second run immediately after: idempotent -> sends 0!
    with SessionFactory() as db:
        res2 = run_due_reminders(db, workspace_id=sched_env["demo_id"])
        assert res2["sent"] == 0
        outbox_count = len(
            db.scalars(
                select(OutboxEmail).where(OutboxEmail.workspace_id == sched_env["demo_id"])
            ).all()
        )
        assert outbox_count == 1


def test_reminder_retries_3_times_then_fails_and_settings_button(
    sched_env: dict,
) -> None:
    today = today_ist()
    SessionFactory = sched_env["session_factory"]

    with SessionFactory() as db:
        prod_ws = db.get(Workspace, sched_env["prod_id"])
        assert prod_ws is not None
        inv_prod = create_invoice(
            db,
            prod_ws,
            client_name="NonSandbox Client",
            client_email="ap@nonsandbox.in",
            description="Retainer",
            base_amount="10000",
            due_date=today,
            reminders=[
                ReminderDraft(offset_days=0, subject="Due {invoice_number}", body="Pay {pay_link}"),
            ],
            today=today,
        )
        prod_inv_id = inv_prod.id

        demo_ws = db.get(Workspace, sched_env["demo_id"])
        assert demo_ws is not None
        create_invoice(
            db,
            demo_ws,
            client_name="Demo Trigger Client",
            client_email="ap@demotrigger.in",
            description="Design",
            base_amount="15000",
            due_date=today,
            reminders=[
                ReminderDraft(offset_days=0, subject="Due today", body="Pay {pay_link}"),
            ],
            today=today,
        )
        db.commit()

    # Non-sandbox workspace: SMTP disabled -> retries 3 times then marks 'failed'
    with SessionFactory() as db:
        for expected_retry in (1, 2):
            res = run_due_reminders(db, workspace_id=sched_env["prod_id"])
            assert res["sent"] == 0
            assert res["failed"] == 0
            inv_loaded = db.get(Invoice, prod_inv_id)
            assert inv_loaded is not None
            assert inv_loaded.reminders[0].status == "scheduled"
            assert inv_loaded.reminders[0].retry_count == expected_retry

        # 3rd attempt marks failed with clear SMTP disabled error
        res3 = run_due_reminders(db, workspace_id=sched_env["prod_id"])
        assert res3["failed"] == 1
        inv_loaded = db.get(Invoice, prod_inv_id)
        assert inv_loaded is not None
        assert inv_loaded.reminders[0].status == "failed"
        assert inv_loaded.reminders[0].retry_count == 3
        assert "SMTP delivery is disabled" in (inv_loaded.reminders[0].error or "")
        actions = [
            log.action
            for log in db.scalars(
                select(AuditLog).where(AuditLog.invoice_id == prod_inv_id)
            ).all()
        ]
        assert "reminder_retry_scheduled" in actions
        assert "reminder_failed" in actions

    # Settings "Run reminders now" button triggers due reminder for demo workspace
    app = create_app()
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=True) as client:
        login = client.post(
            "/login",
            data={"username": "demo", "password": "demo-collectflow"},
            follow_redirects=False,
        )
        assert login.status_code == 303
        run_resp = client.post("/settings/run-reminders")
        assert run_resp.status_code == 200
        assert "1 reminders sent to Outbox" in run_resp.text
        assert "1 reminders sent to Outbox" in run_resp.headers.get("HX-Trigger", "")


def test_demo_clock_end_to_end_with_mcp_and_reset(sched_env: dict) -> None:
    today = today_ist()
    due_dt = (today + timedelta(days=5)).isoformat()
    SessionFactory = sched_env["session_factory"]

    with SessionFactory() as db:
        demo_ws = db.get(Workspace, sched_env["demo_id"])
        assert demo_ws is not None
        mcp_token = demo_ws.mcp_token

    app = create_app()
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=True) as client:
        # 1. Create an invoice due in 5 days via the real MCP endpoint
        mcp_resp = client.post(
            f"/mcp/{mcp_token}",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "create_invoice",
                    "arguments": {
                        "client_name": "Clock Test Client",
                        "client_email": "clock@client.in",
                        "description": "Demo Clock E2E",
                        "base_amount": "20000",
                        "due_date": due_dt,
                        "reminders": [
                            {"offset_days": -2, "subject": "Before due", "body": "Pay {amount_due} at {pay_link}"},
                            {"offset_days": 0, "subject": "Due today", "body": "Pay {amount_due} at {pay_link}"},
                            {"offset_days": 1, "subject": "Past due", "body": "Pay {amount_due} at {pay_link}"},
                            {"offset_days": 10, "subject": "Final notice", "body": "Pay {amount_due} at {pay_link}"},
                        ],
                    },
                },
            },
        )
        assert mcp_resp.status_code == 200
        assert "CF-0001" in mcp_resp.text

        # 2. Sign in and advance demo clock +1 day then +7 days (total +8d -> past 5d due date!)
        assert client.post(
            "/login",
            data={"username": "demo", "password": "demo-collectflow"},
            follow_redirects=False,
        ).status_code == 303

        r_p1 = client.post("/settings/demo-clock", data={"action": "add", "delta": "1"})
        assert r_p1.status_code == 200
        assert "Simulated date:" in r_p1.text

        r_p7 = client.post("/settings/demo-clock", data={"action": "add", "delta": "7"})
        assert r_p7.status_code == 200
        sim_expected = (today + timedelta(days=8)).strftime("%d %b %Y")
        assert f"Simulated date: {sim_expected}" in r_p7.text

        # 3. Run reminders now -> 3 due reminders (-2, 0, +1) go to Outbox; +10 stays scheduled; CF-0001 is overdue
        r_run = client.post("/settings/run-reminders")
        assert r_run.status_code == 200
        assert "3 reminders sent to Outbox" in r_run.text

        outbox_html = client.get("/outbox").text
        assert outbox_html.count("clock@client.in") == 3
        assert "Before due" in outbox_html
        assert "Past due" in outbox_html
        assert "Final notice" not in outbox_html

        detail_html = client.get("/invoices/CF-0001").text
        assert "Overdue" in detail_html
        assert "Reminder Sent Outbox" in detail_html

        # 4. Reset clock clears simulated date chip
        r_clk_reset = client.post("/settings/demo-clock", data={"action": "reset", "delta": "0"})
        assert r_clk_reset.status_code == 200
        assert "Simulated date:" not in r_clk_reset.text

        # 5. Advance +1 day again, then Reset demo data -> also resets demo_day_offset to 0
        client.post("/settings/demo-clock", data={"action": "add", "delta": "1"})
        client.post("/settings/reset-demo")
        dash_html = client.get("/dashboard").text
        assert "Simulated date:" not in dash_html
