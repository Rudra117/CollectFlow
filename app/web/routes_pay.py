"""Public mobile-first payer page (/pay/{public_token}) with UPI deep link, QR, and claim flow."""

from __future__ import annotations

import io

import qrcode
from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_db
from app.domain.invoices import record_payer_claim
from app.domain.money import build_upi_uri, format_inr
from app.domain.reminders import build_pay_link
from app.models import Invoice, OutboxEmail, Workspace
from app.web.deps import (
    client_ip,
    public_pay_rate_limiter,
    template_context,
    templates,
)

router = APIRouter()


def _check_pay_rate_limit(request: Request) -> bool:
    return public_pay_rate_limiter.allow(f"pay:{client_ip(request)}")


def _load_public_invoice(db: Session, public_token: str) -> Invoice | None:
    cleaned = public_token.strip()
    if not cleaned:
        return None
    return db.scalar(
        select(Invoice)
        .options(selectinload(Invoice.workspace), selectinload(Invoice.payments))
        .where(Invoice.public_token == cleaned)
    )


def _payer_context(request: Request, inv: Invoice, *, claim_notice: str | None = None, error: str | None = None) -> dict:
    settings = get_settings()
    ws = inv.workspace
    upi_uri = None
    if ws.upi_id and inv.balance_due > 0 and inv.status not in ("paid", "cancelled"):
        upi_uri = build_upi_uri(
            upi_id=ws.upi_id,
            business_name=ws.business_name,
            amount=inv.balance_due,
            invoice_number=inv.number,
        )
    pay_link = build_pay_link(inv.public_token, settings.resolved_public_base_url)
    return template_context(
        request,
        ws,
        invoice=inv,
        upi_uri=upi_uri,
        pay_link=pay_link,
        qr_url=f"{pay_link}/qr.png",
        claim_notice=claim_notice,
        error=error,
    )


@router.get("/pay/{public_token}", response_class=HTMLResponse)
def public_pay_page(
    request: Request,
    public_token: str,
    claimed: int = 0,
    db: Session = Depends(get_db),
) -> Response:
    if not _check_pay_rate_limit(request):
        return HTMLResponse("Too many requests. Please try again shortly.", status_code=429)

    inv = _load_public_invoice(db, public_token)
    if inv is None:
        return templates.TemplateResponse(
            request,
            "pay_not_found.html",
            template_context(request),
            status_code=404,
        )

    notice = (
        "Thank you! We recorded your payment confirmation and notified the business owner."
        if claimed
        else None
    )
    return templates.TemplateResponse(
        request,
        "pay.html",
        _payer_context(request, inv, claim_notice=notice),
    )


@router.get("/pay/{public_token}/qr.png")
def public_pay_qr(
    request: Request,
    public_token: str,
    db: Session = Depends(get_db),
) -> Response:
    if not _check_pay_rate_limit(request):
        return Response("Too many requests.", status_code=429)

    inv = _load_public_invoice(db, public_token)
    if inv is None or not inv.workspace.upi_id or inv.balance_due <= 0:
        return Response(status_code=404)

    upi_uri = build_upi_uri(
        upi_id=inv.workspace.upi_id,
        business_name=inv.workspace.business_name,
        amount=inv.balance_due,
        invoice_number=inv.number,
    )
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(upi_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(
        content=buf.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/pay/{public_token}/claim", response_class=HTMLResponse)
def public_pay_claim(
    request: Request,
    public_token: str,
    note: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    if not _check_pay_rate_limit(request):
        return HTMLResponse("Too many requests. Please try again shortly.", status_code=429)

    inv = _load_public_invoice(db, public_token)
    if inv is None:
        return templates.TemplateResponse(
            request,
            "pay_not_found.html",
            template_context(request),
            status_code=404,
        )

    settings = get_settings()
    try:
        record_payer_claim(
            db,
            inv,
            note=note.strip() or "Payer clicked 'I've paid' on public payment link",
        )
        ws = inv.workspace
        owner_to = ws.sender_email or "owner@collectflow.local"
        edit_url = f"{settings.resolved_public_base_url.rstrip('/')}/invoices/{inv.number}"
        db.add(
            OutboxEmail(
                workspace_id=ws.id,
                invoice_id=inv.id,
                reminder_id=None,
                to_email=owner_to,
                subject=f"[{inv.number}] Payer marked invoice as paid — confirmation required",
                body=(
                    f"{inv.client_name} clicked 'I've paid' on {inv.number} "
                    f"({format_inr(inv.balance_due, True)}).\n\n"
                    f"Please verify your UPI/bank statement and confirm here:\n{edit_url}"
                ),
                kind="owner_notification",
                delivery_mode="sandbox",
                redirected_to=settings.demo_redirect_email or None,
            )
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        inv = _load_public_invoice(db, public_token)
        assert inv is not None
        return templates.TemplateResponse(
            request,
            "pay.html",
            _payer_context(request, inv, error=str(exc)),
            status_code=400,
        )

    pay_url = build_pay_link(inv.public_token, settings.resolved_public_base_url)
    return RedirectResponse(url=f"{pay_url}?claimed=1", status_code=303)
