"""Sandbox email outbox routes (/outbox) with category tabs and search."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Invoice, OutboxEmail, Reminder, Workspace
from app.web.deps import require_workspace, template_context, templates

router = APIRouter()

OUTBOX_TABS = [
    ("all", "All"),
    ("reminder", "Reminders"),
    ("owner_notification", "Owner alerts"),
]


def _format_offset_label(offset_days: int | None) -> str | None:
    if offset_days is None:
        return None
    if offset_days == 0:
        return "On due date"
    if offset_days < 0:
        d = abs(offset_days)
        return f"{d} {'day' if d == 1 else 'days'} before due"
    return f"{offset_days} {'day' if offset_days == 1 else 'days'} after due"


def _query_outbox_data(
    db: Session,
    workspace: Workspace,
    *,
    kind: str = "all",
    q: str = "",
) -> dict:
    rows = db.scalars(
        select(OutboxEmail)
        .where(OutboxEmail.workspace_id == workspace.id)
        .order_by(OutboxEmail.created_at.desc(), OutboxEmail.id.desc())
    ).all()

    inv_ids = {r.invoice_id for r in rows if r.invoice_id is not None}
    invoice_numbers: dict[int, str] = {}
    if inv_ids:
        invs = db.scalars(select(Invoice).where(Invoice.id.in_(inv_ids))).all()
        invoice_numbers = {i.id: i.number for i in invs}

    rem_ids = {
        r.reminder_id
        for r in rows
        if r.reminder_id is not None and r.reminder_offset_days is None
    }
    rem_offsets: dict[int, int] = {}
    if rem_ids:
        rems = db.scalars(select(Reminder).where(Reminder.id.in_(rem_ids))).all()
        rem_offsets = {rem.id: rem.offset_days for rem in rems}

    norm_kind = kind.strip().lower() if kind else "all"
    if norm_kind not in ("all", "reminder", "owner_notification"):
        norm_kind = "all"

    needle = (q or "").strip().lower()
    emails = []
    for r in rows:
        if norm_kind != "all" and r.kind != norm_kind:
            continue
        inv_num = invoice_numbers.get(r.invoice_id) if r.invoice_id else None
        if needle:
            matches_email = needle in r.to_email.lower()
            matches_num = inv_num is not None and needle in inv_num.lower()
            if not (matches_email or matches_num):
                continue
        offset = (
            r.reminder_offset_days
            if r.reminder_offset_days is not None
            else (rem_offsets.get(r.reminder_id) if r.reminder_id else None)
        )
        emails.append(
            {
                "email": r,
                "invoice_number": inv_num,
                "offset_label": _format_offset_label(offset),
            }
        )

    return {
        "emails": emails,
        "total_outbox_count": len(rows),
        "kind_filter": norm_kind,
        "q": q,
        "outbox_tabs": OUTBOX_TABS,
    }


@router.get("/outbox", response_class=HTMLResponse)
def outbox_page(
    request: Request,
    kind: str = Query("all"),
    q: str = Query(""),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    data = _query_outbox_data(db, workspace, kind=kind, q=q)
    return templates.TemplateResponse(
        request,
        "outbox.html",
        template_context(request, workspace, active_nav="outbox", **data),
    )


@router.get("/outbox/list", response_class=HTMLResponse)
def outbox_list_partial(
    request: Request,
    kind: str = Query("all"),
    q: str = Query(""),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    data = _query_outbox_data(db, workspace, kind=kind, q=q)
    return templates.TemplateResponse(
        request,
        "partials/_outbox_list.html",
        template_context(request, workspace, active_nav="outbox", **data),
    )
