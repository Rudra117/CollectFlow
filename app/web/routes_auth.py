"""Authentication routes (/login and /logout)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import Workspace
from app.security import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    sign_session_cookie,
    verify_password,
)
from app.web.deps import (
    client_ip,
    get_current_workspace_optional,
    login_rate_limiter,
    template_context,
    templates,
)

router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    workspace: Workspace | None = Depends(get_current_workspace_optional),
) -> Response:
    if workspace is not None:
        return RedirectResponse(url="/dashboard", status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        template_context(request, error=None, username=""),
    )


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    ip = client_ip(request)
    if not login_rate_limiter.allow(f"login:{ip}"):
        return templates.TemplateResponse(
            request,
            "login.html",
            template_context(
                request,
                error="Too many login attempts. Please wait a minute and try again.",
                username=username,
            ),
            status_code=429,
        )

    clean_user = username.strip()
    ws = db.scalar(select(Workspace).where(Workspace.owner_username == clean_user))
    if ws is None or not verify_password(password, ws.password_hash):
        return templates.TemplateResponse(
            request,
            "login.html",
            template_context(
                request,
                error="Invalid username or password. Use demo / demo-collectflow to try the sandbox.",
                username=clean_user,
            ),
            status_code=401,
        )

    settings = get_settings()
    token = sign_session_cookie(ws.id, settings.session_secret)
    response = RedirectResponse(url="/dashboard", status_code=303)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.effective_cookie_secure,
    )
    return response


@router.post("/logout")
def logout_submit() -> RedirectResponse:
    settings = get_settings()
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        httponly=True,
        samesite="lax",
        secure=settings.effective_cookie_secure,
    )
    return response
