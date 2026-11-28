"""Owner dashboard routes (/dashboard and /dashboard/poll)."""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.domain.forecast import get_cash_forecast
from app.domain.summary import get_collections_summary
from app.models import Invoice, Workspace
from app.scheduler import workspace_today
from app.web.deps import require_workspace, template_context, templates

router = APIRouter()

STATUS_TABS = [
    ("all", "All"),
    ("issued", "Issued"),
    ("partially_paid", "Partially paid"),
    ("overdue", "Overdue"),
    ("paid", "Paid"),
    ("cancelled", "Cancelled"),
]


def _query_dashboard_data(
    db: Session,
    workspace: Workspace,
    *,
    status_filter: str = "all",
    q: str = "",
    sort: str = "created_at",
    direction: str = "desc",
) -> dict:
    today = workspace_today(workspace)
    summary = get_collections_summary(db, workspace.id, today=today)
    db.commit()
    forecast = get_cash_forecast(db, workspace.id, today=today)

    all_invoices = db.scalars(
        select(Invoice)
        .where(Invoice.workspace_id == workspace.id)
        .order_by(Invoice.id.desc())
    ).all()

    total_count = len(all_invoices)
    norm_status = (status_filter or "all").strip().lower()
    if norm_status == "issued":
        db_status = "sent"
    else:
        db_status = norm_status

    filtered = list(all_invoices)
    if db_status != "all":
        filtered = [inv for inv in filtered if inv.status == db_status]

    needle = (q or "").strip().lower()
    if needle:
        filtered = [
            inv
            for inv in filtered
            if needle in inv.number.lower() or needle in inv.client_name.lower()
        ]

    reverse = direction != "asc"
    sort_keys = {
        "number": lambda i: i.number,
        "client": lambda i: i.client_name.lower(),
        "total": lambda i: i.total_amount,
        "balance": lambda i: i.balance_due,
        "due_date": lambda i: i.due_date,
        "status": lambda i: i.status,
        "created_at": lambda i: i.id,
    }
    key_fn = sort_keys.get(sort, sort_keys["created_at"])
    filtered.sort(key=key_fn, reverse=reverse)

    # Aging percentages for inline SVG bar (only overdue buckets 0-7, 8-30, 30+)
    b_0_7 = summary.aging_buckets["0_7"]
    b_8_30 = summary.aging_buckets["8_30"]
    b_30_plus = summary.aging_buckets["30_plus"]
    overdue_sum = b_0_7 + b_8_30 + b_30_plus
    if overdue_sum > Decimal("0"):
        w_0_7 = float((b_0_7 / overdue_sum) * Decimal("100"))
        w_8_30 = float((b_8_30 / overdue_sum) * Decimal("100"))
        w_30_plus = max(0.0, 100.0 - w_0_7 - w_8_30)
    else:
        w_0_7 = w_8_30 = w_30_plus = 0.0

    forecast_bar_pcts: dict[str, float] = {}
    all_bucket_keys = ("overdue", "0_7", "8_14", "15_21", "22_30", "beyond_30")
    max_bucket = max((forecast.buckets[k] for k in all_bucket_keys), default=Decimal("0"))
    for b_key in all_bucket_keys:
        if max_bucket > Decimal("0"):
            forecast_bar_pcts[b_key] = round(
                float((forecast.buckets[b_key] / max_bucket) * Decimal("100")),
                1,
            )
        else:
            forecast_bar_pcts[b_key] = 0.0
    forecast_open_clients = [c for c in forecast.clients if c.open_balance > Decimal("0")]

    return {
        "summary": summary,
        "forecast": forecast,
        "forecast_bar_pcts": forecast_bar_pcts,
        "forecast_open_clients": forecast_open_clients,
        "invoices": filtered,
        "total_invoice_count": total_count,
        "status_filter": norm_status,
        "q": q,
        "sort": sort,
        "dir": "asc" if direction == "asc" else "desc",
        "status_tabs": STATUS_TABS,
        "aging_widths": {
            "w_0_7": round(w_0_7, 2),
            "w_8_30": round(w_8_30, 2),
            "w_30_plus": round(w_30_plus, 2),
            "has_overdue": overdue_sum > Decimal("0"),
        },
    }


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(
    request: Request,
    status: str = Query("all"),
    q: str = Query(""),
    sort: str = Query("created_at"),
    dir: str = Query("desc"),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    data = _query_dashboard_data(
        db,
        workspace,
        status_filter=status,
        q=q,
        sort=sort,
        direction=dir,
    )
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        template_context(
            request,
            workspace,
            active_nav="dashboard",
            **data,
        ),
    )


@router.get("/dashboard/poll", response_class=HTMLResponse)
def dashboard_poll(
    request: Request,
    status: str = Query("all"),
    q: str = Query(""),
    sort: str = Query("created_at"),
    dir: str = Query("desc"),
    workspace: Workspace = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    data = _query_dashboard_data(
        db,
        workspace,
        status_filter=status,
        q=q,
        sort=sort,
        direction=dir,
    )
    return templates.TemplateResponse(
        request,
        "partials/_dashboard_content.html",
        template_context(
            request,
            workspace,
            active_nav="dashboard",
            **data,
        ),
    )
