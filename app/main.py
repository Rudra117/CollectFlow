"""FastAPI application entrypoint mounting web UI routes, static assets, and MCP server."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp

from app.config import get_settings
from app.db import get_session_factory
from app.mcp_server import MCPBundle, MCPTokenAuthMiddleware, create_mcp_bundle
from app.models import Workspace
from app.scheduler import start_reminder_scheduler
from app.security import SESSION_COOKIE_NAME, verify_session_cookie
from app.seed import seed_demo_if_missing
from app.web.deps import LoginRequiredError, STATIC_DIR
from app.web.routes_auth import router as auth_router
from app.web.routes_dashboard import router as dashboard_router
from app.web.routes_invoices import router as invoices_router
from app.web.routes_outbox import router as outbox_router
from app.web.routes_pay import router as pay_router
from app.web.routes_settings import router as settings_router


def create_app_with_bundle() -> tuple[ASGIApp, MCPBundle]:
    """Construct the CollectFlow ASGI application and return it with its MCP bundle."""
    settings = get_settings()
    settings.validate_production_security()
    mcp_bundle = create_mcp_bundle()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if os.environ.get("COLLECTFLOW_SKIP_STARTUP_SEED") != "1":
            seed_demo_if_missing()
        scheduler = (
            None
            if os.environ.get("COLLECTFLOW_DISABLE_SCHEDULER") == "1"
            else start_reminder_scheduler()
        )
        try:
            async with mcp_bundle.server.session_manager.run():
                yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)

    fastapi_app = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
    )

    @fastapi_app.exception_handler(LoginRequiredError)
    def handle_login_required(_request: Request, exc: LoginRequiredError) -> Response:
        if exc.is_htmx:
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        return RedirectResponse(url="/login", status_code=303)

    fastapi_app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @fastapi_app.get("/healthz", include_in_schema=False)
    def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @fastapi_app.get("/health", include_in_schema=False)
    def health() -> JSONResponse:
        return JSONResponse({"status": "ok", "app": settings.app_name})

    @fastapi_app.get("/", include_in_schema=False)
    def root_redirect(request: Request) -> RedirectResponse:
        ws_id = verify_session_cookie(
            request.cookies.get(SESSION_COOKIE_NAME),
            settings.session_secret,
        )
        if ws_id is not None:
            SessionFactory = get_session_factory()
            with SessionFactory() as db:
                if db.get(Workspace, ws_id) is not None:
                    return RedirectResponse(url="/dashboard", status_code=303)
        return RedirectResponse(url="/login", status_code=303)

    fastapi_app.include_router(auth_router)
    fastapi_app.include_router(dashboard_router)
    fastapi_app.include_router(invoices_router)
    fastapi_app.include_router(pay_router)
    fastapi_app.include_router(outbox_router)
    fastapi_app.include_router(settings_router)

    wrapped = MCPTokenAuthMiddleware(fastapi_app, mcp_bundle.http_app)
    return wrapped, mcp_bundle


def create_app() -> ASGIApp:
    """Construct the CollectFlow ASGI application."""
    asgi_app, _ = create_app_with_bundle()
    return asgi_app


app = create_app()
