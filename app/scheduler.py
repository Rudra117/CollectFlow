"""Background APScheduler reminder engine with idempotent atomic claim and retries."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_session_factory
from app.domain.invoices import refresh_overdue_invoices
from app.domain.reminders import render_reminder_for_invoice, scheduled_send_date
from app.models import AuditLog, Invoice, OutboxEmail, Reminder, Workspace
from app.time_utils import IST, now_ist, today_ist

logger = logging.getLogger(__name__)
MAX_RETRY_ATTEMPTS = 3


def workspace_today(workspace: Workspace) -> date:
    """Return today's date in IST plus any demo clock offset on demo workspaces."""
    offset = workspace.demo_day_offset if workspace.is_demo else 0
    return today_ist() + timedelta(days=offset)


def run_due_reminders(
    db: Session,
    *,
    workspace_id: int | None = None,
    base_url: str | None = None,
    deliver_non_sandbox: Callable[[Reminder, Invoice, Workspace, str, str], None] | None = None,
) -> dict[str, int]:
    """Refresh overdue statuses and process all due scheduled reminders idempotently."""
    settings = get_settings()
    eff_base_url = (base_url or settings.resolved_public_base_url).rstrip("/")

    ws_stmt = select(Workspace)
    if workspace_id is not None:
        ws_stmt = ws_stmt.where(Workspace.id == workspace_id)
    workspaces = db.scalars(ws_stmt).all()

    overdue_updated = 0
    ws_dates: dict[int, date] = {}
    for ws in workspaces:
        eff_today = workspace_today(ws)
        ws_dates[ws.id] = eff_today
        overdue_updated += refresh_overdue_invoices(db, workspace_id=ws.id, today=eff_today)
    db.commit()

    cand_stmt = (
        select(Reminder.id, Reminder.offset_days, Invoice.due_date, Invoice.workspace_id)
        .join(Invoice, Reminder.invoice_id == Invoice.id)
        .where(
            Reminder.status == "scheduled",
            Invoice.status.in_(("sent", "partially_paid", "overdue")),
            Invoice.reminders_paused.is_(False),
        )
        .order_by(Invoice.due_date.asc(), Reminder.offset_days.asc(), Reminder.id.asc())
    )
    if workspace_id is not None:
        cand_stmt = cand_stmt.where(Invoice.workspace_id == workspace_id)

    candidates = db.execute(cand_stmt).all()
    due_ids = [
        rem_id
        for rem_id, offset_days, due_dt, ws_id in candidates
        if ws_id in ws_dates and scheduled_send_date(due_dt, offset_days) <= ws_dates[ws_id]
    ]

    sent_count = 0
    failed_count = 0

    for rem_id in due_ids:
        # Atomic compare-and-swap prevents duplicate sends across overlapping runs/restarts.
        claim_res = db.execute(
            update(Reminder)
            .where(Reminder.id == rem_id, Reminder.status == "scheduled")
            .values(status="processing")
        )
        db.commit()
        if claim_res.rowcount != 1:
            continue

        rem = db.scalar(
            select(Reminder)
            .options(selectinload(Reminder.invoice).selectinload(Invoice.workspace))
            .where(Reminder.id == rem_id)
        )
        if rem is None or rem.invoice is None or rem.invoice.workspace is None:
            continue

        inv = rem.invoice
        ws = inv.workspace
        if inv.status in ("paid", "cancelled", "draft"):
            rem.status = "skipped"
            db.commit()
            continue
        if inv.reminders_paused:
            rem.status = "scheduled"
            db.commit()
            continue

        try:
            rendered_subject, rendered_body = render_reminder_for_invoice(
                rem, inv, ws, eff_base_url
            )
            if ws.sandbox_mode:
                db.add(
                    OutboxEmail(
                        workspace_id=ws.id,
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
            else:
                if deliver_non_sandbox is not None:
                    deliver_non_sandbox(rem, inv, ws, rendered_subject, rendered_body)
                else:
                    raise RuntimeError(
                        "SMTP delivery is disabled in this release; enable sandbox mode to preview in Outbox."
                    )

            rem.status = "sent"
            rem.sent_at = now_ist()
            rem.error = None
            db.add(
                AuditLog(
                    invoice_id=inv.id,
                    actor="system",
                    action="reminder_sent_outbox" if ws.sandbox_mode else "reminder_sent",
                    detail={
                        "reminder_id": rem.id,
                        "offset_days": rem.offset_days,
                        "to": inv.client_email,
                        "subject": rendered_subject,
                        "delivery_mode": "sandbox" if ws.sandbox_mode else "smtp",
                    },
                )
            )
            db.commit()
            sent_count += 1
        except Exception as exc:
            db.rollback()
            rem_reload = db.get(Reminder, rem_id)
            if rem_reload is not None:
                rem_reload.retry_count += 1
                err_msg = str(exc).strip() or exc.__class__.__name__
                rem_reload.error = err_msg[:500]
                if rem_reload.retry_count >= MAX_RETRY_ATTEMPTS:
                    rem_reload.status = "failed"
                    failed_count += 1
                    action = "reminder_failed"
                else:
                    rem_reload.status = "scheduled"
                    action = "reminder_retry_scheduled"
                db.add(
                    AuditLog(
                        invoice_id=inv.id,
                        actor="system",
                        action=action,
                        detail={
                            "reminder_id": rem_reload.id,
                            "offset_days": rem_reload.offset_days,
                            "retry_count": rem_reload.retry_count,
                            "error": rem_reload.error,
                        },
                    )
                )
                db.commit()

    return {
        "sent": sent_count,
        "failed": failed_count,
        "overdue_updated": overdue_updated,
    }


def _scheduler_tick() -> None:
    SessionFactory = get_session_factory()
    try:
        with SessionFactory() as db:
            run_due_reminders(db)
    except Exception:
        logger.exception("Reminder scheduler tick failed.")


def start_reminder_scheduler() -> BackgroundScheduler:
    """Create and start a single-process 60-second APScheduler instance."""
    scheduler = BackgroundScheduler(timezone=IST)
    scheduler.add_job(
        _scheduler_tick,
        trigger=IntervalTrigger(seconds=60),
        id="collectflow_due_reminders",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.start()
    return scheduler
