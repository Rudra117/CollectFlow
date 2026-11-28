"""Cash arrival forecast based on per-client historical payment behavior."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.domain.money import ZERO
from app.models import Invoice
from app.time_utils import today_ist

_ONE_PLACE = Decimal("0.1")
_TWO_PLACES = Decimal("0.01")
_WHOLE = Decimal("1")
_DAYS_IN_YEAR = Decimal("365")


@dataclass(frozen=True, slots=True)
class ClientForecastProfile:
    """Historical payment behavior and forecast confidence for one client."""

    client_name: str
    client_email: str
    paid_count: int
    avg_delay_days: Decimal
    on_time_rate: Decimal | None
    confidence: str  # "ok" | "low" | "no history"
    open_balance: Decimal
    suggested_extra_lead_days: int

    @property
    def open_amount(self) -> Decimal:
        """Alias for open_balance used by forecast consumers."""
        return self.open_balance


@dataclass(frozen=True, slots=True)
class CashForecast:
    """Workspace-level cash arrival forecast and bucket breakdown."""

    as_of: date
    total_outstanding: Decimal
    expected_next_30: Decimal
    due_next_30: Decimal
    buckets: dict[str, Decimal]  # overdue, 0_7, 8_14, 15_21, 22_30, beyond_30
    bucket_counts: dict[str, int]
    late_expected_amount: Decimal
    late_expected_count: int
    avg_expected_delay_days: Decimal
    cost_of_delay: Decimal
    cost_of_capital_pct: int
    has_history: bool
    workspace_avg_delay_days: Decimal
    clients: list[ClientForecastProfile]


def _round_1(val: Decimal) -> Decimal:
    return val.quantize(_ONE_PLACE, rounding=ROUND_HALF_UP)


def _round_2(val: Decimal) -> Decimal:
    return val.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def get_cash_forecast(
    db: Session,
    workspace_id: int,
    *,
    today: date | None = None,
    cost_of_capital_pct: int | None = None,
) -> CashForecast:
    """Compute expected cash arrival buckets from historical confirmed payments."""
    ref_today = today or today_ist()
    effective_pct = (
        get_settings().cost_of_capital_pct
        if cost_of_capital_pct is None
        else cost_of_capital_pct
    )
    rate = Decimal(effective_pct) / Decimal("100")

    invoices = db.scalars(
        select(Invoice)
        .options(selectinload(Invoice.payments))
        .where(Invoice.workspace_id == workspace_id)
    ).all()

    client_names: dict[str, str] = {}
    client_raw_delays: dict[str, list[int]] = {}
    client_display_emails: dict[str, str] = {}
    all_raw_delays: list[int] = []

    for inv in invoices:
        email_key = inv.client_email.strip().lower()
        client_names.setdefault(email_key, inv.client_name)
        client_display_emails.setdefault(email_key, inv.client_email)

        if inv.status != "paid":
            continue

        confirmed_dates = [p.paid_on for p in inv.payments if p.confirmed]
        if not confirmed_dates:
            continue

        last_paid_on = max(confirmed_dates)
        raw_delay = (last_paid_on - inv.due_date).days
        client_raw_delays.setdefault(email_key, []).append(raw_delay)
        all_raw_delays.append(raw_delay)

    has_ws_history = len(all_raw_delays) > 0
    if has_ws_history:
        ws_raw_avg = Decimal(sum(all_raw_delays)) / Decimal(len(all_raw_delays))
        ws_avg_delay = max(Decimal("0.0"), _round_1(ws_raw_avg))
    else:
        ws_avg_delay = Decimal("0.0")

    def _client_stats(email_key: str) -> tuple[Decimal, Decimal | None, str, int]:
        delays = client_raw_delays.get(email_key, [])
        paid_count = len(delays)
        if paid_count > 0:
            on_time_count = sum(1 for d in delays if d <= 0)
            on_time_rate: Decimal | None = _round_2(
                Decimal(on_time_count) / Decimal(paid_count)
            )
        else:
            on_time_rate = None

        if paid_count >= 2:
            raw_avg = Decimal(sum(delays)) / Decimal(paid_count)
            avg_delay = max(Decimal("0.0"), _round_1(raw_avg))
            confidence = "ok"
        elif has_ws_history:
            avg_delay = ws_avg_delay
            confidence = "low"
        else:
            avg_delay = Decimal("0.0")
            confidence = "no history"
        return avg_delay, on_time_rate, confidence, paid_count

    buckets: dict[str, Decimal] = {
        "overdue": ZERO,
        "0_7": ZERO,
        "8_14": ZERO,
        "15_21": ZERO,
        "22_30": ZERO,
        "beyond_30": ZERO,
    }
    bucket_counts: dict[str, int] = {
        "overdue": 0,
        "0_7": 0,
        "8_14": 0,
        "15_21": 0,
        "22_30": 0,
        "beyond_30": 0,
    }
    total_outstanding = ZERO
    due_next_30 = ZERO
    due_cutoff = ref_today + timedelta(days=30)
    client_open_balance: dict[str, Decimal] = {}
    late_expected_amount = ZERO
    late_expected_count = 0
    late_expected_delay_sum = 0
    raw_cost_of_delay = ZERO

    for inv in invoices:
        if inv.status in ("draft", "cancelled", "paid") or inv.balance_due <= ZERO:
            continue

        # Use inv.balance_due because app/domain/summary.py computes `outstanding` as
        # the sum of `inv.balance_due` across active unpaid/partially_paid/overdue
        # invoices (already net of confirmed partial payments and TDS).
        amt = inv.balance_due
        total_outstanding += amt

        email_key = inv.client_email.strip().lower()
        client_open_balance[email_key] = client_open_balance.get(email_key, ZERO) + amt

        if ref_today <= inv.due_date <= due_cutoff:
            due_next_30 += amt

        if inv.due_date < ref_today:
            buckets["overdue"] += amt
            bucket_counts["overdue"] += 1
            days_late = (ref_today - inv.due_date).days
            raw_cost_of_delay += amt * rate * Decimal(days_late) / _DAYS_IN_YEAR
            continue

        avg_delay, _, _, _ = _client_stats(email_key)
        delay_days_int = int(avg_delay.quantize(_WHOLE, rounding=ROUND_HALF_UP))
        expected_date = max(inv.due_date + timedelta(days=delay_days_int), ref_today)
        delta_days = (expected_date - ref_today).days

        if delta_days <= 7:
            buckets["0_7"] += amt
            bucket_counts["0_7"] += 1
        elif delta_days <= 14:
            buckets["8_14"] += amt
            bucket_counts["8_14"] += 1
        elif delta_days <= 21:
            buckets["15_21"] += amt
            bucket_counts["15_21"] += 1
        elif delta_days <= 30:
            buckets["22_30"] += amt
            bucket_counts["22_30"] += 1
        else:
            buckets["beyond_30"] += amt
            bucket_counts["beyond_30"] += 1

        if expected_date > inv.due_date:
            late_days = (expected_date - inv.due_date).days
            late_expected_amount += amt
            late_expected_count += 1
            late_expected_delay_sum += late_days
            raw_cost_of_delay += amt * rate * Decimal(late_days) / _DAYS_IN_YEAR

    expected_next_30 = (
        buckets["0_7"] + buckets["8_14"] + buckets["15_21"] + buckets["22_30"]
    )
    avg_expected_delay_days = (
        _round_1(Decimal(late_expected_delay_sum) / Decimal(late_expected_count))
        if late_expected_count > 0
        else Decimal("0.0")
    )
    cost_of_delay = raw_cost_of_delay.quantize(_WHOLE, rounding=ROUND_HALF_UP)

    all_keys = set(client_raw_delays.keys()) | set(client_open_balance.keys())
    clients: list[ClientForecastProfile] = []
    for email_key in all_keys:
        avg_delay, on_time_rate, confidence, paid_count = _client_stats(email_key)
        suggested_lead = min(
            int(avg_delay.quantize(_WHOLE, rounding=ROUND_HALF_UP)),
            10,
        )
        clients.append(
            ClientForecastProfile(
                client_name=client_names.get(email_key, email_key),
                client_email=client_display_emails.get(email_key, email_key),
                paid_count=paid_count,
                avg_delay_days=avg_delay,
                on_time_rate=on_time_rate,
                confidence=confidence,
                open_balance=client_open_balance.get(email_key, ZERO),
                suggested_extra_lead_days=suggested_lead,
            )
        )

    clients.sort(key=lambda c: (c.open_balance, c.paid_count, c.client_name.lower()), reverse=True)

    return CashForecast(
        as_of=ref_today,
        total_outstanding=total_outstanding,
        expected_next_30=expected_next_30,
        due_next_30=due_next_30,
        buckets=buckets,
        bucket_counts=bucket_counts,
        late_expected_amount=late_expected_amount,
        late_expected_count=late_expected_count,
        avg_expected_delay_days=avg_expected_delay_days,
        cost_of_delay=cost_of_delay,
        cost_of_capital_pct=effective_pct,
        has_history=has_ws_history,
        workspace_avg_delay_days=ws_avg_delay,
        clients=clients,
    )
