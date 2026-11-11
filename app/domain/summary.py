"""Collections summary, aging breakdown, and overdue client aggregations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.domain.invoices import refresh_overdue_invoices
from app.domain.money import ZERO
from app.models import Invoice
from app.time_utils import today_ist


@dataclass(frozen=True, slots=True)
class CollectionsSummary:
    """Aggregated workspace receivable metrics."""

    outstanding: Decimal
    overdue: Decimal
    collected_this_month: Decimal
    avg_days_to_collect: Decimal | None
    aging_buckets: dict[str, Decimal]
    top_overdue_clients: list[dict[str, Any]]
    active_count: int
    overdue_count: int


def get_collections_summary(
    db: Session,
    workspace_id: int,
    *,
    today: date | None = None,
) -> CollectionsSummary:
    """Compute workspace collections KPIs, aging breakdown, and top overdue clients."""
    ref_today = today or today_ist()
    refresh_overdue_invoices(db, workspace_id=workspace_id, today=ref_today)

    invoices = db.scalars(
        select(Invoice)
        .options(selectinload(Invoice.payments))
        .where(Invoice.workspace_id == workspace_id)
    ).all()

    outstanding = ZERO
    overdue = ZERO
    collected_this_month = ZERO
    active_count = 0
    overdue_count = 0
    collection_days: list[int] = []
    aging: dict[str, Decimal] = {
        "current": ZERO,
        "0_7": ZERO,
        "8_30": ZERO,
        "30_plus": ZERO,
    }
    client_overdue: dict[str, dict[str, Any]] = {}

    for inv in invoices:
        if inv.status != "cancelled":
            for pay in inv.payments:
                if (
                    pay.confirmed
                    and pay.paid_on.year == ref_today.year
                    and pay.paid_on.month == ref_today.month
                ):
                    collected_this_month += pay.amount

        if inv.status == "paid":
            confirmed_dates = [p.paid_on for p in inv.payments if p.confirmed]
            settled_date = max(confirmed_dates) if confirmed_dates else (
                inv.paid_at.date() if inv.paid_at else inv.issue_date
            )
            days = max(0, (settled_date - inv.issue_date).days)
            collection_days.append(days)
            continue

        if inv.status in ("sent", "partially_paid", "overdue") and inv.balance_due > ZERO:
            active_count += 1
            outstanding += inv.balance_due
            days_past_due = (ref_today - inv.due_date).days

            if days_past_due > 0 or inv.status == "overdue":
                overdue += inv.balance_due
                overdue_count += 1
                if days_past_due <= 7:
                    aging["0_7"] += inv.balance_due
                elif days_past_due <= 30:
                    aging["8_30"] += inv.balance_due
                else:
                    aging["30_plus"] += inv.balance_due

                key = inv.client_email.strip().lower()
                bucket = client_overdue.get(key)
                if bucket is None:
                    client_overdue[key] = {
                        "client_name": inv.client_name,
                        "client_email": inv.client_email,
                        "overdue_amount": inv.balance_due,
                        "invoice_count": 1,
                        "oldest_due_date": inv.due_date,
                    }
                else:
                    bucket["overdue_amount"] += inv.balance_due
                    bucket["invoice_count"] += 1
                    if inv.due_date < bucket["oldest_due_date"]:
                        bucket["oldest_due_date"] = inv.due_date
            else:
                aging["current"] += inv.balance_due

    avg_days: Decimal | None = None
    if collection_days:
        avg_days = (Decimal(sum(collection_days)) / Decimal(len(collection_days))).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP
        )

    top_clients = sorted(
        client_overdue.values(),
        key=lambda item: item["overdue_amount"],
        reverse=True,
    )[:5]

    return CollectionsSummary(
        outstanding=outstanding,
        overdue=overdue,
        collected_this_month=collected_this_month,
        avg_days_to_collect=avg_days,
        aging_buckets=aging,
        top_overdue_clients=top_clients,
        active_count=active_count,
        overdue_count=overdue_count,
    )
