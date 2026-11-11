"""Tests for GSTIN validation, duplicate detection, and server-side warning flags."""

from datetime import date
from decimal import Decimal

from app.domain.validators import (
    ExistingInvoiceCandidate,
    FlagInputReminder,
    compute_invoice_flags,
    is_valid_gstin,
    normalize_gstin,
)


def test_gstin_validator() -> None:
    assert is_valid_gstin("27AABCU9603R1ZM") is True
    assert is_valid_gstin(" 29abcde1234f1z5 ") is True
    assert normalize_gstin("  ") is None
    assert normalize_gstin(" 29abcde1234f1z5 ") == "29ABCDE1234F1Z5"

    assert is_valid_gstin("27AABCU9603R1Z") is False  # 14 chars
    assert is_valid_gstin("27AABCU9603R1ZMX") is False  # 16 chars
    assert is_valid_gstin("27AABCU9603R1A5") is False  # 14th char must be Z
    assert is_valid_gstin("ZZAABCU9603R1ZM") is False  # first 2 must be digits
    assert is_valid_gstin(None) is False


def test_compute_invoice_flags_all_warnings() -> None:
    existing = [
        ExistingInvoiceCandidate(
            id=1,
            number="CF-0001",
            client_name="Acme Retail Pvt Ltd",
            client_email="ap@acmeretail.in",
            total_amount=Decimal("59000.00"),
            issue_date=date(2026, 11, 5),
            status="sent",
        )
    ]
    reminders = [
        FlagInputReminder(offset_days=-5, body="Friendly note without link"),
        FlagInputReminder(offset_days=2, body="Pay here: {pay_link}"),
    ]

    flags = compute_invoice_flags(
        invoice_id=None,
        client_name="acme retail pvt ltd",
        client_email="other@acmeretail.in",
        client_gstin="INVALIDGSTIN",
        base_amount=Decimal("50000.00"),
        total_amount=Decimal("59000.00"),
        tds_rate=Decimal("0.00"),
        amount_paid=Decimal("0.00"),
        balance_due=Decimal("59000.00"),
        issue_date=date(2026, 11, 10),
        due_date=date(2026, 11, 8),  # due before issue AND -5 offset is Nov 3 < Nov 10!
        status="sent",
        reminders=reminders,
        existing_invoices=existing,
        today=date(2026, 11, 10),
    )

    codes = {f["code"] for f in flags}
    assert codes == {
        "invalid_gstin",
        "possible_duplicate",
        "due_before_issue",
        "past_reminder_date",
        "missing_pay_link_placeholder",
    }


def test_duplicate_detection_respects_7_day_window_and_cancelled() -> None:
    existing = [
        ExistingInvoiceCandidate(
            id=1,
            number="CF-0001",
            client_name="Kite Labs",
            client_email="finance@kitelabs.in",
            total_amount=Decimal("23600.00"),
            issue_date=date(2026, 11, 1),
            status="sent",
        ),
        ExistingInvoiceCandidate(
            id=2,
            number="CF-0002",
            client_name="Cancelled Co",
            client_email="pay@cancelled.in",
            total_amount=Decimal("23600.00"),
            issue_date=date(2026, 11, 9),
            status="cancelled",
        ),
    ]

    # 9 days after CF-0001 -> NOT duplicate
    flags_far = compute_invoice_flags(
        invoice_id=None,
        client_name="Kite Labs",
        client_email="finance@kitelabs.in",
        client_gstin=None,
        base_amount=Decimal("20000.00"),
        total_amount=Decimal("23600.00"),
        tds_rate=Decimal("0.00"),
        amount_paid=Decimal("0.00"),
        balance_due=Decimal("23600.00"),
        issue_date=date(2026, 11, 10),
        due_date=date(2026, 11, 20),
        status="sent",
        reminders=[],
        existing_invoices=existing,
        today=date(2026, 11, 10),
    )
    assert [f["code"] for f in flags_far] == []

    # Cancelled invoice -> NOT duplicate
    flags_cancelled = compute_invoice_flags(
        invoice_id=None,
        client_name="Cancelled Co",
        client_email="pay@cancelled.in",
        client_gstin=None,
        base_amount=Decimal("20000.00"),
        total_amount=Decimal("23600.00"),
        tds_rate=Decimal("0.00"),
        amount_paid=Decimal("0.00"),
        balance_due=Decimal("23600.00"),
        issue_date=date(2026, 11, 10),
        due_date=date(2026, 11, 20),
        status="sent",
        reminders=[],
        existing_invoices=existing,
        today=date(2026, 11, 10),
    )
    assert [f["code"] for f in flags_cancelled] == []


def test_tolerance_and_possible_tds_flags() -> None:
    # Balance due within ₹1.00 triggers confirmation flag
    flags_tol = compute_invoice_flags(
        invoice_id=10,
        client_name="Delta",
        client_email="ap@delta.in",
        client_gstin=None,
        base_amount=Decimal("10000.00"),
        total_amount=Decimal("11800.00"),
        tds_rate=Decimal("10.00"),
        amount_paid=Decimal("10799.50"),
        balance_due=Decimal("0.50"),
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 15),
        status="partially_paid",
        reminders=[],
        existing_invoices=[],
        today=date(2026, 11, 10),
    )
    assert any(f["code"] == "confirm_paid_within_tolerance" for f in flags_tol)

    # tds_rate=0 but client paid total - 10% base -> possible_tds_deduction flag
    flags_tds = compute_invoice_flags(
        invoice_id=11,
        client_name="Delta",
        client_email="ap@delta.in",
        client_gstin=None,
        base_amount=Decimal("50000.00"),
        total_amount=Decimal("59000.00"),
        tds_rate=Decimal("0.00"),
        amount_paid=Decimal("54000.00"),
        balance_due=Decimal("5000.00"),
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 15),
        status="partially_paid",
        reminders=[],
        existing_invoices=[],
        today=date(2026, 11, 10),
    )
    assert any(f["code"] == "possible_tds_deduction" for f in flags_tds)
