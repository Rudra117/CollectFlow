"""CollectFlow MCP server (Streamable HTTP, stateless_http=True, json_response=True)."""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import HTMLResponse, JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import get_settings
from app.db import get_session_factory
from app.domain.forecast import get_cash_forecast as domain_get_cash_forecast
from app.domain.invoices import (
    cancel_invoice,
    create_invoice as domain_create_invoice,
    record_payment as domain_record_payment,
    refresh_overdue_invoices,
    update_invoice as domain_update_invoice,
)
from app.domain.money import format_inr
from app.domain.reminders import (
    ReminderDraft,
    build_pay_link,
    replace_unsent_reminders,
    scheduled_send_date,
)
from app.domain.summary import get_collections_summary as domain_get_summary
from app.models import Invoice, Workspace
from app.scheduler import workspace_today
from app.time_utils import today_ist

_current_workspace_id: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "current_mcp_workspace_id",
    default=None,
)


class ReminderInput(BaseModel):
    """Reminder draft supplied by Claude."""

    offset_days: int = Field(
        ...,
        description=(
            "Days relative to due_date when the reminder should be scheduled. "
            "Negative means before due_date (e.g. -2), 0 means on due_date, "
            "positive means after due_date (e.g. 5 or 12)."
        ),
    )
    subject: str = Field(
        ...,
        description=(
            "Email subject line. Supports placeholders {client_name}, {invoice_number}, "
            "{amount_due}, {due_date}, {pay_link}, {business_name}."
        ),
    )
    body: str = Field(
        ...,
        description=(
            "Email body text tailored to the client's tone. Must include {pay_link} and may "
            "use {client_name}, {invoice_number}, {amount_due}, {due_date}, {business_name}. "
            "Placeholders are rendered at delivery time so partial payments update {amount_due}."
        ),
    )


def _parse_json_decimal(value: str | int | float, field_name: str) -> Decimal:
    """Parse JSON scalar input safely into Decimal at the MCP boundary."""
    if isinstance(value, bool):
        raise ToolError(f"{field_name} must be a numeric amount, not a boolean.")
    raw = str(value).strip()
    if not raw:
        raise ToolError(f"{field_name} cannot be empty.")
    try:
        d = Decimal(raw)
    except InvalidOperation as exc:
        raise ToolError(f"Invalid numeric value for {field_name}: {value!r}.") from exc
    if not d.is_finite():
        raise ToolError(f"Invalid finite numeric value required for {field_name}.")
    return d


def _parse_iso_date(value: str, field_name: str) -> date:
    raw = value.strip()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ToolError(
            f"{field_name} must be a valid YYYY-MM-DD date (got {value!r})."
        ) from exc


def _display_invoice_status(status: str) -> str:
    """Expose DB status 'sent' as 'issued' so Claude never mistakes creation for email delivery."""
    return "issued" if status == "sent" else status


def _display_reminder_status(status: str) -> str:
    return "delivered" if status == "sent" else status


def _require_workspace(db: Session) -> Workspace:
    workspace_id = _current_workspace_id.get()
    if workspace_id is None:
        raise ToolError("Workspace authentication context is missing for this MCP request.")
    ws = db.get(Workspace, workspace_id)
    if ws is None:
        raise ToolError("Authenticated workspace no longer exists.")
    return ws


def _find_invoice_by_number(db: Session, workspace_id: int, invoice_number: str) -> Invoice:
    cleaned = invoice_number.strip().upper()
    if not cleaned:
        raise ToolError("invoice_number cannot be empty (example: CF-0001).")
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
        raise ToolError(f"Invoice {cleaned} was not found in this workspace.")
    return inv


def _owner_edit_link(invoice: Invoice, base_url: str) -> str:
    return f"{base_url.rstrip('/')}/invoices/{invoice.number}"


def _scheduled_dates_summary(inv: Invoice) -> tuple[int, str]:
    dates = [
        scheduled_send_date(inv.due_date, rem.offset_days).isoformat()
        for rem in inv.reminders
        if rem.status == "scheduled"
    ]
    return len(dates), (", ".join(dates) if dates else "none")


def _format_flags(flags: list[dict[str, Any]]) -> str:
    if not flags:
        return "Flags: None"
    lines = ["Flags:"]
    for flag in flags:
        lines.append(f"  - [{flag.get('code', 'warning')}] {flag.get('message', '')}")
    return "\n".join(lines)


def _format_invoice_summary(
    inv: Invoice,
    workspace: Workspace,
    base_url: str,
    *,
    include_details: bool = False,
) -> str:
    pay_link = build_pay_link(inv.public_token, base_url)
    edit_link = _owner_edit_link(inv, base_url)
    status_label = _display_invoice_status(inv.status)
    lines = [
        f"Invoice: {inv.number} ({status_label})",
        f"Client: {inv.client_name} <{inv.client_email}>"
        + (f" | GSTIN: {inv.client_gstin}" if inv.client_gstin else ""),
        f"Description: {inv.description}",
        f"Issue Date: {inv.issue_date.isoformat()} | Due Date: {inv.due_date.isoformat()}",
        (
            f"Totals (server-computed): Base {format_inr(inv.base_amount, True)} | "
            f"GST ({inv.gst_rate}%) {format_inr(inv.gst_amount, True)} | "
            f"Total {format_inr(inv.total_amount, True)}"
        ),
        (
            f"Receivable: TDS ({inv.tds_rate}%) {format_inr(inv.tds_amount, True)} | "
            f"Expected Receivable {format_inr(inv.expected_receivable, True)} | "
            f"Paid {format_inr(inv.amount_paid, True)} | "
            f"Balance Due {format_inr(inv.balance_due, True)}"
        ),
        f"Public Pay Link: {pay_link}",
        f"Owner Edit Link: {edit_link}",
    ]
    if inv.payer_marked_paid:
        lines.append(
            "Notice: Payer clicked 'I've paid' on the payment link — owner confirmation required."
        )
    if inv.reminders_paused:
        lines.append("Reminders: PAUSED")

    if include_details:
        if inv.reminders:
            lines.append("Reminders:")
            for rem in inv.reminders:
                send_dt = scheduled_send_date(inv.due_date, rem.offset_days).isoformat()
                rem_state = _display_reminder_status(rem.status)
                lines.append(
                    f"  - [{rem_state}] offset {rem.offset_days:+d}d ({send_dt}): {rem.subject}"
                )
        else:
            lines.append("Reminders: None scheduled")

        if inv.payments:
            lines.append("Payments:")
            for pay in inv.payments:
                state = "confirmed" if pay.confirmed else "pending confirmation"
                note = f" — {pay.note}" if pay.note else ""
                lines.append(
                    f"  - {pay.paid_on.isoformat()}: {format_inr(pay.amount, True)} "
                    f"({pay.recorded_by}, {state}){note}"
                )
        else:
            lines.append("Payments: None recorded")
    else:
        scheduled_count = sum(1 for r in inv.reminders if r.status == "scheduled")
        lines.append(f"Reminders Scheduled: {scheduled_count}")

    lines.append(_format_flags(inv.flags or []))
    return "\n".join(lines)


def build_mcp_server() -> MCPServer:
    """Create and configure the CollectFlow MCPServer with all 7 tools."""
    mcp = MCPServer(
        name="CollectFlow",
        title="CollectFlow Receivables & Collections",
        instructions=(
            "CollectFlow manages Indian freelance/agency invoices, GST/TDS calculations, "
            "UPI payment links, payment recording, and scheduled email collection reminders "
            "in Asia/Kolkata timezone. Never compute GST, TDS, or balances yourself; rely "
            "on the server-returned totals. Creating an invoice records it as 'issued' and "
            "schedules reminders—it does not immediately email the client."
        ),
    )

    @mcp.tool(
        description=(
            "Create a new client invoice in the authenticated CollectFlow workspace and "
            "schedule its email collection reminders. The server automatically assigns the "
            "next sequential CF-XXXX invoice number and computes gst_amount, total_amount, "
            "tds_amount (on base_amount), expected_receivable, balance_due, status, and "
            "warning flags—never rely on client-side arithmetic.\n\n"
            "IMPORTANT REMINDER REQUIREMENT: Always also draft 3 reminders in `reminders`: "
            "(1) a friendly reminder before or on the due date (e.g. offset_days -2 or 0), "
            "(2) a firm follow-up shortly after the due date (e.g. offset_days 3 or 5), and "
            "(3) a final notice (e.g. offset_days 10 or 14), written in the tone appropriate "
            "to this client. Every reminder subject/body supports the placeholders "
            "{client_name}, {invoice_number}, {amount_due}, {due_date}, {pay_link}, and "
            "{business_name}. Always include {pay_link} in each reminder body so the client "
            "can pay via UPI QR/link; placeholders are rendered at delivery time so partial "
            "payments automatically update {amount_due}.\n\n"
            "Note: Creating an invoice marks it as 'issued' and schedules reminders; no email "
            "is dispatched immediately upon creation. Dates must use YYYY-MM-DD format "
            "(Asia/Kolkata timezone). Returns the invoice number, server-computed totals, "
            "public pay link, owner edit link, and any flags."
        ),
        structured_output=False,
    )
    def create_invoice(
        client_name: str,
        client_email: str,
        description: str,
        base_amount: str | int | float,
        due_date: str,
        gst_rate: str | int | float = "18",
        tds_rate: str | int | float = "0",
        issue_date: str | None = None,
        client_gstin: str | None = None,
        reminders: list[ReminderInput] | None = None,
    ) -> str:
        settings = get_settings()
        base_dec = _parse_json_decimal(base_amount, "base_amount")
        gst_dec = _parse_json_decimal(gst_rate, "gst_rate")
        tds_dec = _parse_json_decimal(tds_rate, "tds_rate")
        due_dt = _parse_iso_date(due_date, "due_date")
        issue_dt = _parse_iso_date(issue_date, "issue_date") if issue_date else None
        drafts = [
            ReminderDraft(offset_days=r.offset_days, subject=r.subject, body=r.body)
            for r in (reminders or [])
        ]

        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            ws = _require_workspace(db)
            try:
                inv = domain_create_invoice(
                    db,
                    ws,
                    client_name=client_name,
                    client_email=client_email,
                    description=description,
                    base_amount=base_dec,
                    gst_rate=gst_dec,
                    tds_rate=tds_dec,
                    due_date=due_dt,
                    issue_date=issue_dt,
                    client_gstin=client_gstin,
                    reminders=drafts,
                    status="sent",
                    created_via="claude",
                    today=workspace_today(ws),
                )
                db.commit()
                db.refresh(inv)
            except (ValueError, TypeError) as exc:
                db.rollback()
                raise ToolError(str(exc)) from exc

            rem_count, dates_str = _scheduled_dates_summary(inv)
            headline = (
                f"Invoice {inv.number} issued. No email has been sent to the client. "
                f"{rem_count} reminders are scheduled for {dates_str}."
            )
            details = _format_invoice_summary(
                inv, ws, settings.resolved_public_base_url, include_details=True
            )
            return f"{headline}\n{details}"

    @mcp.tool(
        description=(
            "List invoices in the authenticated CollectFlow workspace, with optional "
            "filters for status ('draft', 'issued', 'partially_paid', 'paid', 'overdue', "
            "'cancelled') and/or case-insensitive partial client_name match. Automatically "
            "refreshes overdue invoice statuses against today's date in Asia/Kolkata before "
            "returning invoice numbers, clients, due dates, server-computed receivable/balance "
            "due, flags count, and public pay links."
        ),
        structured_output=False,
    )
    def list_invoices(
        status: str | None = None,
        client_name: str | None = None,
    ) -> str:
        settings = get_settings()
        valid_public_statuses = (
            "draft",
            "issued",
            "partially_paid",
            "paid",
            "overdue",
            "cancelled",
        )
        status_filter = status.strip().lower() if status else None
        if status_filter == "issued":
            status_filter = "sent"
        elif status_filter and status_filter not in (*valid_public_statuses, "sent"):
            raise ToolError(
                f"Invalid status filter {status!r}. Choose one of: "
                + ", ".join(valid_public_statuses)
                + "."
            )

        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            ws = _require_workspace(db)
            refresh_overdue_invoices(db, workspace_id=ws.id, today=workspace_today(ws))
            db.commit()

            stmt = (
                select(Invoice)
                .where(Invoice.workspace_id == ws.id)
                .order_by(Invoice.id.desc())
            )
            if status_filter:
                stmt = stmt.where(Invoice.status == status_filter)
            rows = db.scalars(stmt).all()

            if client_name and client_name.strip():
                needle = client_name.strip().lower()
                rows = [r for r in rows if needle in r.client_name.lower()]

            if not rows:
                return "No invoices found matching the requested filters."

            lines = [f"Found {len(rows)} invoice(s) in {ws.business_name}:"]
            for inv in rows:
                flag_note = f" | {len(inv.flags)} flag(s)" if inv.flags else ""
                claim_note = " | PAYER CLAIM PENDING" if inv.payer_marked_paid else ""
                pay_link = build_pay_link(inv.public_token, settings.resolved_public_base_url)
                lines.append(
                    f"- {inv.number} | {inv.client_name} | {_display_invoice_status(inv.status)} | "
                    f"Due {inv.due_date.isoformat()} | Balance {format_inr(inv.balance_due, True)} "
                    f"(of {format_inr(inv.expected_receivable, True)}){flag_note}{claim_note} | {pay_link}"
                )
            return "\n".join(lines)

    @mcp.tool(
        description=(
            "Retrieve full details for a single invoice by its invoice number (e.g. "
            "'CF-0001'). Returns client details, server-computed base/GST/total/TDS/expected "
            "receivable/paid/balance due, status, payer claim state, public pay link, owner "
            "edit link, scheduled/delivered reminders, payment history, and warning flags."
        ),
        structured_output=False,
    )
    def get_invoice(invoice_number: str) -> str:
        settings = get_settings()
        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            ws = _require_workspace(db)
            refresh_overdue_invoices(db, workspace_id=ws.id, today=workspace_today(ws))
            inv = _find_invoice_by_number(db, ws.id, invoice_number)
            db.commit()
            return _format_invoice_summary(
                inv, ws, settings.resolved_public_base_url, include_details=True
            )

    @mcp.tool(
        description=(
            "Update one or more fields on an existing invoice identified by invoice_number "
            "(e.g. 'CF-0001'). Updatable fields: client_name, client_email, client_gstin "
            "(pass empty string '' to clear), description, base_amount, gst_rate, tds_rate, "
            "issue_date (YYYY-MM-DD), due_date (YYYY-MM-DD), status ('draft', 'issued', or "
            "'cancelled'), and reminders_paused (true/false). Server recomputes all money, "
            "balances, status transitions, and flags automatically, and skips unsent "
            "reminders if status is set to 'cancelled'."
        ),
        structured_output=False,
    )
    def update_invoice(
        invoice_number: str,
        client_name: str | None = None,
        client_email: str | None = None,
        client_gstin: str | None = None,
        description: str | None = None,
        base_amount: str | int | float | None = None,
        gst_rate: str | int | float | None = None,
        tds_rate: str | int | float | None = None,
        issue_date: str | None = None,
        due_date: str | None = None,
        status: str | None = None,
        reminders_paused: bool | None = None,
    ) -> str:
        settings = get_settings()
        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            ws = _require_workspace(db)
            inv = _find_invoice_by_number(db, ws.id, invoice_number)

            try:
                norm_status = status.strip().lower() if status is not None else None
                if norm_status == "issued":
                    norm_status = "sent"

                if norm_status == "cancelled":
                    inv = cancel_invoice(
                        db, inv, actor="claude", reason="Cancelled via Claude MCP tool"
                    )
                else:
                    updates: dict[str, Any] = {}
                    if client_name is not None:
                        updates["client_name"] = client_name
                    if client_email is not None:
                        updates["client_email"] = client_email
                    if client_gstin is not None:
                        updates["client_gstin"] = client_gstin
                    if description is not None:
                        updates["description"] = description
                    if base_amount is not None:
                        updates["base_amount"] = _parse_json_decimal(
                            base_amount, "base_amount"
                        )
                    if gst_rate is not None:
                        updates["gst_rate"] = _parse_json_decimal(gst_rate, "gst_rate")
                    if tds_rate is not None:
                        updates["tds_rate"] = _parse_json_decimal(tds_rate, "tds_rate")
                    if issue_date is not None:
                        updates["issue_date"] = _parse_iso_date(issue_date, "issue_date")
                    if due_date is not None:
                        updates["due_date"] = _parse_iso_date(due_date, "due_date")
                    if norm_status is not None:
                        updates["status"] = norm_status
                    if reminders_paused is not None:
                        updates["reminders_paused"] = reminders_paused

                    if not updates:
                        raise ToolError(
                            "Provide at least one field to update on the invoice."
                        )

                    inv = domain_update_invoice(
                        db, inv, actor="claude", today=workspace_today(ws), **updates
                    )

                db.commit()
                db.refresh(inv)
            except ToolError:
                db.rollback()
                raise
            except (ValueError, TypeError) as exc:
                db.rollback()
                raise ToolError(str(exc)) from exc

            details = _format_invoice_summary(
                inv, ws, settings.resolved_public_base_url, include_details=True
            )
            return f"Updated {inv.number}. No email was triggered by this update.\n{details}"

    @mcp.tool(
        description=(
            "Record a confirmed payment (partial or full) against an invoice identified by "
            "invoice_number (e.g. 'CF-0001'). Pass amount in INR, optional paid_on date "
            "(YYYY-MM-DD, defaults to today in Asia/Kolkata), and optional note (such as "
            "UTR/NEFT reference or TDS remark). The server updates amount_paid, balance_due, "
            "status ('partially_paid' or 'paid'), and flags (including rounding tolerance or "
            "possible TDS deduction advisories), so any future reminder renders the updated "
            "{amount_due}."
        ),
        structured_output=False,
    )
    def record_payment(
        invoice_number: str,
        amount: str | int | float,
        paid_on: str | None = None,
        note: str | None = None,
    ) -> str:
        settings = get_settings()
        amt_dec = _parse_json_decimal(amount, "amount")
        paid_dt = _parse_iso_date(paid_on, "paid_on") if paid_on else None

        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            ws = _require_workspace(db)
            inv = _find_invoice_by_number(db, ws.id, invoice_number)
            try:
                inv, payment = domain_record_payment(
                    db,
                    inv,
                    amount=amt_dec,
                    paid_on=paid_dt,
                    note=note,
                    recorded_by="claude",
                    confirmed=True,
                    today=workspace_today(ws),
                )
                db.commit()
                db.refresh(inv)
            except (ValueError, TypeError) as exc:
                db.rollback()
                raise ToolError(str(exc)) from exc

            summary = _format_invoice_summary(
                inv, ws, settings.resolved_public_base_url, include_details=False
            )
            return (
                f"Recorded payment of {format_inr(payment.amount, True)} on "
                f"{payment.paid_on.isoformat()} for {inv.number}. Ledger updated (no email dispatched).\n"
                f"{summary}"
            )

    @mcp.tool(
        description=(
            "Replace all unsent (scheduled or failed) reminders on an invoice while "
            "preserving reminders that have already been delivered or skipped. Pass "
            "invoice_number and a list of reminders [{offset_days, subject, body}]. Use "
            "placeholders {client_name}, {invoice_number}, {amount_due}, {due_date}, "
            "{pay_link}, and {business_name}; always include {pay_link} in each body. "
            "Returns the updated reminder schedule, links, and any server warning flags."
        ),
        structured_output=False,
    )
    def set_reminders(
        invoice_number: str,
        reminders: list[ReminderInput],
    ) -> str:
        settings = get_settings()
        drafts = [
            ReminderDraft(offset_days=r.offset_days, subject=r.subject, body=r.body)
            for r in reminders
        ]

        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            ws = _require_workspace(db)
            inv = _find_invoice_by_number(db, ws.id, invoice_number)
            try:
                replace_unsent_reminders(
                    db, inv, drafts, actor="claude", today=workspace_today(ws)
                )
                db.commit()
                db.refresh(inv)
            except (ValueError, TypeError) as exc:
                db.rollback()
                raise ToolError(str(exc)) from exc

            rem_count, dates_str = _scheduled_dates_summary(inv)
            details = _format_invoice_summary(
                inv, ws, settings.resolved_public_base_url, include_details=True
            )
            return (
                f"Updated reminders on {inv.number}. No email has been sent to the client. "
                f"{rem_count} reminders are scheduled for {dates_str}.\n{details}"
            )

    @mcp.tool(
        description=(
            "Get a receivables and collections summary for the authenticated workspace "
            "(Asia/Kolkata timezone): total outstanding, total overdue, amount collected "
            "this month, average days to collect paid invoices, overdue aging breakdown "
            "(current, 0-7 days, 8-30 days, 30+ days), and the top overdue clients."
        ),
        structured_output=False,
    )
    def get_collections_summary() -> str:
        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            ws = _require_workspace(db)
            summary = domain_get_summary(db, ws.id, today=workspace_today(ws))
            db.commit()

            avg_str = (
                f"{summary.avg_days_to_collect} days"
                if summary.avg_days_to_collect is not None
                else "N/A (no paid invoices yet)"
            )
            lines = [
                f"Collections Summary — {ws.business_name}",
                f"Total Outstanding: {format_inr(summary.outstanding, True)} ({summary.active_count} active invoice(s))",
                f"Total Overdue: {format_inr(summary.overdue, True)} ({summary.overdue_count} overdue invoice(s))",
                f"Collected This Month: {format_inr(summary.collected_this_month, True)}",
                f"Avg Days to Collect: {avg_str}",
                (
                    "Aging Breakdown: "
                    f"Current {format_inr(summary.aging_buckets['current'], True)} | "
                    f"0-7d {format_inr(summary.aging_buckets['0_7'], True)} | "
                    f"8-30d {format_inr(summary.aging_buckets['8_30'], True)} | "
                    f"30+d {format_inr(summary.aging_buckets['30_plus'], True)}"
                ),
            ]
            if summary.top_overdue_clients:
                lines.append("Top Overdue Clients:")
                for client in summary.top_overdue_clients:
                    lines.append(
                        f"  - {client['client_name']} <{client['client_email']}>: "
                        f"{format_inr(client['overdue_amount'], True)} "
                        f"({client['invoice_count']} invoice(s), oldest due "
                        f"{client['oldest_due_date'].isoformat()})"
                    )
            else:
                lines.append("Top Overdue Clients: None")
            return "\n".join(lines)

    @mcp.tool(
        description=(
            "Read-only. Returns expected cash arrival buckets (including already overdue), "
            "invoices expected to arrive late, estimated cost of delay, and per-client "
            "reliability with suggested_extra_lead_days. Read this first, then call "
            "set_reminders to move reminders earlier for late-paying clients."
        ),
        structured_output=False,
    )
    def get_cash_forecast() -> str:
        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            ws = _require_workspace(db)
            forecast = domain_get_cash_forecast(db, ws.id, today=workspace_today(ws))
            lines = [
                f"Cash Forecast — {ws.business_name} (as of {forecast.as_of.isoformat()})",
                f"Expected in Next 30 Days: {format_inr(forecast.expected_next_30, True)}",
                f"Due in Next 30 Days: {format_inr(forecast.due_next_30, True)}",
                f"Total Outstanding: {format_inr(forecast.total_outstanding, True)}",
                (
                    f"Expected to Arrive Late: {format_inr(forecast.late_expected_amount, True)} "
                    f"({forecast.late_expected_count} invoice(s), "
                    f"avg {forecast.avg_expected_delay_days} days past due)"
                ),
                (
                    f"Already Overdue: {format_inr(forecast.buckets['overdue'], True)} "
                    f"({forecast.bucket_counts['overdue']} invoice(s), timing uncertain)"
                ),
                (
                    f"Estimated Cost of Delay: {format_inr(forecast.cost_of_delay, False)} "
                    f"(estimate at {forecast.cost_of_capital_pct}%/yr)"
                ),
                f"Workspace Avg Delay: {forecast.workspace_avg_delay_days} day(s)",
                (
                    "Expected Arrival Buckets: "
                    f"Overdue {format_inr(forecast.buckets['overdue'], True)} ({forecast.bucket_counts['overdue']}) | "
                    f"0-7d {format_inr(forecast.buckets['0_7'], True)} ({forecast.bucket_counts['0_7']}) | "
                    f"8-14d {format_inr(forecast.buckets['8_14'], True)} ({forecast.bucket_counts['8_14']}) | "
                    f"15-21d {format_inr(forecast.buckets['15_21'], True)} ({forecast.bucket_counts['15_21']}) | "
                    f"22-30d {format_inr(forecast.buckets['22_30'], True)} ({forecast.bucket_counts['22_30']}) | "
                    f"Beyond 30d {format_inr(forecast.buckets['beyond_30'], True)} ({forecast.bucket_counts['beyond_30']})"
                ),
            ]
            open_clients = [c for c in forecast.clients if c.open_amount > Decimal("0")]
            if open_clients:
                lines.append("Per-Client Reliability (open invoices):")
                for c in open_clients:
                    on_time_str = (
                        f"{(c.on_time_rate * Decimal('100')):.0f}%"
                        if c.on_time_rate is not None
                        else "N/A"
                    )
                    lines.append(
                        f"  - {c.client_name} <{c.client_email}>: "
                        f"open {format_inr(c.open_amount, True)} | "
                        f"avg delay {c.avg_delay_days}d | on-time {on_time_str} | "
                        f"confidence {c.confidence} | paid {c.paid_count} | "
                        f"suggested_extra_lead_days {c.suggested_extra_lead_days}"
                    )
            else:
                lines.append("Per-Client Reliability (open invoices): None")
            return "\n".join(lines)

    return mcp


@dataclass(slots=True)
class MCPBundle:
    """Container holding the configured MCPServer and its StreamableHTTP ASGI app."""

    server: MCPServer
    http_app: ASGIApp


def create_mcp_bundle() -> MCPBundle:
    """Build an MCPServer configured for stateless Streamable HTTP with JSON responses."""
    mcp = build_mcp_server()
    starlette_mcp_app = mcp.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
    cors_mcp_app = CORSMiddleware(
        app=starlette_mcp_app,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
    )
    return MCPBundle(server=mcp, http_app=cors_mcp_app)


class MCPTokenAuthMiddleware:
    """ASGI middleware resolving workspace from /mcp/{mcp_token} without 307 redirects."""

    def __init__(self, app: ASGIApp, mcp_asgi_app: ASGIApp) -> None:
        self.app = app
        self.mcp_asgi_app = mcp_asgi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if path != "/mcp" and not path.startswith("/mcp/"):
            await self.app(scope, receive, send)
            return

        if path in ("/mcp", "/mcp/"):
            resp = JSONResponse(
                {
                    "error": (
                        "Missing MCP workspace token in URL. Expected /mcp/{mcp_token}."
                    )
                },
                status_code=401,
            )
            await resp(scope, receive, send)
            return

        token_part = path[len("/mcp/") :]
        if token_part.endswith("/"):
            token_part = token_part[:-1]

        if not token_part or "/" in token_part:
            resp = JSONResponse(
                {"error": "Invalid MCP URL format. Expected /mcp/{mcp_token}."},
                status_code=401,
            )
            await resp(scope, receive, send)
            return

        SessionFactory = get_session_factory()
        with SessionFactory() as db:
            workspace_id = db.scalar(
                select(Workspace.id).where(Workspace.mcp_token == token_part)
            )

        if workspace_id is None:
            resp = JSONResponse(
                {
                    "error": (
                        "Invalid MCP token. Copy the current MCP URL from your CollectFlow "
                        "Settings page and reconnect."
                    )
                },
                status_code=401,
            )
            await resp(scope, receive, send)
            return

        if scope.get("method") == "GET":
            accept_values = [
                v.decode("latin-1").lower()
                for k, v in scope.get("headers", ())
                if k.lower() == b"accept"
            ]
            accept_header = ",".join(accept_values)
            if "text/event-stream" not in accept_header:
                html_body = (
                    "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                    "<meta name='viewport' content='width=device-width, initial-scale=1'>"
                    "<title>CollectFlow MCP Endpoint</title>"
                    "<style>body{font-family:system-ui,-apple-system,sans-serif;"
                    "background:#f8fafc;color:#0f172a;margin:0;padding:48px 16px;"
                    "display:flex;justify-content:center;}"
                    ".card{max-width:520px;background:#fff;border:1px solid #e2e8f0;"
                    "border-radius:12px;padding:24px;box-shadow:0 1px 3px rgba(15,23,42,.06);}"
                    "h1{margin:0 0 12px;font-size:18px;}p{margin:0;color:#475569;line-height:1.5;}</style>"
                    "</head><body><main class='card'><h1>CollectFlow MCP Endpoint</h1>"
                    "<p>This is the CollectFlow MCP endpoint. Add this URL as a custom connector "
                    "in Claude (Customize > Connectors > Add custom connector). "
                    "It is not meant to be opened in a browser.</p></main></body></html>"
                )
                resp = HTMLResponse(html_body, status_code=200)
                await resp(scope, receive, send)
                return

        forwarded_scope = dict(scope)
        forwarded_scope["path"] = "/"
        forwarded_scope["raw_path"] = b"/"
        forwarded_scope["root_path"] = ""

        ctx_token = _current_workspace_id.set(workspace_id)
        try:
            await self.mcp_asgi_app(forwarded_scope, receive, send)
        finally:
            _current_workspace_id.reset(ctx_token)
