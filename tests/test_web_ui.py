"""Web UI, auth, payer page, sandbox outbox, settings, and seed tests."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from starlette.testclient import TestClient

from app.config import Settings, get_settings
from app.db import get_session_factory, reset_db_globals
from app.domain.invoices import create_invoice
from app.domain.reminders import ReminderDraft
from app.main import create_app
from app.models import Invoice, OutboxEmail, Workspace
from app.seed import get_or_create_demo_workspace, seed_demo_if_missing, seed_demo_invoices
from app.time_utils import today_ist
from app.web.deps import login_rate_limiter, public_pay_rate_limiter


@pytest.fixture()
def web_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    db_path = tmp_path / "web_test.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://pay.collectflow.example")
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret-key")
    get_settings.cache_clear()
    reset_db_globals()
    login_rate_limiter.reset()
    public_pay_rate_limiter.reset()

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.attributes["database_url"] = db_url
    command.upgrade(alembic_cfg, "head")

    SessionFactory = get_session_factory()
    with SessionFactory() as db:
        ws = get_or_create_demo_workspace(db)
        seed_demo_invoices(db, ws, reset=False)
        ws_id = ws.id
        ws_token = ws.mcp_token

    app = create_app()
    try:
        yield {
            "app": app,
            "ws_id": ws_id,
            "ws_token": ws_token,
            "session_factory": SessionFactory,
        }
    finally:
        reset_db_globals()
        get_settings.cache_clear()


def _login_demo(client: TestClient) -> None:
    res = client.post(
        "/login",
        data={"username": "demo", "password": "demo-collectflow"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"] == "/dashboard"


def test_login_required_wrong_password_and_logout(web_env: dict) -> None:
    with TestClient(web_env["app"], base_url="https://testserver", raise_server_exceptions=True) as client:
        for path in (
            "/dashboard",
            "/dashboard/poll",
            "/invoices/CF-0001",
            "/invoices/CF-0001/print",
            "/outbox",
            "/settings",
            "/export/invoices.csv",
            "/export/payments.csv",
        ):
            r = client.get(path, follow_redirects=False)
            assert r.status_code == 303, path
            assert r.headers["location"] == "/login"

        # Wrong password -> 401, no cookie
        bad = client.post(
            "/login",
            data={"username": "demo", "password": "wrong-password"},
            follow_redirects=False,
        )
        assert bad.status_code == 401
        assert "Invalid username or password" in bad.text

        # Demo login works and shows sandbox banner
        _login_demo(client)
        dash = client.get("/dashboard")
        assert dash.status_code == 200
        assert "Demo workspace: emails are previewed in the Outbox, not delivered." in dash.text
        assert "SANDBOX" in dash.text

        # Logout clears session
        out = client.post("/logout", follow_redirects=False)
        assert out.status_code == 303
        assert out.headers["location"] == "/login"
        assert client.get("/dashboard", follow_redirects=False).status_code == 303


def test_public_pay_page_no_login_qr_bad_token_and_claim_flow(web_env: dict) -> None:
    with web_env["session_factory"]() as db:
        inv = db.scalar(select(Invoice).where(Invoice.number == "CF-0004"))
        assert inv is not None
        token = inv.public_token

    with TestClient(web_env["app"], raise_server_exceptions=True) as client:
        # Invalid token -> clean 404
        r_404 = client.get("/pay/does-not-exist-token")
        assert r_404.status_code == 404
        assert "Payment link not found" in r_404.text

        # Valid token accessible without login
        r_pay = client.get(f"/pay/{token}")
        assert r_pay.status_code == 200
        assert "Studio Kora Design LLP" in r_pay.text
        assert "CF-0004" in r_pay.text
        assert "upi://pay?" in r_pay.text
        assert "₹64,800.00" in r_pay.text

        r_qr = client.get(f"/pay/{token}/qr.png")
        assert r_qr.status_code == 200
        assert r_qr.headers["content-type"] == "image/png"
        assert r_qr.content.startswith(b"\x89PNG")

        # Payer submits "I've paid" claim -> redirects to PUBLIC_BASE_URL/pay/{token}?claimed=1
        r_claim = client.post(
            f"/pay/{token}/claim",
            data={"note": "UTR 123456789"},
            follow_redirects=False,
        )
        assert r_claim.status_code == 303
        assert r_claim.headers["location"] == f"https://pay.collectflow.example/pay/{token}?claimed=1"

    with web_env["session_factory"]() as db:
        inv_after = db.scalar(select(Invoice).where(Invoice.number == "CF-0004"))
        assert inv_after is not None
        assert inv_after.payer_marked_paid is True
        assert inv_after.status == "sent"  # Not paid until owner confirms!
        assert inv_after.balance_due == Decimal("64800.00")

    # Owner logs in and confirms claim (use fresh app instance since session_manager runs once per instance)
    with TestClient(create_app(), base_url="https://testserver", raise_server_exceptions=True) as client:
        _login_demo(client)
        r_conf = client.post("/invoices/CF-0004/confirm-claim")
        assert r_conf.status_code == 200
        assert "Paid" in r_conf.text

    with web_env["session_factory"]() as db:
        inv_paid = db.scalar(select(Invoice).where(Invoice.number == "CF-0004"))
        assert inv_paid is not None
        assert inv_paid.status == "paid"
        assert inv_paid.balance_due == Decimal("0.00")
        assert inv_paid.payer_marked_paid is False


def test_inline_edit_recomputes_money_and_send_now_writes_outbox(web_env: dict) -> None:
    with TestClient(web_env["app"], base_url="https://testserver", raise_server_exceptions=True) as client:
        _login_demo(client)

        # Inline edit CF-0004 base_amount -> 100000 (GST 18% = 18k, TDS 10% = 10k -> receivable 1,08,000)
        detail = client.get("/invoices/CF-0004")
        assert detail.status_code == 200
        assert "https://pay.collectflow.example/pay/" in detail.text

        with web_env["session_factory"]() as db:
            inv = db.scalar(select(Invoice).where(Invoice.number == "CF-0004"))
            assert inv is not None
            first_rem_id = inv.reminders[0].id
            issue_str = inv.issue_date.isoformat()
            due_str = inv.due_date.isoformat()

        r_edit = client.post(
            "/invoices/CF-0004/edit",
            data={
                "client_name": "Deccan Crafts Collective",
                "client_email": "orders@deccancrafts.in",
                "client_gstin": "27AABCU9603R1ZM",
                "description": "Updated Scope",
                "base_amount": "100000",
                "gst_rate": "18",
                "tds_rate": "10",
                "issue_date": issue_str,
                "due_date": due_str,
            },
        )
        assert r_edit.status_code == 200
        assert "₹1,18,000.00" in r_edit.text
        assert "₹1,08,000.00" in r_edit.text
        assert "https://pay.collectflow.example/pay/" in r_edit.text

        # Send now writes to OutboxEmail only and renders PUBLIC_BASE_URL link
        r_send = client.post(f"/invoices/CF-0004/reminders/{first_rem_id}/send-now")
        assert r_send.status_code == 200
        assert "Outbox" in r_send.text

        r_outbox = client.get("/outbox")
        assert r_outbox.status_code == 200
        assert "orders@deccancrafts.in" in r_outbox.text
        assert "https://pay.collectflow.example/pay/" in r_outbox.text

    with web_env["session_factory"]() as db:
        outbox_rows = db.scalars(
            select(OutboxEmail).where(OutboxEmail.to_email == "orders@deccancrafts.in")
        ).all()
        assert len(outbox_rows) == 1
        assert "₹1,08,000" in outbox_rows[0].body
        assert "https://pay.collectflow.example/pay/" in outbox_rows[0].body


def test_polling_settings_public_base_url_reset_and_csv(web_env: dict) -> None:
    with TestClient(web_env["app"], base_url="https://testserver", raise_server_exceptions=True) as client:
        _login_demo(client)

        # Settings displays MCP URL built from PUBLIC_BASE_URL
        r_set = client.get("/settings")
        assert r_set.status_code == 200
        assert f"https://pay.collectflow.example/mcp/{web_env['ws_token']}" in r_set.text

        # CSV exports work
        inv_csv = client.get("/export/invoices.csv")
        assert inv_csv.status_code == 200
        assert "CF-0001" in inv_csv.text
        assert "CF-0006" in inv_csv.text
        pay_csv = client.get("/export/payments.csv")
        assert pay_csv.status_code == 200
        assert "86400.00" in pay_csv.text

        # Simulate Claude creating CF-0013 and check /dashboard/poll returns it
        with web_env["session_factory"]() as db:
            ws = db.get(type(get_or_create_demo_workspace(db)), web_env["ws_id"])
            assert ws is not None
            create_invoice(
                db,
                ws,
                client_name="Live Demo Client",
                client_email="ap@livedemo.in",
                description="Realtime Claude Invoice",
                base_amount="20000",
                due_date=today_ist() + timedelta(days=7),
                reminders=[
                    ReminderDraft(offset_days=0, subject="Due {invoice_number}", body="Pay {pay_link}")
                ],
                created_via="claude",
            )
            db.commit()

        poll = client.get("/dashboard/poll")
        assert poll.status_code == 200
        assert 'data-invoice-number="CF-0013"' in poll.text
        assert 'data-created-via="claude"' in poll.text
        assert "Live Demo Client" in poll.text

        # Reset demo data restores exactly 12 seeded invoices
        r_reset = client.post("/settings/reset-demo")
        assert r_reset.status_code == 200
        assert "12 seeded invoices" in r_reset.text
        poll_after = client.get("/dashboard/poll")
        assert "CF-0013" not in poll_after.text
        assert "CF-0006" in poll_after.text


def test_deploy_readiness_healthz_https_secret_and_idempotent_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        Settings(database_url="postgres://u:p@host/db").normalized_database_url
        == "postgresql+psycopg://u:p@host/db"
    )
    assert (
        Settings(database_url="postgresql://u:p@host/db").normalized_database_url
        == "postgresql+psycopg://u:p@host/db"
    )
    assert (
        Settings(
            _env_file=None,
            railway_public_domain="collectflow-production-4ec2a2bb.up.railway.app",
        ).resolved_public_base_url
        == "https://collectflow-production-4ec2a2bb.up.railway.app"
    )

    db_path = tmp_path / "deploy_test.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.attributes["database_url"] = db_url
    command.upgrade(alembic_cfg, "head")

    # Refuse startup when PUBLIC_BASE_URL is https and SESSION_SECRET is default/missing
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://collectflow.up.railway.app")
    monkeypatch.setenv("SESSION_SECRET", "dev-insecure-change-me-before-production")
    get_settings.cache_clear()
    reset_db_globals()
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        create_app()

    # With a strong secret, startup succeeds, /healthz is 200, cookies carry Secure, and seed runs once
    monkeypatch.setenv("SESSION_SECRET", "strong-prod-secret-value-for-test")
    get_settings.cache_clear()
    reset_db_globals()
    app = create_app()
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=True) as client:
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json() == {"status": "ok"}

        login_resp = client.post(
            "/login",
            data={"username": "demo", "password": "demo-collectflow"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        set_cookie_hdr = login_resp.headers.get("set-cookie", "")
        assert "Secure" in set_cookie_hdr

    # Second call to seed_demo_if_missing does not touch or reset existing invoices
    SessionFactory = get_session_factory()
    with SessionFactory() as db:
        ws = db.scalar(select(Workspace).where(Workspace.owner_username == "demo"))
        assert ws is not None
        create_invoice(
            db,
            ws,
            client_name="Persisted Client",
            client_email="ap@persisted.in",
            description="Must survive restart",
            base_amount="10000",
            due_date=today_ist() + timedelta(days=5),
        )
        db.commit()

    assert seed_demo_if_missing() is False
    with SessionFactory() as db:
        assert db.scalar(select(Invoice).where(Invoice.number == "CF-0013")) is not None

    reset_db_globals()
    get_settings.cache_clear()


def test_cancelled_invoice_balance_zero_everywhere(web_env: dict) -> None:
    from app.domain.summary import get_collections_summary

    with web_env["session_factory"]() as db:
        cf6 = db.scalar(select(Invoice).where(Invoice.number == "CF-0006"))
        assert cf6 is not None
        assert cf6.status == "cancelled"
        assert cf6.balance_due == Decimal("0.00")

        summary = get_collections_summary(db, web_env["ws_id"])
        # CF-0006 (29,500 total) must NOT be in outstanding or overdue:
        # Active unpaid = CF-0002 (53,100) + CF-0003 (58,000) + CF-0004 (64,800) + CF-0005 (41,300) = 217,200
        assert summary.outstanding == Decimal("217200.00")
        assert summary.overdue == Decimal("53100.00")

    with TestClient(web_env["app"], base_url="https://testserver", raise_server_exceptions=True) as client:
        _login_demo(client)
        dash = client.get("/dashboard?status=cancelled")
        assert dash.status_code == 200
        assert "CF-0006" in dash.text
        assert "—</span>" in dash.text

        detail = client.get("/invoices/CF-0006")
        assert detail.status_code == 200
        assert "Balance due</span>\n          <span class=\"money\">₹0.00</span>" in detail.text

        csv_resp = client.get("/export/invoices.csv")
        assert csv_resp.status_code == 200
        cf6_line = next(line for line in csv_resp.text.splitlines() if line.startswith("CF-0006,"))
        assert ",0.00," in cf6_line or cf6_line.endswith(",0.00") or ",29500.00,0.00,0.00,0.00," in cf6_line
        # Check exact balance_due column (index 14) is 0.00
        assert cf6_line.split(",")[14] == "0.00"


def test_demo_seed_data_and_dashboard_subtitle(web_env: dict) -> None:
    from app.domain.validators import is_valid_gstin

    with web_env["session_factory"]() as db:
        ws = db.get(Workspace, web_env["ws_id"])
        assert ws is not None
        assert ws.upi_id == "demo@upi"
        assert ws.gstin == "99DEMOX0000X1Z5"
        assert is_valid_gstin(ws.gstin)

        invs = db.scalars(select(Invoice).where(Invoice.workspace_id == ws.id)).all()
        assert len(invs) == 12
        claude_invs = [i for i in invs if i.created_via == "claude"]
        assert len(claude_invs) == 1
        assert claude_invs[0].number == "CF-0004"

    with TestClient(web_env["app"], base_url="https://testserver", raise_server_exceptions=True) as client:
        _login_demo(client)
        dash = client.get("/dashboard")
        assert dash.status_code == 200
        assert "Invoices created or updated by Claude appear here automatically." in dash.text


def test_outbox_tabs_search_sandbox_badge_and_offsets(web_env: dict) -> None:
    with web_env["session_factory"]() as db:
        inv4 = db.scalar(select(Invoice).where(Invoice.number == "CF-0004"))
        assert inv4 is not None
        token4 = inv4.public_token

    with TestClient(web_env["app"], base_url="https://testserver", raise_server_exceptions=True) as client:
        # Payer submits claim on CF-0004 to generate an owner_notification email
        client.post(f"/pay/{token4}/claim", data={"note": "UTR 999"}, follow_redirects=False)
        _login_demo(client)

        all_page = client.get("/outbox")
        assert all_page.status_code == 200
        assert "Sandbox preview" in all_page.text
        assert "2 days before due" in all_page.text
        assert "3 days after due" in all_page.text
        assert "Owner alert" in all_page.text

        rem_only = client.get("/outbox/list?kind=reminder")
        assert rem_only.status_code == 200
        assert "monsoonbrew.in" in rem_only.text
        assert "Owner alert" not in rem_only.text

        alerts_only = client.get("/outbox/list?kind=owner_notification")
        assert alerts_only.status_code == 200
        assert "CF-0004" in alerts_only.text
        assert "monsoonbrew.in" not in alerts_only.text

        search_num = client.get("/outbox/list?q=CF-0002")
        assert search_num.status_code == 200
        assert "monsoonbrew.in" in search_num.text
        assert "kitecommerce.in" not in search_num.text

        search_email = client.get("/outbox/list?q=kitecommerce")
        assert search_email.status_code == 200
        assert "CF-0001" in search_email.text
        assert "CF-0002" not in search_email.text
