"""Tests for cash forecast domain logic, dashboard card, demo clock, isolation, and MCP tool."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from app.config import get_settings
from app.db import get_session_factory, reset_db_globals
from app.domain.forecast import get_cash_forecast
from app.domain.invoices import (
    cancel_invoice,
    create_invoice,
    record_payer_claim,
    record_payment,
)
from app.domain.money import ZERO
from app.domain.summary import get_collections_summary
from app.main import create_app
from app.models import Workspace
from app.scheduler import workspace_today
from app.security import generate_mcp_token, hash_password
from app.seed import get_or_create_demo_workspace, seed_demo_invoices
from app.time_utils import today_ist


@pytest.fixture()
def forecast_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    db_path = tmp_path / "forecast_test.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://collectflow.example")
    monkeypatch.setenv("SESSION_SECRET", "test-forecast-secret-key-123456")
    get_settings.cache_clear()
    reset_db_globals()

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.attributes["database_url"] = db_url
    command.upgrade(alembic_cfg, "head")

    SessionFactory = get_session_factory()
    with SessionFactory() as db:
        ws1 = Workspace(
            name="Forecast Studio",
            owner_username="demo",
            password_hash=hash_password("demo-collectflow"),
            mcp_token=generate_mcp_token(),
            business_name="Forecast Studio LLP",
            upi_id="demo@upi",
            sender_email="billing@forecast.in",
            sandbox_mode=True,
            is_demo=True,
        )
        ws2 = Workspace(
            name="Other Studio",
            owner_username="other",
            password_hash=hash_password("other-pass-123"),
            mcp_token=generate_mcp_token(),
            business_name="Other Studio LLP",
            upi_id="other@upi",
            sender_email="billing@other.in",
            sandbox_mode=True,
            is_demo=False,
        )
        db.add_all([ws1, ws2])
        db.commit()
        db.refresh(ws1)
        db.refresh(ws2)
        ws1_id = ws1.id
        ws2_id = ws2.id
        ws1_token = ws1.mcp_token

    try:
        yield {
            "session_factory": SessionFactory,
            "ws1_id": ws1_id,
            "ws2_id": ws2_id,
            "ws1_token": ws1_token,
        }
    finally:
        reset_db_globals()
        get_settings.cache_clear()


def _make_paid_invoice(
    db: Session,
    ws: Workspace,
    *,
    client_name: str,
    client_email: str,
    base_amount: str,
    due_date: date,
    paid_on: date,
    today: date,
) -> None:
    inv = create_invoice(
        db,
        ws,
        client_name=client_name,
        client_email=client_email,
        description="Historical work",
        base_amount=base_amount,
        gst_rate="18",
        tds_rate="0",
        issue_date=due_date - timedelta(days=15),
        due_date=due_date,
        today=today,
    )
    record_payment(
        db,
        inv,
        amount=str(inv.expected_receivable),
        paid_on=paid_on,
        recorded_by="owner",
        today=today,
    )


def test_late_payer_lands_in_later_bucket_and_invariant_holds(forecast_env: dict) -> None:
    today = date(2026, 11, 10)
    with forecast_env["session_factory"]() as db:
        ws1 = db.get(Workspace, forecast_env["ws1_id"])
        assert ws1 is not None

        # Chronic late payer: +12d and +14d -> avg 13.0d, on_time_rate 0.00, confidence "ok"
        _make_paid_invoice(
            db,
            ws1,
            client_name="Late Co",
            client_email="ap@late.in",
            base_amount="10000",
            due_date=today - timedelta(days=40),
            paid_on=today - timedelta(days=28),
            today=today,
        )
        _make_paid_invoice(
            db,
            ws1,
            client_name="Late Co",
            client_email="ap@late.in",
            base_amount="10000",
            due_date=today - timedelta(days=20),
            paid_on=today - timedelta(days=6),
            today=today,
        )

        # Open invoice due in 4 days (0-7d by due_date), expected arrival = 4 + 13 = 17d (15-21d bucket!)
        create_invoice(
            db,
            ws1,
            client_name="Late Co",
            client_email="ap@late.in",
            description="Open sprint",
            base_amount="10000",
            gst_rate="18",
            due_date=today + timedelta(days=4),
            today=today,
        )
        # Open invoice far in future -> beyond_30 bucket
        create_invoice(
            db,
            ws1,
            client_name="Late Co",
            client_email="ap@late.in",
            description="Future milestone",
            base_amount="20000",
            gst_rate="18",
            due_date=today + timedelta(days=35),
            today=today,
        )
        db.commit()

        forecast = get_cash_forecast(db, ws1.id, today=today)
        summary = get_collections_summary(db, ws1.id, today=today)

        assert forecast.buckets["0_7"] == ZERO
        assert forecast.buckets["15_21"] == Decimal("11800.00")
        assert forecast.buckets["beyond_30"] == Decimal("23600.00")
        assert forecast.due_next_30 == Decimal("11800.00")
        assert forecast.expected_next_30 == Decimal("11800.00")
        assert sum(forecast.buckets.values(), ZERO) == forecast.total_outstanding
        assert forecast.total_outstanding == summary.outstanding

        late_profile = next(c for c in forecast.clients if c.client_email == "ap@late.in")
        assert late_profile.avg_delay_days == Decimal("13.0")
        assert late_profile.on_time_rate == Decimal("0.00")
        assert late_profile.confidence == "ok"


def test_low_history_fallback_and_negative_delay_clamp(forecast_env: dict) -> None:
    today = date(2026, 11, 10)
    with forecast_env["session_factory"]() as db:
        ws1 = db.get(Workspace, forecast_env["ws1_id"])
        assert ws1 is not None

        # Client A: 2 paid invoices, +10d and +10d -> ws avg = 10.0d
        for d in (40, 25):
            _make_paid_invoice(
                db,
                ws1,
                client_name="Slow Client",
                client_email="slow@client.in",
                base_amount="10000",
                due_date=today - timedelta(days=d),
                paid_on=today - timedelta(days=d - 10),
                today=today,
            )

        # Client B: 2 early invoices (-4d and -2d) -> avg_delay clamps to 0.0, on_time_rate 1.00
        for d, early in ((30, 4), (15, 2)):
            _make_paid_invoice(
                db,
                ws1,
                client_name="Early Client",
                client_email="early@client.in",
                base_amount="10000",
                due_date=today - timedelta(days=d),
                paid_on=today - timedelta(days=d + early),
                today=today,
            )

        # Workspace avg across 4 paid invoices: (10 + 10 - 4 - 2) / 4 = 3.5d
        # Client C: only 1 paid invoice -> fewer than 2 -> confidence "low", uses ws avg 3.5d (rounds to 4d)
        _make_paid_invoice(
            db,
            ws1,
            client_name="Newish Client",
            client_email="newish@client.in",
            base_amount="10000",
            due_date=today - timedelta(days=10),
            paid_on=today - timedelta(days=10),
            today=today,
        )
        # Open invoice due in 5 days -> 5 + round(2.8)
        # Wait: (10+10-4-2+0)/5 = 14/5 = 2.8 -> round(2.8) = 3 -> 5 + 3 = 8d -> 8_14 bucket!
        create_invoice(
            db,
            ws1,
            client_name="Newish Client",
            client_email="newish@client.in",
            description="Open work",
            base_amount="10000",
            gst_rate="18",
            due_date=today + timedelta(days=5),
            today=today,
        )
        db.commit()

        forecast = get_cash_forecast(db, ws1.id, today=today)
        assert forecast.workspace_avg_delay_days == Decimal("2.8")
        newish = next(c for c in forecast.clients if c.client_email == "newish@client.in")
        assert newish.confidence == "low"
        assert newish.avg_delay_days == Decimal("2.8")
        assert forecast.buckets["8_14"] == Decimal("11800.00")

        early = next(c for c in forecast.clients if c.client_email == "early@client.in")
        assert early.avg_delay_days == Decimal("0.0")
        assert early.on_time_rate == Decimal("1.00")


def test_no_history_and_exclusions_and_isolation(forecast_env: dict) -> None:
    today = date(2026, 11, 10)
    with forecast_env["session_factory"]() as db:
        ws1 = db.get(Workspace, forecast_env["ws1_id"])
        ws2 = db.get(Workspace, forecast_env["ws2_id"])
        assert ws1 is not None and ws2 is not None

        # Seed paid history in ws2 ONLY -> must NEVER leak into ws1
        _make_paid_invoice(
            db,
            ws2,
            client_name="Other Client",
            client_email="ap@other.in",
            base_amount="50000",
            due_date=today - timedelta(days=30),
            paid_on=today - timedelta(days=10),
            today=today,
        )

        # In ws1: no paid invoices. Create open, draft, cancelled, and unconfirmed payer claim
        inv_open = create_invoice(
            db,
            ws1,
            client_name="Fresh Client",
            client_email="fresh@client.in",
            description="Active",
            base_amount="10000",
            gst_rate="18",
            due_date=today + timedelta(days=3),
            today=today,
        )
        # Unconfirmed payer claim must NOT count as paid history or reduce balance_due
        record_payer_claim(db, inv_open, today=today)

        create_invoice(
            db,
            ws1,
            client_name="Draft Client",
            client_email="draft@client.in",
            description="Draft",
            base_amount="10000",
            due_date=today + timedelta(days=3),
            status="draft",
            today=today,
        )
        inv_cancel = create_invoice(
            db,
            ws1,
            client_name="Cancel Client",
            client_email="cancel@client.in",
            description="Cancelled",
            base_amount="10000",
            due_date=today + timedelta(days=3),
            today=today,
        )
        cancel_invoice(db, inv_cancel)
        db.commit()

        forecast = get_cash_forecast(db, ws1.id, today=today)
        assert forecast.workspace_avg_delay_days == Decimal("0.0")
        assert forecast.total_outstanding == Decimal("11800.00")
        assert forecast.buckets["0_7"] == Decimal("11800.00")
        assert sum(forecast.buckets.values(), ZERO) == forecast.total_outstanding
        emails = {c.client_email for c in forecast.clients}
        assert emails == {"fresh@client.in"}
        fresh = forecast.clients[0]
        assert fresh.confidence == "no history"
        assert fresh.avg_delay_days == Decimal("0.0")


def test_demo_clock_shifts_expected_dates_and_mcp_and_dashboard(forecast_env: dict) -> None:
    with forecast_env["session_factory"]() as db:
        ws1 = db.get(Workspace, forecast_env["ws1_id"])
        assert ws1 is not None
        seed_demo_invoices(db, ws1, reset=False)

        base_today = workspace_today(ws1)
        f0 = get_cash_forecast(db, ws1.id, today=base_today)
        # CF-0003 (Verve, 58k due +3d, avg delay 5d -> expected +8d -> 8_14)
        # CF-0004 (Deccan, 64.8k due +12d, ws avg delay -> expected later)
        assert sum(f0.buckets.values(), ZERO) == f0.total_outstanding
        assert f0.buckets["8_14"] >= Decimal("58000.00")

        # Advance demo clock +7 days -> CF-0003 (due +3d) becomes overdue and cost_of_delay rises!
        ws1.demo_day_offset = 7
        db.commit()
        shifted_today = workspace_today(ws1)
        assert shifted_today == base_today + timedelta(days=7)

        f7 = get_cash_forecast(db, ws1.id, today=shifted_today)
        assert sum(f7.buckets.values(), ZERO) == f7.total_outstanding
        assert f7.buckets["overdue"] > f0.buckets["overdue"]
        assert f7.cost_of_delay > f0.cost_of_delay

        # Reset clock back to 0 for UI/MCP check
        ws1.demo_day_offset = 0
        db.commit()

    app = create_app()
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=True) as client:
        # MCP get_cash_forecast tool
        mcp_resp = client.post(
            f"/mcp/{forecast_env['ws1_token']}",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_cash_forecast", "arguments": {}},
            },
        )
        assert mcp_resp.status_code == 200
        tool_text = mcp_resp.json()["result"]["content"][0]["text"]
        assert "Expected to Arrive Late:" in tool_text
        assert "Already Overdue:" in tool_text
        assert "Estimated Cost of Delay:" in tool_text
        assert "estimate at 12%/yr" in tool_text
        assert "Expected Arrival Buckets:" in tool_text
        assert "Overdue " in tool_text
        assert "Per-Client Reliability (open invoices):" in tool_text
        assert "Monsoon Brew Co" in tool_text
        assert "confidence ok" in tool_text
        assert "suggested_extra_lead_days 10" in tool_text

        # Dashboard and /dashboard/poll render upgraded Cash Forecast card
        assert client.post(
            "/login",
            data={"username": "demo", "password": "demo-collectflow"},
            follow_redirects=False,
        ).status_code == 303
        for route in ("/dashboard", "/dashboard/poll"):
            html = client.get(route).text
            assert "CASH FORECAST" in html
            assert "Expected to arrive late" in html
            assert "Already overdue" in html
            assert "Estimated cost of delay" in html
            assert "at 12% a year, estimate" in html
            assert "overdue, timing uncertain" in html
            assert "Client reliability" in html
            assert "send reminders 10 days earlier" in html
            assert "How this is calculated" in html
            assert "22–30 days" in html


def test_overdue_bucket_late_expected_cost_of_delay_and_env_rate(
    forecast_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import get_settings

    today = date(2026, 5, 10)
    with forecast_env["session_factory"]() as db:
        ws1 = db.get(Workspace, forecast_env["ws1_id"])
        assert ws1 is not None

        # Late client: 2 paid invoices with 14d delay and 10d delay -> avg 12.0d -> capped lead 10
        _make_paid_invoice(
            db,
            ws1,
            client_name="Late Co",
            client_email="late@example.com",
            base_amount="10000",
            due_date=today - timedelta(days=40),
            paid_on=today - timedelta(days=26),
            today=today,
        )
        _make_paid_invoice(
            db,
            ws1,
            client_name="Late Co",
            client_email="late@example.com",
            base_amount="10000",
            due_date=today - timedelta(days=30),
            paid_on=today - timedelta(days=20),
            today=today,
        )
        # On-time client: 2 paid invoices on due date -> avg 0.0d -> lead 0
        _make_paid_invoice(
            db,
            ws1,
            client_name="OnTime Co",
            client_email="ontime@example.com",
            base_amount="10000",
            due_date=today - timedelta(days=20),
            paid_on=today - timedelta(days=20),
            today=today,
        )
        _make_paid_invoice(
            db,
            ws1,
            client_name="OnTime Co",
            client_email="ontime@example.com",
            base_amount="10000",
            due_date=today - timedelta(days=10),
            paid_on=today - timedelta(days=10),
            today=today,
        )

        # Open overdue invoice: 100,000 due 10 days ago -> must go ONLY to "overdue", NOT "0_7"
        create_invoice(
            db,
            ws1,
            client_name="OnTime Co",
            client_email="ontime@example.com",
            description="Overdue work",
            base_amount="100000",
            gst_rate="0",
            tds_rate="0",
            issue_date=today - timedelta(days=25),
            due_date=today - timedelta(days=10),
            today=today,
        )
        # Open not-yet-overdue invoice for Late Co: 50,000 due in 2 days -> expected +14d -> 8_14
        create_invoice(
            db,
            ws1,
            client_name="Late Co",
            client_email="late@example.com",
            description="Expected late work",
            base_amount="50000",
            gst_rate="0",
            tds_rate="0",
            issue_date=today - timedelta(days=5),
            due_date=today + timedelta(days=2),
            today=today,
        )
        # Open not-yet-overdue invoice for OnTime Co: 25,000 due in 3 days -> expected +3d -> 0_7
        create_invoice(
            db,
            ws1,
            client_name="OnTime Co",
            client_email="ontime@example.com",
            description="On-time open work",
            base_amount="25000",
            gst_rate="0",
            tds_rate="0",
            issue_date=today - timedelta(days=5),
            due_date=today + timedelta(days=3),
            today=today,
        )
        db.commit()

        f12 = get_cash_forecast(db, ws1.id, today=today)
        assert sum(f12.buckets.values(), ZERO) == f12.total_outstanding
        assert f12.total_outstanding == Decimal("175000.00")
        assert f12.buckets["overdue"] == Decimal("100000.00")
        assert f12.bucket_counts["overdue"] == 1
        assert f12.buckets["0_7"] == Decimal("25000.00")
        assert f12.buckets["8_14"] == Decimal("50000.00")

        # late_expected excludes overdue! Only INV-OPEN-LATE (50,000, expected 12d past due)
        assert f12.late_expected_amount == Decimal("50000.00")
        assert f12.late_expected_count == 1
        assert f12.avg_expected_delay_days == Decimal("12.0")

        # Hand-computed cost_of_delay at 12%:
        # 100000 * 0.12 * 10 / 365 = 328.7671...
        # 50000  * 0.12 * 12 / 365 = 197.2602...
        # sum = 526.0273... -> 526
        assert f12.cost_of_capital_pct == 12
        assert f12.cost_of_delay == Decimal("526")

        by_email = {c.client_email: c for c in f12.clients}
        assert by_email["late@example.com"].suggested_extra_lead_days == 10
        assert by_email["ontime@example.com"].suggested_extra_lead_days == 0

        # Test COST_OF_CAPITAL_PCT env override (18%)
        monkeypatch.setenv("COST_OF_CAPITAL_PCT", "18")
        get_settings.cache_clear()
        try:
            f18 = get_cash_forecast(db, ws1.id, today=today)
            # 100000 * 0.18 * 10 / 365 = 493.1506...
            # 50000  * 0.18 * 12 / 365 = 295.8904...
            # sum = 789.0410... -> 789
            assert f18.cost_of_capital_pct == 18
            assert f18.cost_of_delay == Decimal("789")
        finally:
            monkeypatch.delenv("COST_OF_CAPITAL_PCT", raising=False)
            get_settings.cache_clear()


def test_dashboard_empty_history_state(forecast_env: dict) -> None:
    with forecast_env["session_factory"]() as db:
        ws1 = db.get(Workspace, forecast_env["ws1_id"])
        assert ws1 is not None
        create_invoice(
            db,
            ws1,
            client_name="Fresh Client",
            client_email="fresh@example.com",
            description="No history work",
            base_amount="15000",
            gst_rate="0",
            tds_rate="0",
            issue_date=today_ist() - timedelta(days=5),
            due_date=today_ist() + timedelta(days=5),
            today=today_ist(),
        )
        db.commit()

    app = create_app()
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=True) as client:
        assert client.post(
            "/login",
            data={"username": "demo", "password": "demo-collectflow"},
            follow_redirects=False,
        ).status_code == 303
        html = client.get("/dashboard").text
        assert "No payment history yet." in html
        assert "usually pays" not in html
        assert "Fresh Client" in html
        assert "no history" in html
