"""Idempotent demo workspace seed and reset script."""

from __future__ import annotations

from datetime import timedelta

from alembic import command
from alembic.config import Config
from sqlalchemy import delete, inspect, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_engine, get_session_factory
from app.domain.invoices import (
    cancel_invoice,
    create_invoice,
    record_payment,
)
from app.domain.reminders import ReminderDraft, render_reminder_for_invoice
from app.models import AuditLog, Invoice, OutboxEmail, Reminder, Workspace
from app.security import generate_mcp_token, hash_password
from app.time_utils import now_ist, today_ist


def get_or_create_demo_workspace(db: Session) -> Workspace:
    """Return the demo workspace, creating it if absent."""
    ws = db.scalar(select(Workspace).where(Workspace.owner_username == "demo"))
    if ws is None:
        ws = Workspace(
            name="Studio Kora Demo",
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
    return ws


def seed_demo_invoices(db: Session, ws: Workspace, *, reset: bool = False) -> int:
    """Populate 6 realistic demo invoices, payments, reminders, audit logs, and outbox previews."""
    existing_count = len(
        db.scalars(select(Invoice.id).where(Invoice.workspace_id == ws.id)).all()
    )
    if existing_count > 0 and not reset:
        return existing_count

    if reset:
        db.execute(delete(OutboxEmail).where(OutboxEmail.workspace_id == ws.id))
        db.execute(delete(Invoice).where(Invoice.workspace_id == ws.id))
        ws.business_name = "Studio Kora Design LLP"
        ws.gstin = "99DEMOX0000X1Z5"
        ws.upi_id = "demo@upi"
        ws.sender_email = "billing@studiokora.in"
        ws.sandbox_mode = True
        ws.demo_day_offset = 0
        db.flush()

    settings = get_settings()
    today = today_ist()
    base_url = settings.resolved_public_base_url

    # 1. CF-0001: Paid invoice (12 days to collect)
    inv1 = create_invoice(
        db,
        ws,
        client_name="Kite Commerce Pvt Ltd",
        client_email="ap@kitecommerce.in",
        description="Design System & Component Kit — Phase 1",
        base_amount="80000",
        gst_rate="18",
        tds_rate="10",
        issue_date=today - timedelta(days=22),
        due_date=today - timedelta(days=8),
        client_gstin="99AAAAA0000A1Z5",
        reminders=[
            ReminderDraft(
                offset_days=-2,
                subject="Friendly reminder: {invoice_number} due {due_date}",
                body="Hi {client_name},\n\nInvoice {invoice_number} for {amount_due} is due on {due_date}.\nPay via UPI here: {pay_link}\n\nThanks,\n{business_name}",
            ),
        ],
        created_via="web",
        today=today - timedelta(days=22),
    )
    inv1.reminders[0].status = "sent"
    inv1.reminders[0].sent_at = now_ist() - timedelta(days=11)
    subj1, body1 = render_reminder_for_invoice(inv1.reminders[0], inv1, ws, base_url)
    db.add(
        OutboxEmail(
            workspace_id=ws.id,
            invoice_id=inv1.id,
            reminder_id=inv1.reminders[0].id,
            to_email=inv1.client_email,
            subject=subj1,
            body=body1,
            kind="reminder",
            delivery_mode="sandbox",
            reminder_offset_days=inv1.reminders[0].offset_days,
        )
    )
    record_payment(
        db,
        inv1,
        amount="86400",
        paid_on=today - timedelta(days=10),
        note="NEFT UTR DEMO00000001 (after 10% TDS)",
        recorded_by="owner",
        today=today,
    )

    # 2. CF-0002: Overdue with 2 delivered reminders in Outbox + 1 final scheduled
    inv2 = create_invoice(
        db,
        ws,
        client_name="Monsoon Brew Co",
        client_email="finance@monsoonbrew.in",
        description="Packaging & Brand Identity Suite",
        base_amount="45000",
        gst_rate="18",
        tds_rate="0",
        issue_date=today - timedelta(days=25),
        due_date=today - timedelta(days=10),
        reminders=[
            ReminderDraft(
                offset_days=-2,
                subject="Upcoming due date: {invoice_number} ({amount_due})",
                body="Hi {client_name},\n\nJust a quick heads-up that invoice {invoice_number} for {amount_due} is due on {due_date}.\nPay via UPI: {pay_link}\n\nBest,\n{business_name}",
            ),
            ReminderDraft(
                offset_days=3,
                subject="Follow-up: {invoice_number} is now overdue",
                body="Hi {client_name},\n\nWe haven't received {amount_due} for {invoice_number} (due {due_date}). Please settle via {pay_link} or reply with a payout date.\n\nRegards,\n{business_name}",
            ),
            ReminderDraft(
                offset_days=14,
                subject="Final notice: {invoice_number} ({amount_due})",
                body="Hi {client_name},\n\nFinal reminder for overdue invoice {invoice_number} ({amount_due}). Please complete payment today via {pay_link}.\n\n{business_name}",
            ),
        ],
        created_via="web",
        today=today,
    )
    for idx, days_ago in ((0, 12), (1, 7)):
        rem = inv2.reminders[idx]
        rem.status = "sent"
        rem.sent_at = now_ist() - timedelta(days=days_ago)
        s_txt, b_txt = render_reminder_for_invoice(rem, inv2, ws, base_url)
        db.add(
            OutboxEmail(
                workspace_id=ws.id,
                invoice_id=inv2.id,
                reminder_id=rem.id,
                to_email=inv2.client_email,
                subject=s_txt,
                body=b_txt,
                kind="reminder",
                delivery_mode="sandbox",
                reminder_offset_days=rem.offset_days,
            )
        )
        db.add(
            AuditLog(
                invoice_id=inv2.id,
                actor="system",
                action="reminder_sent_outbox",
                detail={"reminder_id": rem.id, "offset_days": rem.offset_days},
                at=now_ist() - timedelta(days=days_ago),
            )
        )

    # 3. CF-0003: Partially paid
    inv3 = create_invoice(
        db,
        ws,
        client_name="Verve FinTech LLP",
        client_email="accounts@vervefintech.in",
        description="Mobile Onboarding UX Audit & Prototype",
        base_amount="100000",
        gst_rate="18",
        tds_rate="10",
        issue_date=today - timedelta(days=12),
        due_date=today + timedelta(days=3),
        client_gstin="99BBBBB0000B1Z5",
        reminders=[
            ReminderDraft(
                offset_days=0,
                subject="Invoice {invoice_number} balance due today ({amount_due})",
                body="Hi {client_name},\n\nRemaining balance on {invoice_number} is {amount_due}, due {due_date}.\nPay online via UPI: {pay_link}\n\nThanks,\n{business_name}",
            ),
            ReminderDraft(
                offset_days=5,
                subject="Follow-up on remaining balance: {invoice_number}",
                body="Hi {client_name},\n\nFollowing up on the remaining {amount_due} for {invoice_number}. Payment link: {pay_link}\n\n{business_name}",
            ),
        ],
        created_via="web",
        today=today,
    )
    record_payment(
        db,
        inv3,
        amount="50000",
        paid_on=today - timedelta(days=4),
        note="Milestone 1 advance via NEFT",
        recorded_by="owner",
        today=today,
    )

    # 4. CF-0004: Issued with 3 scheduled reminders
    create_invoice(
        db,
        ws,
        client_name="Deccan Crafts Collective",
        client_email="orders@deccancrafts.in",
        description="Shopify Storefront Refresh & Checkout Flow",
        base_amount="60000",
        gst_rate="18",
        tds_rate="10",
        issue_date=today - timedelta(days=2),
        due_date=today + timedelta(days=12),
        reminders=[
            ReminderDraft(
                offset_days=-2,
                subject="Friendly reminder: {invoice_number} due {due_date}",
                body="Hi {client_name},\n\nFriendly reminder that {invoice_number} ({amount_due}) is due on {due_date}. Pay easily via UPI: {pay_link}\n\nWarmly,\n{business_name}",
            ),
            ReminderDraft(
                offset_days=3,
                subject="Payment follow-up: {invoice_number} ({amount_due})",
                body="Hi {client_name},\n\nInvoice {invoice_number} for {amount_due} was due on {due_date}. Please settle at {pay_link}.\n\nThanks,\n{business_name}",
            ),
            ReminderDraft(
                offset_days=10,
                subject="Final notice: {invoice_number}",
                body="Hi {client_name},\n\nThis is a final notice for {invoice_number} ({amount_due}). Please clear the balance today via {pay_link}.\n\n{business_name}",
            ),
        ],
        created_via="claude",
        today=today,
    )

    # 5. CF-0005: Issued with invalid GSTIN flag
    create_invoice(
        db,
        ws,
        client_name="Zest Logistics India",
        client_email="billing@zestlogistics.in",
        description="Ops Dashboard Prototyping Sprint",
        base_amount="35000",
        gst_rate="18",
        tds_rate="0",
        issue_date=today - timedelta(days=1),
        due_date=today + timedelta(days=14),
        client_gstin="27BADGSTIN99",
        reminders=[
            ReminderDraft(
                offset_days=0,
                subject="Invoice {invoice_number} due today",
                body="Hi {client_name},\n\nInvoice {invoice_number} ({amount_due}) is due today ({due_date}). Pay link: {pay_link}\n\n{business_name}",
            ),
        ],
        created_via="web",
        today=today,
    )

    # 6. CF-0006: Cancelled
    inv6 = create_invoice(
        db,
        ws,
        client_name="Banyan Media Works",
        client_email="ap@banyanmedia.in",
        description="Retainer Duplicate Entry",
        base_amount="25000",
        gst_rate="18",
        tds_rate="0",
        issue_date=today - timedelta(days=15),
        due_date=today - timedelta(days=1),
        reminders=[
            ReminderDraft(
                offset_days=0,
                subject="Invoice {invoice_number}",
                body="Pay {amount_due} at {pay_link}",
            )
        ],
        created_via="web",
        today=today - timedelta(days=15),
    )
    cancel_invoice(db, inv6, actor="owner", reason="Duplicate draft superseded by revised scope")

    # 7-8. Monsoon Brew Co (chronic late payer: ~13-14 days late)
    for idx, (issue_off, due_off, paid_off, amt, desc) in enumerate(
        [
            (65, 45, 31, "30000", "Q3 Packaging Consultation"),
            (48, 28, 15, "35000", "Seasonal Label Refresh"),
        ],
        start=1,
    ):
        hist_late = create_invoice(
            db,
            ws,
            client_name="Monsoon Brew Co",
            client_email="finance@monsoonbrew.in",
            description=desc,
            base_amount=amt,
            gst_rate="18",
            tds_rate="0",
            issue_date=today - timedelta(days=issue_off),
            due_date=today - timedelta(days=due_off),
            created_via="web",
            today=today - timedelta(days=issue_off),
        )
        record_payment(
            db,
            hist_late,
            amount=str(hist_late.expected_receivable),
            paid_on=today - timedelta(days=paid_off),
            note=f"NEFT settled (history #{idx})",
            recorded_by="owner",
            today=today,
        )

    # 9-10. Kite Commerce Pvt Ltd (always on time: -2d and 0d, plus CF-0001 at -2d)
    for idx, (issue_off, due_off, paid_off, amt, desc) in enumerate(
        [
            (60, 40, 42, "40000", "Design Audit Retainer"),
            (35, 20, 20, "50000", "Component Library Handoff"),
        ],
        start=1,
    ):
        hist_ontime = create_invoice(
            db,
            ws,
            client_name="Kite Commerce Pvt Ltd",
            client_email="ap@kitecommerce.in",
            description=desc,
            base_amount=amt,
            gst_rate="18",
            tds_rate="10",
            issue_date=today - timedelta(days=issue_off),
            due_date=today - timedelta(days=due_off),
            client_gstin="99AAAAA0000A1Z5",
            created_via="web",
            today=today - timedelta(days=issue_off),
        )
        record_payment(
            db,
            hist_ontime,
            amount=str(hist_ontime.expected_receivable),
            paid_on=today - timedelta(days=paid_off),
            note=f"NEFT settled on time (history #{idx})",
            recorded_by="owner",
            today=today,
        )

    # 11-12. Verve FinTech LLP (mixed payer: 0d and +10d -> avg 5.0d)
    for idx, (issue_off, due_off, paid_off, amt, desc) in enumerate(
        [
            (70, 50, 50, "45000", "Discovery Workshop"),
            (45, 25, 15, "55000", "Design QA Sprint"),
        ],
        start=1,
    ):
        hist_mixed = create_invoice(
            db,
            ws,
            client_name="Verve FinTech LLP",
            client_email="accounts@vervefintech.in",
            description=desc,
            base_amount=amt,
            gst_rate="18",
            tds_rate="10",
            issue_date=today - timedelta(days=issue_off),
            due_date=today - timedelta(days=due_off),
            client_gstin="99BBBBB0000B1Z5",
            created_via="web",
            today=today - timedelta(days=issue_off),
        )
        record_payment(
            db,
            hist_mixed,
            amount=str(hist_mixed.expected_receivable),
            paid_on=today - timedelta(days=paid_off),
            note=f"NEFT settled (history #{idx})",
            recorded_by="owner",
            today=today,
        )

    db.commit()
    return 12


def seed_demo_if_missing() -> bool:
    """Seed the demo workspace ONLY if the 'demo' user does not exist yet."""
    engine = get_engine()
    if "workspaces" not in inspect(engine).get_table_names():
        return False
    SessionFactory = get_session_factory()
    with SessionFactory() as db:
        existing = db.scalar(select(Workspace.id).where(Workspace.owner_username == "demo"))
        if existing is not None:
            return False
        ws = get_or_create_demo_workspace(db)
        seed_demo_invoices(db, ws, reset=False)
        return True


def ensure_schema_and_seed(*, reset: bool = False) -> tuple[Workspace, int]:
    """Run migrations if needed and seed the demo workspace."""
    settings = get_settings()
    engine = get_engine()
    if "workspaces" not in inspect(engine).get_table_names():
        cfg = Config("alembic.ini")
        cfg.attributes["database_url"] = settings.normalized_database_url
        command.upgrade(cfg, "head")

    SessionFactory = get_session_factory()
    with SessionFactory() as db:
        ws = get_or_create_demo_workspace(db)
        count = seed_demo_invoices(db, ws, reset=reset)
        return ws, count


def main() -> None:
    import sys

    do_reset = "--reset" in sys.argv
    ws, count = ensure_schema_and_seed(reset=do_reset)
    settings = get_settings()
    print(f"Demo workspace ready: {ws.business_name} ({count} invoices)")
    print("Login: demo / demo-collectflow")
    print(f"MCP URL: {settings.resolved_public_base_url.rstrip('/')}/mcp/{ws.mcp_token}")


if __name__ == "__main__":
    main()
