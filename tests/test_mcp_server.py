"""Milestone 2 & Part 1 tests for CollectFlow MCP server, token middleware, and all 7 tools."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Iterator

import anyio
import httpx2
import pytest
from alembic import command
from alembic.config import Config
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.testclient import TestClient

from app.config import get_settings
from app.db import get_session_factory, reset_db_globals
from app.main import create_app_with_bundle
from app.models import AuditLog, Invoice, Workspace
from app.security import (
    SESSION_COOKIE_NAME,
    generate_mcp_token,
    hash_password,
    sign_session_cookie,
)
from app.time_utils import today_ist


@pytest.fixture()
def mcp_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    """Configure an isolated migrated DB with two workspaces and an in-process ASGI app."""
    db_path = tmp_path / "mcp_test.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://collectflow.example")
    monkeypatch.setenv("SESSION_SECRET", "test-mcp-session-secret-123456")
    get_settings.cache_clear()
    reset_db_globals()

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.attributes["database_url"] = db_url
    command.upgrade(alembic_cfg, "head")

    SessionFactory = get_session_factory()
    with SessionFactory() as db:
        ws1 = Workspace(
            name="Studio One",
            owner_username="owner1",
            password_hash=hash_password("pass-one"),
            mcp_token=generate_mcp_token(),
            business_name="Studio One LLP",
            gstin="27AABCU9603R1ZM",
            upi_id="studio1@okicici",
            sender_email="billing@studio1.in",
        )
        ws2 = Workspace(
            name="Studio Two",
            owner_username="owner2",
            password_hash=hash_password("pass-two"),
            mcp_token=generate_mcp_token(),
            business_name="Studio Two Consulting",
            upi_id="studio2@okaxis",
            sender_email="billing@studio2.in",
        )
        db.add_all([ws1, ws2])
        db.commit()
        db.refresh(ws1)
        db.refresh(ws2)
        ws1_token = ws1.mcp_token
        ws2_token = ws2.mcp_token
        ws1_id = ws1.id
        ws2_id = ws2.id

    asgi_app, mcp_bundle = create_app_with_bundle()
    try:
        yield {
            "app": asgi_app,
            "mcp_bundle": mcp_bundle,
            "ws1_token": ws1_token,
            "ws2_token": ws2_token,
            "ws1_id": ws1_id,
            "ws2_id": ws2_id,
            "session_factory": SessionFactory,
        }
    finally:
        reset_db_globals()
        get_settings.cache_clear()


def test_root_redirect_and_mcp_token_auth_no_307(mcp_env: dict) -> None:
    token = mcp_env["ws1_token"]
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(mcp_env["app"], raise_server_exceptions=True) as client:
        assert client.get("/health").status_code == 200

        # GET / redirects to /login when logged out, /dashboard when logged in
        r_anon = client.get("/", follow_redirects=False)
        assert r_anon.status_code == 303
        assert r_anon.headers["location"] == "/login"

        cookie_val = sign_session_cookie(mcp_env["ws1_id"], get_settings().session_secret)
        client.cookies.set(SESSION_COOKIE_NAME, cookie_val)
        r_auth = client.get("/", follow_redirects=False)
        assert r_auth.status_code == 303
        assert r_auth.headers["location"] == "/dashboard"
        client.cookies.clear()

        for bad_path in ("/mcp", "/mcp/", "/mcp/not-a-valid-token", "/mcp/bad/extra"):
            res = client.post(bad_path, json=init_payload, headers=headers, follow_redirects=False)
            assert res.status_code == 401
            assert "error" in res.json()

        # Both without and with trailing slash must return 200 directly (NO 307 redirect)
        res_no_slash = client.post(
            f"/mcp/{token}", json=init_payload, headers=headers, follow_redirects=False
        )
        assert res_no_slash.status_code == 200
        assert "Mcp-Session-Id" not in res_no_slash.headers
        assert res_no_slash.headers["content-type"].startswith("application/json")
        assert res_no_slash.json()["result"]["serverInfo"]["name"] == "CollectFlow"

        res_slash = client.post(
            f"/mcp/{token}/", json=init_payload, headers=headers, follow_redirects=False
        )
        assert res_slash.status_code == 200
        assert res_slash.json()["result"]["serverInfo"]["name"] == "CollectFlow"

        # Non-localhost Host header (simulating cloudflared/ngrok/Railway) must NOT fail with 421
        res_tunnel_host = client.post(
            f"/mcp/{token}",
            json=init_payload,
            headers={**headers, "Host": "demo-tunnel.trycloudflare.com"},
            follow_redirects=False,
        )
        assert res_tunnel_host.status_code == 200


@pytest.mark.anyio
async def test_mcp_all_tools_and_end_to_end_flow(mcp_env: dict) -> None:
    mcp_bundle = mcp_env["mcp_bundle"]
    asgi_app = mcp_env["app"]
    url_ws1 = f"http://testserver/mcp/{mcp_env['ws1_token']}"
    url_ws2 = f"http://testserver/mcp/{mcp_env['ws2_token']}"
    today = today_ist()
    due_future_date = today + timedelta(days=10)
    due_future = due_future_date.isoformat()
    due_past = (today - timedelta(days=6)).isoformat()

    async with mcp_bundle.server.session_manager.run():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=asgi_app),
            base_url="http://testserver",
            timeout=httpx2.Timeout(10.0),
        ) as http_client:
            async with streamable_http_client(
                url_ws1, http_client=http_client, terminate_on_close=False
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    tools_res = await session.list_tools()
                    tool_map = {t.name: t for t in tools_res.tools}
                    assert set(tool_map.keys()) == {
                        "create_invoice",
                        "list_invoices",
                        "get_invoice",
                        "update_invoice",
                        "record_payment",
                        "set_reminders",
                        "get_collections_summary",
                        "get_cash_forecast",
                    }
                    desc = tool_map["create_invoice"].description or ""
                    assert "3 reminders" in desc
                    for placeholder in (
                        "{client_name}",
                        "{invoice_number}",
                        "{amount_due}",
                        "{due_date}",
                        "{pay_link}",
                        "{business_name}",
                    ):
                        assert placeholder in desc

                    # 1. End-to-end create_invoice (with invalid GSTIN flag & 3 reminders)
                    create_res = await session.call_tool(
                        "create_invoice",
                        {
                            "client_name": "Acme Digital Pvt Ltd",
                            "client_email": "accounts@acmedigital.in",
                            "description": "Brand Sprint & Design System",
                            "base_amount": "50000",
                            "gst_rate": "18",
                            "tds_rate": "10",
                            "due_date": due_future,
                            "client_gstin": "BADGSTIN123",
                            "reminders": [
                                {
                                    "offset_days": -2,
                                    "subject": "Friendly reminder: {invoice_number} due {due_date}",
                                    "body": "Hi {client_name}, {amount_due} due on {due_date}. Pay: {pay_link}",
                                },
                                {
                                    "offset_days": 3,
                                    "subject": "Follow-up: {invoice_number} overdue",
                                    "body": "Hi {client_name}, {amount_due} is pending. Pay: {pay_link}",
                                },
                                {
                                    "offset_days": 10,
                                    "subject": "Final notice: {invoice_number}",
                                    "body": "Final reminder for {amount_due} ({business_name}). Pay: {pay_link}",
                                },
                            ],
                        },
                    )
                    assert not create_res.is_error
                    create_text = create_res.content[0].text
                    d1 = (due_future_date - timedelta(days=2)).isoformat()
                    d2 = (due_future_date + timedelta(days=3)).isoformat()
                    d3 = (due_future_date + timedelta(days=10)).isoformat()
                    assert (
                        f"Invoice CF-0001 issued. No email has been sent to the client. "
                        f"3 reminders are scheduled for {d1}, {d2}, {d3}."
                    ) in create_text
                    assert "Invoice: CF-0001 (issued)" in create_text
                    assert "(sent)" not in create_text
                    assert "₹59,000.00" in create_text
                    assert "₹54,000.00" in create_text
                    assert "https://collectflow.example/pay/" in create_text
                    assert "https://collectflow.example/invoices/CF-0001" in create_text
                    assert "invalid_gstin" in create_text

                    # 2. get_invoice verifies persisted state and uses "issued"
                    get_res = await session.call_tool("get_invoice", {"invoice_number": "CF-0001"})
                    assert not get_res.is_error
                    get_text = get_res.content[0].text
                    assert "CF-0001 (issued)" in get_text
                    assert "(sent)" not in get_text
                    assert "offset -2d" in get_text
                    assert "offset +3d" in get_text
                    assert "offset +10d" in get_text

                    # 3. record_payment partial payment -> partially_paid + updated balance
                    pay_res = await session.call_tool(
                        "record_payment",
                        {
                            "invoice_number": "CF-0001",
                            "amount": "24000",
                            "note": "First NEFT tranche",
                        },
                    )
                    assert not pay_res.is_error
                    pay_text = pay_res.content[0].text
                    assert "CF-0001 (partially_paid)" in pay_text
                    assert "Paid ₹24,000.00" in pay_text
                    assert "Balance Due ₹30,000.00" in pay_text

                    # 4. update_invoice fixes GSTIN & updates base_amount -> server recomputes
                    upd_res = await session.call_tool(
                        "update_invoice",
                        {
                            "invoice_number": "CF-0001",
                            "client_gstin": "27AABCU9603R1ZM",
                            "base_amount": "60000",
                        },
                    )
                    assert not upd_res.is_error
                    upd_text = upd_res.content[0].text
                    assert "Expected Receivable ₹64,800.00" in upd_text
                    assert "Balance Due ₹40,800.00" in upd_text
                    assert "Flags: None" in upd_text

                    # 5. set_reminders replaces unsent reminders & warns when {pay_link} omitted
                    rem_res = await session.call_tool(
                        "set_reminders",
                        {
                            "invoice_number": "CF-0001",
                            "reminders": [
                                {
                                    "offset_days": 0,
                                    "subject": "Due today {invoice_number}",
                                    "body": "Please remit {amount_due} today.",
                                }
                            ],
                        },
                    )
                    assert not rem_res.is_error
                    rem_text = rem_res.content[0].text
                    assert "No email has been sent to the client." in rem_text
                    assert "offset +0d" in rem_text
                    assert "missing_pay_link_placeholder" in rem_text

                    # 6. Create a second overdue invoice & a third issued invoice to test 'issued' filter
                    create2_res = await session.call_tool(
                        "create_invoice",
                        {
                            "client_name": "Late Client Co",
                            "client_email": "ap@lateclient.in",
                            "description": "API Maintenance",
                            "base_amount": "10000",
                            "due_date": due_past,
                            "issue_date": (today - timedelta(days=20)).isoformat(),
                            "reminders": [
                                {
                                    "offset_days": 1,
                                    "subject": "Reminder {invoice_number}",
                                    "body": "Pay {amount_due} via {pay_link}",
                                }
                            ],
                        },
                    )
                    assert not create2_res.is_error
                    assert "CF-0002 (overdue)" in create2_res.content[0].text

                    create3_res = await session.call_tool(
                        "create_invoice",
                        {
                            "client_name": "OnTime Media",
                            "client_email": "ap@ontime.in",
                            "description": "Logo Retainer",
                            "base_amount": "15000",
                            "due_date": due_future,
                            "reminders": [
                                {
                                    "offset_days": 0,
                                    "subject": "Due today {invoice_number}",
                                    "body": "Pay {amount_due} via {pay_link}",
                                }
                            ],
                        },
                    )
                    assert not create3_res.is_error

                    # 7. list_invoices with 'issued' filter (and never outputs 'sent')
                    list_issued = await session.call_tool("list_invoices", {"status": "issued"})
                    assert not list_issued.is_error
                    list_issued_text = list_issued.content[0].text
                    assert "CF-0003" in list_issued_text
                    assert "| issued |" in list_issued_text
                    assert "| sent |" not in list_issued_text

                    list_res = await session.call_tool("list_invoices", {"status": "overdue"})
                    assert not list_res.is_error
                    list_text = list_res.content[0].text
                    assert "CF-0002" in list_text
                    assert "CF-0001" not in list_text

                    # 8. get_collections_summary
                    sum_res = await session.call_tool("get_collections_summary", {})
                    assert not sum_res.is_error
                    sum_text = sum_res.content[0].text
                    # 40,800 + 11,800 + 17,700 = 70,300
                    assert "Total Outstanding: ₹70,300.00" in sum_text
                    assert "Total Overdue: ₹11,800.00" in sum_text
                    assert "Collected This Month: ₹24,000.00" in sum_text
                    assert "Late Client Co" in sum_text

                    # 9. Error responses must be clear sentences Claude can relay
                    err_missing = await session.call_tool(
                        "get_invoice", {"invoice_number": "CF-9999"}
                    )
                    assert err_missing.is_error
                    assert (
                        "CF-9999 was not found in this workspace."
                        in err_missing.content[0].text
                    )

                    err_pay = await session.call_tool(
                        "record_payment",
                        {"invoice_number": "CF-0001", "amount": "-50"},
                    )
                    assert err_pay.is_error
                    assert "greater than 0" in err_pay.content[0].text

                    # 10. Verify cancellation via update_invoice
                    cancel_res = await session.call_tool(
                        "update_invoice",
                        {"invoice_number": "CF-0002", "status": "cancelled"},
                    )
                    assert not cancel_res.is_error
                    assert "CF-0002 (cancelled)" in cancel_res.content[0].text

            # 11. Workspace isolation: Workspace 2 cannot access Workspace 1's CF-0001
            async with streamable_http_client(
                url_ws2, http_client=http_client, terminate_on_close=False
            ) as (read2, write2):
                async with ClientSession(read2, write2) as session2:
                    await session2.initialize()
                    isolated = await session2.call_tool(
                        "get_invoice", {"invoice_number": "CF-0001"}
                    )
                    assert isolated.is_error
                    assert "not found" in isolated.content[0].text

            with mcp_env["session_factory"]() as db:
                inv1 = (
                    db.query(Invoice)
                    .filter_by(workspace_id=mcp_env["ws1_id"], number="CF-0001")
                    .one()
                )
                actors = {
                    row.actor
                    for row in db.query(AuditLog).filter_by(invoice_id=inv1.id).all()
                }
                assert actors == {"claude"}


def test_mcp_get_browser_returns_html_notice(mcp_env: dict) -> None:
    token = mcp_env["ws1_token"]
    expected = (
        "This is the CollectFlow MCP endpoint. Add this URL as a custom connector "
        "in Claude (Customize > Connectors > Add custom connector). "
        "It is not meant to be opened in a browser."
    )

    with TestClient(mcp_env["app"], raise_server_exceptions=True) as client:
        # Standard browser Accept header (includes */*, no text/event-stream)
        for path in (f"/mcp/{token}", f"/mcp/{token}/"):
            res = client.get(
                path,
                headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
                follow_redirects=False,
            )
            assert res.status_code == 200
            assert res.headers["content-type"].startswith("text/html")
            assert expected in res.text

        # Default Accept without text/event-stream also gets the HTML page
        res_plain = client.get(
            f"/mcp/{token}",
            headers={"Accept": "*/*"},
            follow_redirects=False,
        )
        assert res_plain.status_code == 200
        assert expected in res_plain.text

        # Invalid token still returns 401
        res_bad = client.get(
            "/mcp/invalid-token",
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        assert res_bad.status_code == 401


@pytest.mark.anyio
async def test_mcp_get_with_sse_accept_streams_as_before(mcp_env: dict) -> None:
    mcp_bundle = mcp_env["mcp_bundle"]
    asgi_app = mcp_env["app"]
    token = mcp_env["ws1_token"]

    started = anyio.Event()
    events: list[dict] = []
    body_sent = False

    async def receive() -> dict:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        events.append(message)
        if message["type"] == "http.response.start":
            started.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/mcp/{token}",
        "raw_path": f"/mcp/{token}".encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"accept", b"text/event-stream"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    async with mcp_bundle.server.session_manager.run():
        with anyio.fail_after(5.0):
            await asgi_app(scope, receive, send)

    start_msg = next(m for m in events if m["type"] == "http.response.start")
    assert start_msg["status"] == 200
    resp_headers = {k.lower(): v for k, v in start_msg["headers"]}
    assert resp_headers[b"content-type"].startswith(b"text/event-stream")

