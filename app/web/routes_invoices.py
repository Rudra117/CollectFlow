"""Owner invoice detail, inline HTMX edit, payment, reminder, and print routes."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_db
from app.domain.invoices import (
    cancel_invoice,
    confirm_payer_claim,
    mark_invoice_paid,
    record_payment,
    recalculate_invoice,
    refresh_overdue_invoices,
    update_invoice,
)
from app.domain.reminders import (
    build_pay_link,
    render_reminder_for_invoice,
    scheduled_send_date,
)
from app.domain.validators import compute_invoice_flags, FlagInputReminder, ExistingInvoiceCandidate
from app.models import AuditLog, Invoice, OutboxEmail, Reminder, Workspace
from app.scheduler import workspace_today
from app.time_utils import now_ist
from app.web.deps import require_workspace, template_context, templates

router = APIRouter()


def _load_invoice_for_owner(db: Session, workspace_id: int, number: str) -> Invoice:
    cleaned = number.strip().upper()
    inv = db.scalar(
        select(Invoice)
        .options(
            selectinload(Invoice.reminders),
            selectinload(Invoice.payments),
            selectinload(Invoice.audit_logs),
        )
        .where(
            Invoice.workspace_id == workspace_id,
            Invoice.number == cleaned,
        )
    )
    if inv is None:
        raise HTTPException(status_code=404, detail=f"Invoice {cleaned} not found.")
    return inv


def _build_invoice_view_data(
    invoice: Invoice,
    workspace: Workspace,
    *,
    error: str | None = None,
    notice: str | None = None,
) -> dict:
    settings = get_settings()
    base_url = settings.resolved_public_base_url
    pay_link = build_pay_link(invoice.public_token, base_url)

    rendered_reminders = []
    for rem in invoice.reminders:
        subj_rendered, body_rendered = render_reminder_for_invoice(
            rem, invoice, workspace, base_url
        )
        rendered_reminders.append(
            {
                "reminder": rem,
                "send_date": scheduled_send_date(invoice.due_date, rem.offset_days),
                "rendered_subject": subj_rendered,
                "rendered_body": body_rendered,
            }
        )

    timeline = list(reversed(invoice.audit_logs))
    return {
        "invoice": invoice,
        "pay_link": pay_link,
        "rendered_reminders": rendered_reminders,
        "timeline": timeline,
        "today_iso": workspace_today(workspace).isoformat(),
        "error": error,
        "notice": notice,
    }


def _render_split_response(
    request: Request,
    workspace: Workspace,
    invoice: Invoice,
    *,
    error: str | None = None,
    notice: str | None = None,
    toast_msg: str | None = None,
) -> HTMLResponse:
    ctx = template_context(
        request,
        workspace,
        active_nav="dashboard",
        **_build_invoice_view_data(invoice, workspace, error=error, notice=notice),
    )
    headers: dict[str, str] = {}
    if toast_msg:
        headers["HX-Trigger"] = json.dumps({"cfToast": {"message": toast_msg}})
    return templates.TemplateResponse(
        request,
        "partials/_invoice_split.html",
        ctx,
        headers=headers,
    )


@router.get("/invoices/{number}", response_class=HTMLResponse)
def invoice_detail_page(
    request: Request,
    number: str,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if refresh_overdue_invoices(db, workspace_id=workspace.id, today=workspace_today(workspace)):
        db.commit()
    inv = _load_invoice_for_owner(db, workspace.id, number)
    return templates.TemplateResponse(
        request,
        "invoice_detail.html",
        template_context(
            request,
            workspace,
            active_nav="dashboard",
            **_build_invoice_view_data(inv, workspace),
        ),
    )


@router.get("/invoices/{number}/print", response_class=HTMLResponse)
def invoice_print_page(
    request: Request,
    number: str,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "invoice_print.html",
        template_context(
            request,
            workspace,
            invoice=inv,
            pay_link=build_pay_link(inv.public_token, settings.resolved_public_base_url),
        ),
    )


def _parse_dec(raw: str, label: str) -> Decimal:
    try:
        d = Decimal(raw.strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"{label} must be a valid number.") from exc
    if not d.is_finite():
        raise ValueError(f"{label} must be a finite number.")
    return d


def _parse_dt(raw: str, label: str) -> date:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid date (YYYY-MM-DD).") from exc


@router.post("/invoices/{number}/edit", response_class=HTMLResponse)
def invoice_inline_edit(
    request: Request,
    number: str,
    client_name: str = Form(...),
    client_email: str = Form(...),
    client_gstin: str = Form(""),
    description: str = Form(...),
    base_amount: str = Form(...),
    gst_rate: str = Form("18"),
    tds_rate: str = Form("0"),
    issue_date: str = Form(...),
    due_date: str = Form(...),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    try:
        update_invoice(
            db,
            inv,
            actor="owner",
            client_name=client_name,
            client_email=client_email,
            client_gstin=client_gstin,
            description=description,
            base_amount=_parse_dec(base_amount, "Base amount"),
            gst_rate=_parse_dec(gst_rate, "GST rate"),
            tds_rate=_parse_dec(tds_rate, "TDS rate"),
            issue_date=_parse_dt(issue_date, "Issue date"),
            due_date=_parse_dt(due_date, "Due date"),
            today=workspace_today(workspace),
        )
        db.commit()
        db.refresh(inv)
        return _render_split_response(
            request,
            workspace,
            inv,
            notice="Invoice updated and totals recomputed.",
            toast_msg=f"Saved changes to {inv.number}",
        )
    except ValueError as exc:
        db.rollback()
        inv = _load_invoice_for_owner(db, workspace.id, number)
        return _render_split_response(request, workspace, inv, error=str(exc))


@router.post("/invoices/{number}/payments", response_class=HTMLResponse)
def invoice_record_payment(
    request: Request,
    number: str,
    amount: str = Form(...),
    paid_on: str = Form(""),
    note: str = Form(""),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    try:
        amt = _parse_dec(amount, "Payment amount")
        eff_today = workspace_today(workspace)
        dt = _parse_dt(paid_on, "Payment date") if paid_on.strip() else eff_today
        inv, _ = record_payment(
            db,
            inv,
            amount=amt,
            paid_on=dt,
            note=note or None,
            recorded_by="owner",
            confirmed=True,
            today=eff_today,
        )
        db.commit()
        db.refresh(inv)
        return _render_split_response(
            request,
            workspace,
            inv,
            notice="Payment recorded.",
            toast_msg=f"Payment recorded on {inv.number}",
        )
    except ValueError as exc:
        db.rollback()
        inv = _load_invoice_for_owner(db, workspace.id, number)
        return _render_split_response(request, workspace, inv, error=str(exc))


@router.post("/invoices/{number}/confirm-claim", response_class=HTMLResponse)
def invoice_confirm_claim(
    request: Request,
    number: str,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    try:
        confirm_payer_claim(db, inv, actor="owner", today=workspace_today(workspace))
        db.commit()
        db.refresh(inv)
        return _render_split_response(
            request,
            workspace,
            inv,
            notice="Payer claim confirmed and applied to invoice balance.",
            toast_msg=f"Confirmed payment claim for {inv.number}",
        )
    except ValueError as exc:
        db.rollback()
        inv = _load_invoice_for_owner(db, workspace.id, number)
        return _render_split_response(request, workspace, inv, error=str(exc))


@router.post("/invoices/{number}/mark-paid", response_class=HTMLResponse)
def invoice_mark_paid(
    request: Request,
    number: str,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    try:
        mark_invoice_paid(db, inv, actor="owner", today=workspace_today(workspace))
        db.commit()
        db.refresh(inv)
        return _render_split_response(
            request,
            workspace,
            inv,
            notice=f"{inv.number} marked as paid.",
            toast_msg=f"{inv.number} marked paid",
        )
    except ValueError as exc:
        db.rollback()
        inv = _load_invoice_for_owner(db, workspace.id, number)
        return _render_split_response(request, workspace, inv, error=str(exc))


@router.post("/invoices/{number}/toggle-pause", response_class=HTMLResponse)
def invoice_toggle_pause(
    request: Request,
    number: str,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    try:
        new_paused = not inv.reminders_paused
        update_invoice(
            db, inv, actor="owner", reminders_paused=new_paused, today=workspace_today(workspace)
        )
        db.commit()
        db.refresh(inv)
        msg = "Reminders paused." if new_paused else "Reminders resumed."
        return _render_split_response(
            request, workspace, inv, notice=msg, toast_msg=msg
        )
    except ValueError as exc:
        db.rollback()
        inv = _load_invoice_for_owner(db, workspace.id, number)
        return _render_split_response(request, workspace, inv, error=str(exc))


@router.post("/invoices/{number}/cancel", response_class=HTMLResponse)
def invoice_cancel(
    request: Request,
    number: str,
    reason: str = Form(""),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    try:
        cancel_invoice(
            db, inv, actor="owner", reason=reason.strip() or "Cancelled from dashboard"
        )
        db.commit()
        db.refresh(inv)
        return _render_split_response(
            request,
            workspace,
            inv,
            notice=f"{inv.number} has been cancelled.",
            toast_msg=f"Cancelled {inv.number}",
        )
    except ValueError as exc:
        db.rollback()
        inv = _load_invoice_for_owner(db, workspace.id, number)
        return _render_split_response(request, workspace, inv, error=str(exc))


@router.post("/invoices/{number}/reminders/{reminder_id}/edit", response_class=HTMLResponse)
def reminder_edit(
    request: Request,
    number: str,
    reminder_id: int,
    subject: str = Form(...),
    body: str = Form(...),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    rem = next((r for r in inv.reminders if r.id == reminder_id), None)
    if rem is None:
        raise HTTPException(status_code=404, detail="Reminder not found.")
    if not subject.strip() or not body.strip():
        return _render_split_response(
            request, workspace, inv, error="Reminder subject and body cannot be empty."
        )

    rem.subject = subject.strip()
    rem.body = body.strip()
    recalculate_invoice(db, inv)
    db.add(
        AuditLog(
            invoice_id=inv.id,
            actor="owner",
            action="reminder_edited",
            detail={"reminder_id": rem.id, "offset_days": rem.offset_days},
        )
    )
    db.commit()
    db.refresh(inv)
    return _render_split_response(
        request,
        workspace,
        inv,
        notice="Reminder updated and live preview refreshed.",
        toast_msg="Reminder saved",
    )


@router.post("/invoices/{number}/reminders/{reminder_id}/send-now", response_class=HTMLResponse)
def reminder_send_now(
    request: Request,
    number: str,
    reminder_id: int,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    rem = next((r for r in inv.reminders if r.id == reminder_id), None)
    if rem is None:
        raise HTTPException(status_code=404, detail="Reminder not found.")
    if inv.status in ("paid", "cancelled"):
        return _render_split_response(
            request,
            workspace,
            inv,
            error=f"Cannot send reminder because invoice is {inv.status}.",
        )
    if rem.status == "sent":
        return _render_split_response(
            request,
            workspace,
            inv,
            error="This reminder has already been delivered.",
        )

    settings = get_settings()
    rendered_subject, rendered_body = render_reminder_for_invoice(
        rem, inv, workspace, settings.resolved_public_base_url
    )

    if workspace.sandbox_mode:
        db.add(
            OutboxEmail(
                workspace_id=workspace.id,
                invoice_id=inv.id,
                reminder_id=rem.id,
                to_email=inv.client_email,
                subject=rendered_subject,
                body=rendered_body,
                kind="reminder",
                delivery_mode="sandbox",
                reminder_offset_days=rem.offset_days,
                redirected_to=settings.demo_redirect_email or None,
            )
        )
        rem.status = "sent"
        rem.sent_at = now_ist()
        rem.error = None
        db.add(
            AuditLog(
                invoice_id=inv.id,
                actor="owner",
                action="reminder_sent_outbox",
                detail={
                    "reminder_id": rem.id,
                    "to": inv.client_email,
                    "subject": rendered_subject,
                    "delivery_mode": "sandbox",
                },
            )
        )
        db.commit()
        db.refresh(inv)
        return _render_split_response(
            request,
            workspace,
            inv,
            notice="Reminder preview delivered to Outbox (sandbox mode — no real email sent).",
            toast_msg="Delivered to Outbox",
        )

    return _render_split_response(
        request,
        workspace,
        inv,
        error="SMTP delivery is disabled in this release; enable sandbox mode to preview in Outbox.",
    )


@router.post("/invoices/{number}/reminders/{reminder_id}/skip", response_class=HTMLResponse)
def reminder_skip(
    request: Request,
    number: str,
    reminder_id: int,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inv = _load_invoice_for_owner(db, workspace.id, number)
    rem = next((r for r in inv.reminders if r.id == reminder_id), None)
    if rem is None:
        raise HTTPException(status_code=404, detail="Reminder not found.")
    if rem.status == "sent":
        return _render_split_response(
            request, workspace, inv, error="Delivered reminders cannot be skipped."
        )
    rem.status = "skipped"
    recalculate_invoice(db, inv)
    db.add(
        AuditLog(
            invoice_id=inv.id,
            actor="owner",
            action="reminder_skipped",
            detail={"reminder_id": rem.id, "offset_days": rem.offset_days},
        )
    )
    db.commit()
    db.refresh(inv)
    return _render_split_response(
        request,
        workspace,
        inv,
        notice="Reminder skipped.",
        toast_msg="Reminder skipped",
    )
