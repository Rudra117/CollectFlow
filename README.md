# CollectFlow

Receivables and collections ledger for Indian freelancers and small agencies, designed to be operated by your own Claude client over MCP (Streamable HTTP). CollectFlow contains **no AI code, SDKs, or keys** — it stores, validates, computes GST/TDS, schedules reminders, and serves payment links and dashboards.

---

## Local Run

Requirements: Python 3.12+

1. Create and activate a virtual environment, then install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` (SQLite is the default local database):
   ```powershell
   copy .env.example .env
   ```
3. Apply database migrations and seed the demo workspace:
   ```powershell
   .\.venv\Scripts\alembic.exe upgrade head
   .\.venv\Scripts\python.exe -m app.seed
   ```
4. Start the server (single worker):
   ```powershell
   .\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
   ```
5. Open `http://localhost:8000` in your browser.

To run the test suite:
```powershell
.\.venv\Scripts\pytest.exe --tb=short -q
```

---

## Deploy on Railway

CollectFlow ships with a production [`Dockerfile`](Dockerfile) running `alembic upgrade head` followed by a single-process `uvicorn` worker behind Railway's HTTPS proxy (`/healthz` healthcheck included).

1. Create a new Railway project from this GitHub repository (it detects `Dockerfile` automatically).
2. Provision a Postgres database (Railway Postgres or Neon) and set the following environment variables on the web service:
   - `DATABASE_URL` — Postgres connection string (`postgres://...` or `postgresql://...`, automatically normalized to `postgresql+psycopg://`).
   - `PUBLIC_BASE_URL` — Your public HTTPS service URL, e.g. `https://collectflow-production.up.railway.app` (no trailing slash). All pay links, edit links, outbox links, and the MCP URL in Settings are built from this variable, and session cookies become `Secure` automatically.
   - `SESSION_SECRET` — A long random secret string (`>= 16` chars). The server refuses to start on `https://` if `SESSION_SECRET` is unset or left at the default placeholder.
   - `TZ` — `Asia/Kolkata` (default in `Dockerfile`).
3. Do not run multiple Uvicorn workers (`--workers > 1`), as the 60-second APScheduler reminder job runs in-process.
4. On first boot, the app automatically seeds the `demo` workspace idempotently if it does not exist yet (existing data is never overwritten on restart).

---

## For Reviewers

- **Demo login:** `demo` / `demo-collectflow`
- **Health check:** `GET /healthz` returns `200 {"status": "ok"}`.
- **Sandbox safety:** The demo workspace runs in sandbox mode (`demo@upi`, `99DEMOX0000X1Z5`). Reminder emails never leave the app — they are captured in `/outbox`. Use **Demo clock** (`+1 day`, `+7 days`, `Reset clock`) and **Run reminders now** on `/settings` to simulate due reminders and overdue transitions immediately.

### Connect CollectFlow to Claude (3 Steps)

1. Sign in at `/settings` and copy your **MCP URL** (`https://<host>/mcp/<token>`).
2. In Claude, open **Customize → Connectors → Add custom connector**.
3. Paste the **MCP URL** (no extra sign-in required) and enable **CollectFlow** in a new chat.

> **Note:** The MCP URL is for pasting into Claude as a custom connector, not for opening in a browser (opening it in a browser displays an informational page).

### Sample Prompts to Try in Claude

1. **Create an invoice with TDS and a warm tone:**
   ```text
   Create an invoice for Kora Retail (ap@koraretail.in) for ₹50,000 + 18% GST with 10% TDS, due in 10 days, for Brand Sprint. Use a warm, professional tone and draft 3 reminders.
   ```
2. **Record a partial payment:**
   ```text
   Record a partial payment of ₹25,000 today on CF-0003 with note 'NEFT tranche 1'.
   ```
3. **Get a collections summary:**
   ```text
   Give me a collections summary: total outstanding, overdue, collected this month, and top overdue clients.
   ```

---

## Testing with MCP Inspector

Print your demo workspace MCP URL:
```powershell
.\.venv\Scripts\python.exe -m app.print_demo_token
```
Then connect MCP Inspector (`Streamable HTTP` transport) to that URL.
