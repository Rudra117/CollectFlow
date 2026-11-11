"""Invoice lifecycle domain operations: creation, updates, payments, and status rules."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.money import ZERO, compute_invoice_amounts, round_money, to_decimal
from app.domain.reminders import ReminderDraft
from app.domain.validators import (
    ExistingInvoiceCandidate,
    FlagInputReminder,
    compute_invoice_flags,
    normalize_gstin,
)
from app.models import AuditLog, Invoice, Payment, Reminder, Workspace
from app.security import generate_public_token
from app.time_utils import now_ist, today_ist

_NUMBER_RE = re.compile(r"^CF-(\d+)$")


def next_invoice_number(db: Session, workspace_id: int) -> str:
    """Return the next sequential CF-0001 style invoice number for a workspace."""
    numbers = db.scalars(
        select(Invoice.number).where(Invoice.workspace_id == workspace_id)
    ).all()
    max_seq = 0
    for num in numbers:
        match = _NUMBER_RE.match(num)
        if match:
            max_seq = max(max_seq, int(match.group(1)))
    return f"CF-{max_seq + 1:04d}"


def resolve_invoice_status(
    *,
    current_status: str,
    amount_paid: Decimal,
    balance_due: Decimal,
    due_date: date,
    today: date,
) -> str:
    """Apply server-side invoice status rules deterministically."""
    if current_status == "cancelled":
        return "cancelled"
    if balance_due <= ZERO:
        return "paid"
    if amount_paid > ZERO:
        return "partially_paid"
    if current_status == "draft":
        return "draft"
    if due_date < today:
        return "overdue"
    return "sent"


def _workspace_candidates(db: Session, workspace_id: int) -> list[ExistingInvoiceCandidate]:
    rows = db.scalars(
        select(Invoice).where(Invoice.workspace_id == workspace_id)
    ).all()
    return [
        ExistingInvoiceCandidate(
            id=row.id,
            number=row.number,
            client_name=row.client_name,
            client_email=row.client_email,
            total_amount=row.total_amount,
            issue_date=row.issue_date,
            status=row.status,
        )
        for row in rows
    ]


def recalculate_invoice(
    db: Session,
    invoice: Invoice,
    *,
    today: date | None = None,
) -> Invoice:
    """Recompute totals, confirmed payments, status, and flags on an invoice."""
    ref_today = today or today_ist()
    confirmed_paid = sum(
        (p.amount for p in invoice.payments if p.confirmed),
        ZERO,
    )
    amounts = compute_invoice_amounts(
        base_amount=invoice.base_amount,
        gst_rate=invoice.gst_rate,
        tds_rate=invoice.tds_rate,
        amount_paid=confirmed_paid,
    )
    invoice.base_amount = amounts.base_amount
    invoice.gst_rate = amounts.gst_rate
    invoice.gst_amount = amounts.gst_amount
    invoice.total_amount = amounts.total_amount
    invoice.tds_rate = amounts.tds_rate
    invoice.tds_amount = amounts.tds_amount
    invoice.expected_receivable = amounts.expected_receivable
    invoice.amount_paid = amounts.amount_paid
    invoice.balance_due = ZERO if invoice.status == "cancelled" else amounts.balance_due

    new_status = resolve_invoice_status(
        current_status=invoice.status,
        amount_paid=amounts.amount_paid,
        balance_due=amounts.balance_due,
        due_date=invoice.due_date,
        today=ref_today,
    )
    invoice.status = new_status
    if new_status == "paid":
        if invoice.paid_at is None:
            invoice.paid_at = now_ist()
    else:
        invoice.paid_at = None

    candidates = _workspace_candidates(db, invoice.workspace_id)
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
        today=ref_today,
    )
    invoice.updated_at = now_ist()
    db.flush()
    return invoice


def create_invoice(
    db: Session,
    workspace: Workspace,
    *,
    client_name: str,
    client_email: str,
    description: str,
    base_amount: Decimal | int | str,
    gst_rate: Decimal | int | str = Decimal("18"),
    tds_rate: Decimal | int | str = Decimal("0"),
    due_date: date,
    issue_date: date | None = None,
    client_gstin: str | None = None,
    reminders: Sequence[ReminderDraft] = (),
    status: str = "sent",
    created_via: str = "web",
    today: date | None = None,
) -> Invoice:
    """Create an invoice with server-computed amounts, flags, reminders, and audit log."""
    ref_today = today or today_ist()
    clean_name = client_name.strip()
    clean_email = client_email.strip()
    clean_desc = description.strip()
    if not clean_name:
        raise ValueError("client_name is required.")
    if not clean_email or "@" not in clean_email:
        raise ValueError("A valid client_email is required.")
    if not clean_desc:
        raise ValueError("description is required.")
    if status not in ("draft", "sent"):
        raise ValueError("Initial invoice status must be 'draft' or 'sent'.")
    if created_via not in ("claude", "web"):
        raise ValueError("created_via must be 'claude' or 'web'.")

    for rem in reminders:
        if not rem.subject.strip() or not rem.body.strip():
            raise ValueError("Each reminder must have a non-empty subject and body.")

    eff_issue_date = issue_date or ref_today
    amounts = compute_invoice_amounts(base_amount, gst_rate, tds_rate, ZERO)
    computed_status = resolve_invoice_status(
        current_status=status,
        amount_paid=ZERO,
        balance_due=amounts.balance_due,
        due_date=due_date,
        today=ref_today,
    )
    norm_gstin = normalize_gstin(client_gstin)

    invoice = Invoice(
        workspace_id=workspace.id,
        number=next_invoice_number(db, workspace.id),
        client_name=clean_name,
        client_email=clean_email,
        client_gstin=norm_gstin,
        description=clean_desc,
        base_amount=amounts.base_amount,
        gst_rate=amounts.gst_rate,
        gst_amount=amounts.gst_amount,
        total_amount=amounts.total_amount,
        tds_rate=amounts.tds_rate,
        tds_amount=amounts.tds_amount,
        expected_receivable=amounts.expected_receivable,
        amount_paid=ZERO,
        balance_due=amounts.balance_due,
        issue_date=eff_issue_date,
        due_date=due_date,
        status=computed_status,
        reminders_paused=False,
        public_token=generate_public_token(),
        payer_marked_paid=False,
        flags=[],
        created_via=created_via,
    )
    db.add(invoice)
    db.flush()

    for rem in reminders:
        db.add(
            Reminder(
                invoice_id=invoice.id,
                offset_days=int(rem.offset_days),
                subject=rem.subject.strip(),
                body=rem.body.strip(),
                channel="email",
                status="scheduled",
            )
        )
    db.flush()
    db.refresh(invoice)

    recalculate_invoice(db, invoice, today=ref_today)
    db.add(
        AuditLog(
            invoice_id=invoice.id,
            actor="claude" if created_via == "claude" else "owner",
            action="invoice_created",
            detail={
                "number": invoice.number,
                "total_amount": str(invoice.total_amount),
                "expected_receivable": str(invoice.expected_receivable),
                "status": invoice.status,
                "reminder_count": len(reminders),
            },
        )
    )
    db.flush()
    return invoice


def update_invoice(
    db: Session,
    invoice: Invoice,
    *,
    actor: str = "owner",
    today: date | None = None,
    **fields: Any,
) -> Invoice:
    """Update editable fields on an invoice, recompute totals/status/flags, and audit."""
    if invoice.status == "cancelled" and fields.get("status") != "sent":
        raise ValueError(
            f"Invoice {invoice.number} is cancelled and cannot be edited."
        )

    allowed = {
        "client_name",
        "client_email",
        "client_gstin",
        "description",
        "base_amount",
        "gst_rate",
        "tds_rate",
        "issue_date",
        "due_date",
        "status",
        "reminders_paused",
    }
    unknown = set(fields.keys()) - allowed
    if unknown:
        raise ValueError(f"Unsupported invoice update fields: {', '.join(sorted(unknown))}")

    changed: dict[str, Any] = {}
    for key, val in fields.items():
        if val is None and key not in ("client_gstin",):
            continue
        if key == "client_name":
            cleaned = str(val).strip()
            if not cleaned:
                raise ValueError("client_name cannot be empty.")
            if cleaned != invoice.client_name:
                changed[key] = [invoice.client_name, cleaned]
                invoice.client_name = cleaned
        elif key == "client_email":
            cleaned = str(val).strip()
            if not cleaned or "@" not in cleaned:
                raise ValueError("client_email must be a valid email address.")
            if cleaned != invoice.client_email:
                changed[key] = [invoice.client_email, cleaned]
                invoice.client_email = cleaned
        elif key == "client_gstin":
            norm = normalize_gstin(val)
            if norm != invoice.client_gstin:
                changed[key] = [invoice.client_gstin, norm]
                invoice.client_gstin = norm
        elif key == "description":
            cleaned = str(val).strip()
            if not cleaned:
                raise ValueError("description cannot be empty.")
            if cleaned != invoice.description:
                changed[key] = [invoice.description, cleaned]
                invoice.description = cleaned
        elif key in ("base_amount", "gst_rate", "tds_rate"):
            dec_val = round_money(to_decimal(val, key))
            prev = getattr(invoice, key)
            if dec_val != prev:
                changed[key] = [str(prev), str(dec_val)]
                setattr(invoice, key, dec_val)
        elif key in ("issue_date", "due_date"):
            if not isinstance(val, date):
                raise TypeError(f"{key} must be a date.")
            prev = getattr(invoice, key)
            if val != prev:
                changed[key] = [prev.isoformat(), val.isoformat()]
                setattr(invoice, key, val)
        elif key == "status":
            if val not in ("draft", "sent", "cancelled"):
                raise ValueError(
                    "Status can only be manually changed to 'draft', 'sent', or 'cancelled'."
                )
            if val != invoice.status:
                changed[key] = [invoice.status, val]
                invoice.status = val
        elif key == "reminders_paused":
            flag = bool(val)
            if flag != invoice.reminders_paused:
                changed[key] = [invoice.reminders_paused, flag]
                invoice.reminders_paused = flag

    recalculate_invoice(db, invoice, today=today)
    if changed:
        db.add(
            AuditLog(
                invoice_id=invoice.id,
                actor=actor,
                action="invoice_updated",
                detail={"changed": changed},
            )
        )
        db.flush()
    return invoice


def record_payment(
    db: Session,
    invoice: Invoice,
    *,
    amount: Decimal | int | str,
    paid_on: date | None = None,
    note: str | None = None,
    recorded_by: str = "owner",
    confirmed: bool = True,
    today: date | None = None,
) -> tuple[Invoice, Payment]:
    """Record a payment (or unconfirmed payer claim) and update invoice state."""
    ref_today = today or today_ist()
    if invoice.status == "cancelled":
        raise ValueError(
            f"Cannot record payment on cancelled invoice {invoice.number}."
        )
    if recorded_by not in ("claude", "owner", "payer_claim"):
        raise ValueError("recorded_by must be 'claude', 'owner', or 'payer_claim'.")

    pay_amount = round_money(to_decimal(amount, "amount"))
    if pay_amount <= ZERO:
        raise ValueError("Payment amount must be greater than 0.")

    payment = Payment(
        invoice_id=invoice.id,
        amount=pay_amount,
        paid_on=paid_on or ref_today,
        note=note.strip() if note else None,
        recorded_by=recorded_by,
        confirmed=confirmed,
    )
    db.add(payment)
    if confirmed:
        invoice.payer_marked_paid = False
    db.flush()
    db.refresh(invoice)

    recalculate_invoice(db, invoice, today=ref_today)
    db.add(
        AuditLog(
            invoice_id=invoice.id,
            actor="payer" if recorded_by == "payer_claim" else recorded_by,
            action="payment_recorded" if confirmed else "payer_claim_submitted",
            detail={
                "amount": str(pay_amount),
                "paid_on": payment.paid_on.isoformat(),
                "confirmed": confirmed,
                "new_balance_due": str(invoice.balance_due),
                "new_status": invoice.status,
                "note": payment.note,
            },
        )
    )
    db.flush()
    return invoice, payment


def record_payer_claim(
    db: Session,
    invoice: Invoice,
    *,
    amount: Decimal | int | str | None = None,
    note: str | None = None,
    today: date | None = None,
) -> Invoice:
    """Handle public payer 'I've paid' click without marking the invoice paid until owner confirms."""
    if invoice.status in ("paid", "cancelled"):
        raise ValueError(
            f"Invoice {invoice.number} is already '{invoice.status}'."
        )
    claim_amount = invoice.balance_due if amount is None else round_money(to_decimal(amount, "amount"))
    if claim_amount <= ZERO:
        raise ValueError("Claimed payment amount must be greater than 0.")

    invoice.payer_marked_paid = True
    record_payment(
        db,
        invoice,
        amount=claim_amount,
        paid_on=today or today_ist(),
        note=note or "Payer clicked 'I've paid' on payment link",
        recorded_by="payer_claim",
        confirmed=False,
        today=today,
    )
    return invoice


def confirm_payer_claim(
    db: Session,
    invoice: Invoice,
    *,
    actor: str = "owner",
    tds_rate: Decimal | int | str | None = None,
    today: date | None = None,
) -> Invoice:
    """Confirm pending payer claim payment(s) and optionally adjust TDS rate."""
    ref_today = today or today_ist()
    if tds_rate is not None:
        invoice.tds_rate = round_money(to_decimal(tds_rate, "tds_rate"))

    confirmed_count = 0
    for payment in invoice.payments:
        if not payment.confirmed:
            payment.confirmed = True
            confirmed_count += 1

    if confirmed_count == 0 and invoice.balance_due > ZERO:
        record_payment(
            db,
            invoice,
            amount=invoice.balance_due,
            paid_on=ref_today,
            note="Owner confirmed payment",
            recorded_by=actor if actor in ("claude", "owner") else "owner",
            confirmed=True,
            today=ref_today,
        )
        return invoice

    invoice.payer_marked_paid = False
    db.flush()
    recalculate_invoice(db, invoice, today=ref_today)
    db.add(
        AuditLog(
            invoice_id=invoice.id,
            actor=actor,
            action="payer_claim_confirmed",
            detail={
                "confirmed_payments": confirmed_count,
                "new_status": invoice.status,
                "balance_due": str(invoice.balance_due),
            },
        )
    )
    db.flush()
    return invoice


def mark_invoice_paid(
    db: Session,
    invoice: Invoice,
    *,
    actor: str = "owner",
    note: str | None = None,
    paid_on: date | None = None,
    today: date | None = None,
) -> Invoice:
    """Settle remaining balance on an invoice and mark it paid."""
    ref_today = today or today_ist()
    if invoice.status == "cancelled":
        raise ValueError(f"Cannot mark cancelled invoice {invoice.number} as paid.")

    # Confirm any pending payer claims first, up to remaining balance.
    for payment in invoice.payments:
        if not payment.confirmed:
            payment.confirmed = True
    db.flush()
    db.refresh(invoice)
    recalculate_invoice(db, invoice, today=ref_today)

    if invoice.balance_due > ZERO:
        record_payment(
            db,
            invoice,
            amount=invoice.balance_due,
            paid_on=paid_on or ref_today,
            note=note or "Marked paid in full",
            recorded_by=actor if actor in ("claude", "owner") else "owner",
            confirmed=True,
            today=ref_today,
        )
    else:
        invoice.payer_marked_paid = False
        recalculate_invoice(db, invoice, today=ref_today)
        db.add(
            AuditLog(
                invoice_id=invoice.id,
                actor=actor,
                action="marked_paid",
                detail={"status": invoice.status},
            )
        )
        db.flush()
    return invoice


def cancel_invoice(
    db: Session,
    invoice: Invoice,
    *,
    actor: str = "owner",
    reason: str | None = None,
) -> Invoice:
    """Cancel an invoice and skip any scheduled unsent reminders."""
    if invoice.status == "paid":
        raise ValueError(f"Paid invoice {invoice.number} cannot be cancelled.")
    if invoice.status == "cancelled":
        return invoice

    invoice.status = "cancelled"
    invoice.balance_due = ZERO
    invoice.payer_marked_paid = False
    skipped = 0
    for rem in invoice.reminders:
        if rem.status in ("scheduled", "failed"):
            rem.status = "skipped"
            skipped += 1
    invoice.flags = []
    invoice.updated_at = now_ist()
    db.add(
        AuditLog(
            invoice_id=invoice.id,
            actor=actor,
            action="invoice_cancelled",
            detail={"reason": reason, "skipped_reminders": skipped},
        )
    )
    db.flush()
    return invoice


def refresh_overdue_invoices(
    db: Session,
    workspace_id: int | None = None,
    *,
    today: date | None = None,
) -> int:
    """Transition unpaid 'sent' invoices past their due date to 'overdue'."""
    ref_today = today or today_ist()
    stmt = select(Invoice).where(
        Invoice.status == "sent",
        Invoice.due_date < ref_today,
    )
    if workspace_id is not None:
        stmt = stmt.where(Invoice.workspace_id == workspace_id)

    rows = db.scalars(stmt).all()
    updated = 0
    for inv in rows:
        if inv.amount_paid == ZERO and inv.balance_due > ZERO:
            inv.status = "overdue"
            inv.updated_at = now_ist()
            db.add(
                AuditLog(
                    invoice_id=inv.id,
                    actor="system",
                    action="status_changed",
                    detail={"from": "sent", "to": "overdue", "due_date": inv.due_date.isoformat()},
                )
            )
            updated += 1
    if updated:
        db.flush()
    return updated
