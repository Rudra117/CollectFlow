"""Tests for invoice creation, numbering, status transitions, payments, and summary."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.domain.invoices import (
    cancel_invoice,
    confirm_payer_claim,
    create_invoice,
    record_payer_claim,
    record_payment,
    refresh_overdue_invoices,
    update_invoice,
)
from app.domain.reminders import ReminderDraft
from app.domain.summary import get_collections_summary
from app.models import Workspace


def test_invoice_numbering_and_status_lifecycle(
    db_session: Session, workspace: Workspace
) -> None:
    today = date(2026, 11, 10)
    inv1 = create_invoice(
        db_session,
        workspace,
        client_name="Zeta Tech",
        client_email="accounts@zetatech.in",
        description="UX Design Sprint",
        base_amount="50000",
        gst_rate="18",
        tds_rate="10",
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 15),
        created_via="claude",
        today=today,
    )
    inv2 = create_invoice(
        db_session,
        workspace,
        client_name="Beta Media",
        client_email="pay@betamedia.in",
        description="Retainer Nov",
        base_amount="20000",
        gst_rate="18",
        tds_rate="0",
        issue_date=date(2026, 10, 20),
        due_date=date(2026, 11, 5),
        created_via="web",
        today=today,
    )
    db_session.commit()

    assert inv1.number == "CF-0001"
    assert inv1.status == "sent"
    assert inv1.total_amount == Decimal("59000.00")
    assert inv1.tds_amount == Decimal("5000.00")
    assert inv1.expected_receivable == Decimal("54000.00")
    assert inv1.balance_due == Decimal("54000.00")

    # inv2 had due_date < today and unpaid -> auto overdue on creation
    assert inv2.number == "CF-0002"
    assert inv2.status == "overdue"

    # Partial payment on inv1 -> partially_paid
    inv1, _ = record_payment(
        db_session,
        inv1,
        amount="20000",
        paid_on=today,
        note="First tranche NEFT",
        recorded_by="owner",
        today=today,
    )
    assert inv1.status == "partially_paid"
    assert inv1.amount_paid == Decimal("20000.00")
    assert inv1.balance_due == Decimal("34000.00")

    # Remaining payment settles TDS-adjusted expected_receivable -> paid
    inv1, _ = record_payment(
        db_session,
        inv1,
        amount="34000",
        paid_on=today,
        note="Final tranche",
        recorded_by="claude",
        today=today,
    )
    db_session.commit()
    assert inv1.status == "paid"
    assert inv1.balance_due == Decimal("0.00")
    assert inv1.paid_at is not None


def test_overdue_refresh_and_due_date_extension(
    db_session: Session, workspace: Workspace
) -> None:
    created_day = date(2026, 11, 1)
    inv = create_invoice(
        db_session,
        workspace,
        client_name="Kite Commerce",
        client_email="ap@kite.in",
        description="API integration",
        base_amount="30000",
        issue_date=created_day,
        due_date=date(2026, 11, 5),
        today=created_day,
    )
    assert inv.status == "sent"

    changed = refresh_overdue_invoices(
        db_session, workspace_id=workspace.id, today=date(2026, 11, 10)
    )
    assert changed == 1
    db_session.refresh(inv)
    assert inv.status == "overdue"

    # Extending due date back into the future restores "sent"
    update_invoice(
        db_session,
        inv,
        actor="owner",
        due_date=date(2026, 11, 25),
        today=date(2026, 11, 10),
    )
    assert inv.status == "sent"


def test_payer_claim_requires_owner_confirmation(
    db_session: Session, workspace: Workspace
) -> None:
    today = date(2026, 11, 10)
    inv = create_invoice(
        db_session,
        workspace,
        client_name="Moonshot Labs",
        client_email="pay@moonshot.in",
        description="Brand identity",
        base_amount="40000",
        gst_rate="18",
        tds_rate="0",
        issue_date=today,
        due_date=date(2026, 11, 20),
        today=today,
    )
    record_payer_claim(db_session, inv, today=today)
    db_session.commit()

    # Unconfirmed claim must NOT settle balance or mark invoice paid
    assert inv.payer_marked_paid is True
    assert inv.amount_paid == Decimal("0.00")
    assert inv.balance_due == Decimal("47200.00")
    assert inv.status == "sent"

    # Owner confirms the claim -> paid
    confirm_payer_claim(db_session, inv, actor="owner", today=today)
    db_session.commit()
    assert inv.payer_marked_paid is False
    assert inv.amount_paid == Decimal("47200.00")
    assert inv.balance_due == Decimal("0.00")
    assert inv.status == "paid"


def test_cancel_skips_scheduled_reminders_and_blocks_payments(
    db_session: Session, workspace: Workspace
) -> None:
    today = date(2026, 11, 10)
    inv = create_invoice(
        db_session,
        workspace,
        client_name="Surya Foods",
        client_email="accounts@suryafoods.in",
        description="Packaging artwork",
        base_amount="15000",
        issue_date=today,
        due_date=date(2026, 11, 20),
        reminders=[
            ReminderDraft(
                offset_days=0,
                subject="Due today {invoice_number}",
                body="Pay {amount_due} via {pay_link}",
            )
        ],
        today=today,
    )
    cancel_invoice(db_session, inv, actor="owner", reason="Duplicate order")
    db_session.commit()

    assert inv.status == "cancelled"
    assert inv.reminders[0].status == "skipped"
    with pytest.raises(ValueError, match="cancelled"):
        record_payment(db_session, inv, amount="1000", today=today)


def test_collections_summary_aging_and_top_clients(
    db_session: Session, workspace: Workspace
) -> None:
    today = date(2026, 11, 10)
    # 1. Paid invoice (10 days to collect)
    inv_paid = create_invoice(
        db_session,
        workspace,
        client_name="Paid Co",
        client_email="ap@paid.in",
        description="Sprint 1",
        base_amount="10000",
        gst_rate="18",
        issue_date=date(2026, 10, 25),
        due_date=date(2026, 11, 4),
        today=today,
    )
    record_payment(db_session, inv_paid, amount="11800", paid_on=date(2026, 11, 4), today=today)

    # 2. Current (due in future)
    create_invoice(
        db_session,
        workspace,
        client_name="Current Co",
        client_email="ap@current.in",
        description="Sprint 2",
        base_amount="20000",
        gst_rate="18",
        issue_date=date(2026, 11, 5),
        due_date=date(2026, 11, 20),
        today=today,
    )

    # 3. Overdue 5 days (0-7 bucket)
    create_invoice(
        db_session,
        workspace,
        client_name="Slow Client",
        client_email="ap@slow.in",
        description="Website",
        base_amount="30000",
        gst_rate="18",
        issue_date=date(2026, 10, 20),
        due_date=date(2026, 11, 5),
        today=today,
    )

    # 4. Overdue 40 days (30+ bucket)
    create_invoice(
        db_session,
        workspace,
        client_name="Very Late Client",
        client_email="ap@late.in",
        description="Mobile App",
        base_amount="50000",
        gst_rate="18",
        issue_date=date(2026, 9, 15),
        due_date=date(2026, 10, 1),
        today=today,
    )
    db_session.commit()

    summary = get_collections_summary(db_session, workspace.id, today=today)
    # Outstanding = 23,600 + 35,400 + 59,000 = 1,18,000
    assert summary.outstanding == Decimal("118000.00")
    # Overdue = 35,400 + 59,000 = 94,400
    assert summary.overdue == Decimal("94400.00")
    # Collected this month (Nov 2026) = 11,800
    assert summary.collected_this_month == Decimal("11800.00")
    assert summary.avg_days_to_collect == Decimal("10.0")
    assert summary.aging_buckets["current"] == Decimal("23600.00")
    assert summary.aging_buckets["0_7"] == Decimal("35400.00")
    assert summary.aging_buckets["8_30"] == Decimal("0.00")
    assert summary.aging_buckets["30_plus"] == Decimal("59000.00")
    assert summary.top_overdue_clients[0]["client_name"] == "Very Late Client"
    assert summary.top_overdue_clients[0]["overdue_amount"] == Decimal("59000.00")
