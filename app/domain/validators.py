"""Validation rules and server-computed warning flags for invoices."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable, Sequence

from app.domain.money import (
    HUNDRED,
    SETTLEMENT_TOLERANCE,
    ZERO,
    round_money,
)

GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
COMMON_TDS_RATES = (Decimal("10"), Decimal("2"), Decimal("1"))


def normalize_gstin(gstin: str | None) -> str | None:
    """Normalize a GSTIN string; empty strings become None."""
    if gstin is None:
        return None
    cleaned = gstin.strip().upper()
    return cleaned or None


def is_valid_gstin(gstin: str | None) -> bool:
    """Return True if gstin matches the 15-character Indian GSTIN format."""
    cleaned = normalize_gstin(gstin)
    if not cleaned:
        return False
    return bool(GSTIN_REGEX.match(cleaned))


@dataclass(frozen=True, slots=True)
class FlagInputReminder:
    """Minimal reminder projection used for flag evaluation."""

    offset_days: int
    body: str
    status: str = "scheduled"


@dataclass(frozen=True, slots=True)
class ExistingInvoiceCandidate:
    """Minimal invoice projection used for duplicate invoice detection."""

    id: int | None
    number: str
    client_name: str
    client_email: str
    total_amount: Decimal
    issue_date: date
    status: str


def compute_invoice_flags(
    *,
    invoice_id: int | None,
    client_name: str,
    client_email: str,
    client_gstin: str | None,
    base_amount: Decimal,
    total_amount: Decimal,
    tds_rate: Decimal,
    amount_paid: Decimal,
    balance_due: Decimal,
    issue_date: date,
    due_date: date,
    status: str,
    reminders: Sequence[FlagInputReminder],
    existing_invoices: Iterable[ExistingInvoiceCandidate],
    today: date,
) -> list[dict[str, str]]:
    """Compute all server-side warning/advisory flags for an invoice."""
    flags: list[dict[str, str]] = []

    cleaned_gstin = normalize_gstin(client_gstin)
    if cleaned_gstin is not None and not is_valid_gstin(cleaned_gstin):
        flags.append(
            {
                "code": "invalid_gstin",
                "severity": "warning",
                "message": (
                    f"Client GSTIN '{cleaned_gstin}' does not match the 15-character "
                    "Indian GSTIN format."
                ),
            }
        )

    target_name = client_name.strip().lower()
    target_email = client_email.strip().lower()
    for other in existing_invoices:
        if other.id is not None and invoice_id is not None and other.id == invoice_id:
            continue
        if other.status == "cancelled":
            continue
        same_client = (
            other.client_name.strip().lower() == target_name
            or other.client_email.strip().lower() == target_email
        )
        same_total = other.total_amount == total_amount
        within_7_days = abs((other.issue_date - issue_date).days) <= 7
        if same_client and same_total and within_7_days:
            flags.append(
                {
                    "code": "possible_duplicate",
                    "severity": "warning",
                    "message": (
                        f"Possible duplicate of {other.number} for the same client "
                        f"and total within 7 days (issued {other.issue_date.isoformat()})."
                    ),
                }
            )
            break

    if due_date < issue_date:
        flags.append(
            {
                "code": "due_before_issue",
                "severity": "warning",
                "message": (
                    f"Due date ({due_date.isoformat()}) is earlier than issue date "
                    f"({issue_date.isoformat()})."
                ),
            }
        )

    past_offsets: list[int] = []
    missing_pay_link_offsets: list[int] = []
    for rem in reminders:
        if rem.status != "scheduled":
            continue
        send_on = due_date + timedelta(days=rem.offset_days)
        if send_on < today:
            past_offsets.append(rem.offset_days)
        if "{pay_link}" not in rem.body:
            missing_pay_link_offsets.append(rem.offset_days)

    if past_offsets:
        offsets_str = ", ".join(str(o) for o in sorted(past_offsets))
        flags.append(
            {
                "code": "past_reminder_date",
                "severity": "warning",
                "message": (
                    f"Reminder offset(s) [{offsets_str}] resolve to a date in the past "
                    f"relative to due date {due_date.isoformat()}."
                ),
            }
        )

    if missing_pay_link_offsets:
        offsets_str = ", ".join(str(o) for o in sorted(missing_pay_link_offsets))
        flags.append(
            {
                "code": "missing_pay_link_placeholder",
                "severity": "warning",
                "message": (
                    f"Reminder(s) at offset [{offsets_str}] are missing the "
                    "{pay_link} placeholder."
                ),
            }
        )

    if status not in ("paid", "cancelled") and amount_paid > ZERO:
        if ZERO < balance_due <= SETTLEMENT_TOLERANCE:
            flags.append(
                {
                    "code": "confirm_paid_within_tolerance",
                    "severity": "info",
                    "message": (
                        f"Remaining balance (₹{balance_due:.2f}) is within ₹{SETTLEMENT_TOLERANCE:.2f} "
                        "of expected receivable. Owner confirmation is required to mark paid."
                    ),
                }
            )
        elif tds_rate == ZERO and balance_due > SETTLEMENT_TOLERANCE:
            for rate in COMMON_TDS_RATES:
                candidate_tds = round_money(base_amount * rate / HUNDRED)
                expected_after_tds = max(ZERO, round_money(total_amount - candidate_tds))
                if abs(expected_after_tds - amount_paid) <= SETTLEMENT_TOLERANCE:
                    flags.append(
                        {
                            "code": "possible_tds_deduction",
                            "severity": "info",
                            "message": (
                                f"Amount paid matches total minus {rate:.0f}% TDS on base amount "
                                f"(₹{candidate_tds:.2f}). Confirm if client deducted TDS to mark paid."
                            ),
                        }
                    )
                    break

    return flags
