"""Reminder scheduling and send-time placeholder rendering."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.money import format_inr
from app.domain.validators import ExistingInvoiceCandidate, FlagInputReminder, compute_invoice_flags
from app.models import AuditLog, Invoice, Reminder, Workspace
from app.time_utils import today_ist

_PLACEHOLDER_RE = re.compile(
    r"\{(client_name|invoice_number|amount_due|due_date|pay_link|business_name)\}"
)


@dataclass(frozen=True, slots=True)
class ReminderDraft:
    """Input structure for creating or replacing an invoice reminder."""

    offset_days: int
    subject: str
    body: str


def render_reminder_text(
    template: str,
    *,
    client_name: str,
    invoice_number: str,
    amount_due: Decimal,
    due_date: date,
    pay_link: str,
    business_name: str,
) -> str:
    """Render supported placeholders safely without failing on stray braces."""
    values = {
        "client_name": client_name,
        "invoice_number": invoice_number,
        "amount_due": format_inr(amount_due),
        "due_date": due_date.strftime("%d %b %Y"),
        "pay_link": pay_link,
        "business_name": business_name,
    }
    return _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], template)


def build_pay_link(public_token: str, base_url: str) -> str:
    """Build the public payer URL for an invoice."""
    return f"{base_url.rstrip('/')}/pay/{public_token}"


def render_reminder_for_invoice(
    reminder: Reminder,
    invoice: Invoice,
    workspace: Workspace,
    base_url: str,
) -> tuple[str, str]:
    """Render (subject, body) for a reminder using the invoice's live balance_due."""
    pay_link = build_pay_link(invoice.public_token, base_url)
    kwargs = {
        "client_name": invoice.client_name,
        "invoice_number": invoice.number,
        "amount_due": invoice.balance_due,
        "due_date": invoice.due_date,
        "pay_link": pay_link,
        "business_name": workspace.business_name,
    }
    subject = render_reminder_text(reminder.subject, **kwargs)
    body = render_reminder_text(reminder.body, **kwargs)
    return subject, body


def scheduled_send_date(due_date: date, offset_days: int) -> date:
    """Return the calendar date a reminder is scheduled to send."""
    return due_date + timedelta(days=offset_days)


def replace_unsent_reminders(
    db: Session,
    invoice: Invoice,
    drafts: Sequence[ReminderDraft],
    *,
    actor: str = "owner",
    today: date | None = None,
) -> list[Reminder]:
    """Replace all unsent reminders on an invoice, preserving sent/skipped history."""
    if invoice.status in ("paid", "cancelled"):
        raise ValueError(
            f"Cannot schedule reminders on {invoice.number} because its status is '{invoice.status}'."
        )

    for draft in drafts:
        if not draft.subject.strip():
            raise ValueError("Reminder subject cannot be empty.")
        if not draft.body.strip():
            raise ValueError("Reminder body cannot be empty.")

    kept: list[Reminder] = []
    for existing in list(invoice.reminders):
        if existing.status in ("scheduled", "failed"):
            db.delete(existing)
        else:
            kept.append(existing)
    db.flush()

    created: list[Reminder] = []
    for draft in drafts:
        rem = Reminder(
            invoice_id=invoice.id,
            offset_days=int(draft.offset_days),
            subject=draft.subject.strip(),
            body=draft.body.strip(),
            channel="email",
            status="scheduled",
        )
        db.add(rem)
        created.append(rem)
    db.flush()

    db.refresh(invoice)
    existing_rows = db.scalars(
        select(Invoice).where(Invoice.workspace_id == invoice.workspace_id)
    ).all()
    candidates = [
        ExistingInvoiceCandidate(
            id=row.id,
            number=row.number,
            client_name=row.client_name,
            client_email=row.client_email,
            total_amount=row.total_amount,
            issue_date=row.issue_date,
            status=row.status,
        )
        for row in existing_rows
    ]
    flag_reminders = [
        FlagInputReminder(
            offset_days=r.offset_days,
            body=r.body,
            status=r.status,
        )
        for r in invoice.reminders
    ]
    invoice.flags = compute_invoice_flags(
        invoice_id=invoice.id,
        client_name=invoice.client_name,
        client_email=invoice.client_email,
        client_gstin=invoice.client_gstin,
        base_amount=invoice.base_amount,
        total_amount=invoice.total_amount,
        tds_rate=invoice.tds_rate,
        amount_paid=invoice.amount_paid,
        balance_due=invoice.balance_due,
        issue_date=invoice.issue_date,
        due_date=invoice.due_date,
        status=invoice.status,
        reminders=flag_reminders,
        existing_invoices=candidates,
        today=today or today_ist(),
    )

    db.add(
        AuditLog(
            invoice_id=invoice.id,
            actor=actor,
            action="reminders_updated",
            detail={
                "scheduled_count": len(created),
                "preserved_count": len(kept),
                "offsets": [r.offset_days for r in created],
            },
        )
    )
    db.flush()
    return created
