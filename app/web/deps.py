"""Shared web dependencies, template setup, formatting filters, and auth helpers."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.domain.money import format_inr
from app.models import Workspace
from app.security import (
    SESSION_COOKIE_NAME,
    SlidingWindowRateLimiter,
    verify_session_cookie,
)
from app.time_utils import today_ist

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

login_rate_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60)
public_pay_rate_limiter = SlidingWindowRateLimiter(max_requests=60, window_seconds=60)


def display_status(value: str) -> str:
    """Display DB status 'sent' as 'issued' across all UI surfaces."""
    return "issued" if value == "sent" else value


def status_label(value: str) -> str:
    """Human-readable status chip label."""
    labels = {
        "draft": "Draft",
        "sent": "Issued",
        "issued": "Issued",
        "partially_paid": "Partially paid",
        "paid": "Paid",
        "overdue": "Overdue",
        "cancelled": "Cancelled",
    }
    return labels.get(value, value.replace("_", " ").title())


def format_inr_filter(value: Decimal | int | str | None, show_paise: bool = True) -> str:
    """Jinja filter for Indian digit-grouped currency formatting."""
    if value is None:
        return "₹0"
    return format_inr(value, show_zero_paise=show_paise)


def format_date_filter(value: date | datetime | None) -> str:
    """Format a date or datetime cleanly in Indian/readable style."""
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%d %b %Y, %I:%M %p IST")
    return value.strftime("%d %b %Y")


def flag_guidance(code: str) -> str:
    """Plain-English suggested fix for each server-side warning flag."""
    guides = {
        "invalid_gstin": "Check the 15-character client GSTIN (e.g. 27AABCU9603R1ZM) or leave blank for unregistered/B2C clients.",
        "possible_duplicate": "Verify this isn't a duplicate bill for the same client and total within 7 days; cancel the duplicate if unintended.",
        "due_before_issue": "Update the due date so it is on or after the invoice issue date.",
        "past_reminder_date": "Adjust reminder offset days or the due date so reminders schedule for upcoming dates.",
        "missing_pay_link_placeholder": "Add {pay_link} to the reminder body so clients receive a one-tap UPI payment link.",
        "confirm_paid_within_tolerance": "Remaining balance is ₹1.00 or less; confirm receipt and click 'Mark paid' to close this invoice.",
        "possible_tds_deduction": "Client appears to have deducted standard TDS. Confirm the TDS rate on the invoice and mark paid.",
    }
    return guides.get(code, "Review this warning on the invoice fields below.")


templates.env.filters["inr"] = format_inr_filter
templates.env.filters["fdate"] = format_date_filter
templates.env.filters["disp_status"] = display_status
templates.env.filters["status_label"] = status_label
templates.env.filters["flag_guidance"] = flag_guidance


def client_ip(request: Request) -> str:
    """Extract client IP safely (honoring X-Forwarded-For first hop when behind proxy)."""
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        first = fwd.split(",")[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class LoginRequiredError(Exception):
    """Raised when an owner route is requested without a valid session."""

    def __init__(self, is_htmx: bool = False) -> None:
        self.is_htmx = is_htmx


def get_current_workspace_optional(
    request: Request,
    db: Session = Depends(get_db),
) -> Workspace | None:
    """Return the signed-in Workspace or None."""
    settings = get_settings()
    ws_id = verify_session_cookie(
        request.cookies.get(SESSION_COOKIE_NAME),
        settings.session_secret,
    )
    if ws_id is None:
        return None
    return db.get(Workspace, ws_id)


def require_workspace(
    request: Request,
    workspace: Workspace | None = Depends(get_current_workspace_optional),
) -> Workspace:
    """Require an authenticated owner workspace, otherwise redirect to /login."""
    if workspace is None:
        is_htmx = request.headers.get("hx-request", "").lower() == "true"
        raise LoginRequiredError(is_htmx=is_htmx)
    return workspace


def template_context(
    request: Request,
    workspace: Workspace | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build standard template context including settings and workspace."""
    settings = get_settings()
    simulated_date: str | None = None
    effective_today = today_ist()
    if workspace is not None and workspace.is_demo:
        effective_today = today_ist() + timedelta(days=workspace.demo_day_offset)
        if workspace.demo_day_offset != 0:
            simulated_date = effective_today.strftime("%d %b %Y")
    return {
        "request": request,
        "workspace": workspace,
        "settings": settings,
        "public_base_url": settings.resolved_public_base_url.rstrip("/"),
        "simulated_date": simulated_date,
        "effective_today": effective_today,
        **extra,
    }
