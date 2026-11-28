"""Settings, Connect to Claude, demo reset, and CSV export routes."""

from __future__ import annotations

import csv
import io
import json
from decimal import Decimal

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_db
from app.domain.invoices import refresh_overdue_invoices
from app.domain.validators import is_valid_gstin, normalize_gstin
from app.models import Invoice, Payment, Workspace
from app.scheduler import run_due_reminders, workspace_today
from app.security import generate_mcp_token
from app.seed import seed_demo_invoices
from app.web.deps import require_workspace, template_context, templates

router = APIRouter()

SAMPLE_PROMPTS = [
    (
        "Create invoice with TDS & tone",
        "Create an invoice for Kora Retail (ap@koraretail.in) for ₹50,000 + 18% GST with 10% TDS, due in 10 days, for Brand Sprint. Use a warm, professional tone and draft 3 reminders.",
    ),
    (
        "Record a partial payment",
        "Record a partial payment of ₹25,000 today on CF-0003 with note 'NEFT tranche 1'.",
    ),
    (
        "Collections summary",
        "Give me a collections summary: total outstanding, overdue, collected this month, and top overdue clients.",
    ),
]


def _settings_ctx(
    request: Request,
    workspace: Workspace,
    *,
    error: str | None = None,
    notice: str | None = None,
) -> dict:
    settings = get_settings()
    base = settings.resolved_public_base_url.rstrip("/")
    return template_context(
        request,
        workspace,
        active_nav="settings",
        mcp_url=f"{base}/mcp/{workspace.mcp_token}",
        sample_prompts=SAMPLE_PROMPTS,
        error=error,
        notice=notice,
    )


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    workspace: Workspace = Depends(require_workspace),
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "settings.html",
        _settings_ctx(request, workspace),
    )


@router.post("/settings/profile", response_class=HTMLResponse)
def settings_update_profile(
    request: Request,
    business_name: str = Form(...),
    gstin: str = Form(""),
    upi_id: str = Form(""),
    sender_email: str = Form(""),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    clean_name = business_name.strip()
    if not clean_name:
        return templates.TemplateResponse(
            request,
            "partials/_settings_content.html",
            _settings_ctx(request, workspace, error="Business name cannot be empty."),
            status_code=400,
        )

    norm_gstin = normalize_gstin(gstin)
    if norm_gstin is not None and not is_valid_gstin(norm_gstin):
        return templates.TemplateResponse(
            request,
            "partials/_settings_content.html",
            _settings_ctx(
                request,
                workspace,
                error=f"GSTIN '{norm_gstin}' does not match the 15-character Indian GSTIN format.",
            ),
            status_code=400,
        )

    clean_email = sender_email.strip() or None
    if clean_email and "@" not in clean_email:
        return templates.TemplateResponse(
            request,
            "partials/_settings_content.html",
            _settings_ctx(request, workspace, error="Sender email must be a valid email address."),
            status_code=400,
        )

    workspace.business_name = clean_name
    workspace.gstin = norm_gstin
    workspace.upi_id = upi_id.strip() or None
    workspace.sender_email = clean_email
    db.commit()
    db.refresh(workspace)

    return templates.TemplateResponse(
        request,
        "partials/_settings_content.html",
        _settings_ctx(request, workspace, notice="Business profile saved."),
        headers={"HX-Trigger": json.dumps({"cfToast": {"message": "Business profile saved"}})},
    )


@router.post("/settings/regenerate-token", response_class=HTMLResponse)
def settings_regenerate_token(
    request: Request,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    workspace.mcp_token = generate_mcp_token()
    db.commit()
    db.refresh(workspace)
    return templates.TemplateResponse(
        request,
        "partials/_settings_content.html",
        _settings_ctx(
            request,
            workspace,
            notice="MCP token regenerated. Update your connector URL in Claude.",
        ),
        headers={"HX-Trigger": json.dumps({"cfToast": {"message": "MCP token regenerated"}})},
    )


@router.post("/settings/reset-demo", response_class=HTMLResponse)
def settings_reset_demo(
    request: Request,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if not workspace.is_demo:
        return templates.TemplateResponse(
            request,
            "partials/_settings_content.html",
            _settings_ctx(request, workspace, error="Reset is only available on the demo workspace."),
            status_code=403,
        )
    seed_demo_invoices(db, workspace, reset=True)
    db.refresh(workspace)
    if request.headers.get("hx-request", "").lower() == "true":
        return Response(status_code=200, headers={"HX-Redirect": "/settings"})
    return templates.TemplateResponse(
        request,
        "partials/_settings_content.html",
        _settings_ctx(request, workspace, notice="Demo data restored to the 12 seeded invoices."),
        headers={"HX-Trigger": json.dumps({"cfToast": {"message": "Demo data restored"}})},
    )


@router.post("/settings/demo-clock", response_class=HTMLResponse)
def settings_demo_clock(
    request: Request,
    action: str = Form("add"),
    delta: int = Form(0),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> Response:
    if not workspace.is_demo:
        return templates.TemplateResponse(
            request,
            "partials/_settings_content.html",
            _settings_ctx(
                request,
                workspace,
                error="Demo clock is only available on the demo workspace.",
            ),
            status_code=403,
        )
    if action == "reset":
        workspace.demo_day_offset = 0
    else:
        workspace.demo_day_offset += int(delta)
    db.flush()
    refresh_overdue_invoices(db, workspace_id=workspace.id, today=workspace_today(workspace))
    db.commit()

    if request.headers.get("hx-request", "").lower() == "true":
        return Response(status_code=200, headers={"HX-Redirect": "/settings"})
    return RedirectResponse(url="/settings", status_code=303)


@router.post("/settings/run-reminders", response_class=HTMLResponse)
def settings_run_reminders_now(
    request: Request,
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if not workspace.is_demo:
        return templates.TemplateResponse(
            request,
            "partials/_settings_content.html",
            _settings_ctx(
                request,
                workspace,
                error="Manual reminder trigger is only available on the demo workspace.",
            ),
            status_code=403,
        )
    res = run_due_reminders(db, workspace_id=workspace.id)
    sent_n = res["sent"]
    msg = f"{sent_n} reminders sent to Outbox"
    return templates.TemplateResponse(
        request,
        "partials/_settings_content.html",
        _settings_ctx(request, workspace, notice=f"{msg} (overdue updated: {res['overdue_updated']})."),
        headers={"HX-Trigger": json.dumps({"cfToast": {"message": msg, "variant": "accent"}})},
    )


def _safe_csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "@", "\t", "\r"):
        return "'" + text
    return text


@router.get("/export/invoices.csv")
def export_invoices_csv(
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> Response:
    invoices = db.scalars(
        select(Invoice)
        .where(Invoice.workspace_id == workspace.id)
        .order_by(Invoice.id.asc())
    ).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "number",
            "status",
            "client_name",
            "client_email",
            "client_gstin",
            "description",
            "base_amount",
            "gst_rate",
            "gst_amount",
            "total_amount",
            "tds_rate",
            "tds_amount",
            "expected_receivable",
            "amount_paid",
            "balance_due",
            "issue_date",
            "due_date",
            "created_via",
        ]
    )
    for inv in invoices:
        display_stat = "issued" if inv.status == "sent" else inv.status
        eff_balance = Decimal("0.00") if inv.status == "cancelled" else inv.balance_due
        writer.writerow(
            [
                _safe_csv_cell(inv.number),
                _safe_csv_cell(display_stat),
                _safe_csv_cell(inv.client_name),
                _safe_csv_cell(inv.client_email),
                _safe_csv_cell(inv.client_gstin or ""),
                _safe_csv_cell(inv.description),
                f"{inv.base_amount:.2f}",
                f"{inv.gst_rate:.2f}",
                f"{inv.gst_amount:.2f}",
                f"{inv.total_amount:.2f}",
                f"{inv.tds_rate:.2f}",
                f"{inv.tds_amount:.2f}",
                f"{inv.expected_receivable:.2f}",
                f"{inv.amount_paid:.2f}",
                f"{eff_balance:.2f}",
                inv.issue_date.isoformat(),
                inv.due_date.isoformat(),
                inv.created_via,
            ]
        )

    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="collectflow-invoices.csv"'},
    )


@router.get("/export/payments.csv")
def export_payments_csv(
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> Response:
    rows = db.execute(
        select(Payment, Invoice.number, Invoice.client_name)
        .join(Invoice, Payment.invoice_id == Invoice.id)
        .where(Invoice.workspace_id == workspace.id)
        .order_by(Payment.paid_on.desc(), Payment.id.desc())
    ).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "payment_id",
            "invoice_number",
            "client_name",
            "amount",
            "paid_on",
            "recorded_by",
            "confirmed",
            "note",
        ]
    )
    for payment, inv_number, client_name in rows:
        writer.writerow(
            [
                payment.id,
                _safe_csv_cell(inv_number),
                _safe_csv_cell(client_name),
                f"{payment.amount:.2f}",
                payment.paid_on.isoformat(),
                payment.recorded_by,
                "true" if payment.confirmed else "false",
                _safe_csv_cell(payment.note or ""),
            ]
        )

    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="collectflow-payments.csv"'},
    )
