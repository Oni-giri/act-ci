"""The server routes the React admin app doesn't replace: login and logout, health, files.

Every admin page is the React app (``spa.py``), which reads and changes data through
``/admin/api``. What stays here: the login page and its form (the only server-rendered page),
logout, ``/healthz``, the Omakase files and icons under ``/ui-assets``, and artifact downloads,
which stay cookie-authenticated links. All of them use the admin access check (``admin_auth``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from act_ci.admin_auth import AdminLoginRedirect  # noqa: F401 (app.py imports it from here)
from act_ci.admin_auth import client_ip_for_login as _client_ip_for_login
from act_ci.admin_auth import csrf_session_id as _csrf_session_id
from act_ci.admin_auth import is_https_request as _is_https_request
from act_ci.admin_auth import require_admin_ui as _require_admin_ui
from act_ci.admin_auth import require_csrf as _require_csrf
from act_ci.admin_auth import safe_next_path as _safe_next_path
from act_ci.admin_auth import set_csrf_cookie as _set_csrf_cookie
from act_ci.artifacts import download_response
from act_ci.models import ApiError, Principal
from act_ci.omakase_assets import omakase_asset_response
from act_ci.security import (
    ADMIN_SESSION_COOKIE_NAME,
    AdminSessionSigner,
    CsrfSigner,
    LoginRateLimiter,
)
from act_ci.service import CiService

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

ui_router = APIRouter(tags=["ui"], dependencies=[Depends(_require_admin_ui)])

ADMIN_PRINCIPAL = Principal(
    role="admin",
    token_id=None,
    token_name="admin-ui",
    source="admin",
)


def _render_login_template(
    request: Request,
    *,
    next_path: str,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    signer: CsrfSigner = request.app.state.csrf
    session_id, needs_cookie = _csrf_session_id(request)

    ctx: dict[str, Any] = {
        "request": request,
        "csrf_token": signer.issue(session_id=session_id),
        "next_path": _safe_next_path(next_path),
        "error": error,
    }
    resp = templates.TemplateResponse(
        request, "login.html", ctx, status_code=status_code
    )
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if needs_cookie:
        _set_csrf_cookie(resp, request, session_id)
    return resp


def _unquote_dotenv_value(raw_val: str) -> str:
    val = raw_val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        quote = val[0]
        inner = val[1:-1]
        if quote == "'":
            return inner
        # Unescape standard double-quoted dotenv sequences
        out_chars: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt == "n":
                    out_chars.append("\n")
                elif nxt == "r":
                    out_chars.append("\r")
                elif nxt == "t":
                    out_chars.append("\t")
                elif nxt in ('"', "\\", "$"):
                    out_chars.append(nxt)
                else:
                    out_chars.append(ch)
                    out_chars.append(nxt)
                i += 2
            else:
                out_chars.append(ch)
                i += 1
        return "".join(out_chars)
    return val


def _parse_dotenv_secrets(raw_text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines submitted from the repo secrets textarea."""
    out: dict[str, str] = {}
    for idx, line in enumerate(raw_text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            line = stripped[len("export ") :]
        if "=" not in line:
            raise ApiError(
                422,
                f"Invalid secret entry on line {idx}: expected KEY=VALUE",
                "invalid_request",
            )
        key, val = line.split("=", 1)
        out[key.strip()] = _unquote_dotenv_value(val)
    return out


# ---- Static Assets & Health Check (Admin/Internal, behind Umbrel login) ----


@ui_router.get("/ui-assets/{asset_path:path}")
async def ui_static_asset(asset_path: str, request: Request) -> Response:
    _require_admin_ui(request)
    # Real asset URLs never have empty, "." or ".." segments; refuse them before resolving.
    if any(part in ("", ".", "..") for part in asset_path.split("/")):
        return Response(status_code=404)
    static_root = STATIC_DIR.resolve()
    # The React app's folder is served only by its own route (spa.py), with its own checks.
    app_root = static_root / "app"
    candidate = (static_root / asset_path).resolve()
    if (
        candidate == static_root
        or static_root not in candidate.parents
        or candidate == app_root
        or app_root in candidate.parents
        or not candidate.is_file()
    ):
        return Response(status_code=404)
    return omakase_asset_response(asset_path, candidate, request) or FileResponse(candidate)


@ui_router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    _require_admin_ui(request)
    return JSONResponse({"status": "ok"})


# ---- Standalone Admin Login / Logout (active only when ACT_CI_ADMIN_PASSWORD is set) ----


@ui_router.get("/login", response_class=HTMLResponse)
async def ui_login_page(
    request: Request,
    next: str | None = Query(default=None),
) -> Response:
    _require_admin_ui(request)
    target = _safe_next_path(next)
    admin_session: AdminSessionSigner | None = getattr(
        request.app.state, "admin_session", None
    )
    if admin_session is None or admin_session.verify(
        request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
    ):
        return RedirectResponse(url=target, status_code=303)
    return _render_login_template(request, next_path=target)


@ui_router.post("/login")
async def ui_login_submit(
    request: Request,
    csrf_token: str = Form(default=""),
    password: str = Form(default=""),
    next: str = Form(default="/runs"),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    target = _safe_next_path(next)
    admin_session: AdminSessionSigner | None = getattr(
        request.app.state, "admin_session", None
    )
    if admin_session is None:
        return RedirectResponse(url=target, status_code=303)

    limiter: LoginRateLimiter = request.app.state.login_limiter
    client_ip = _client_ip_for_login(request)
    if limiter.is_locked(client_ip):
        return _render_login_template(
            request,
            next_path=target,
            error="Too many failed login attempts. Wait a few minutes and try again.",
            status_code=429,
        )

    if not admin_session.check_password(password):
        limiter.record_failure(client_ip)
        return _render_login_template(
            request,
            next_path=target,
            error="Incorrect administrator password.",
            status_code=401,
        )

    limiter.reset(client_ip)
    resp = RedirectResponse(url=target, status_code=303)
    resp.set_cookie(
        key=ADMIN_SESSION_COOKIE_NAME,
        value=admin_session.issue(),
        max_age=admin_session.ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
    )
    return resp


@ui_router.post("/logout")
async def ui_logout(
    request: Request,
    csrf_token: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    admin_session: AdminSessionSigner | None = getattr(
        request.app.state, "admin_session", None
    )
    dest = "/login" if admin_session is not None else "/runs"
    resp = RedirectResponse(url=dest, status_code=303)
    resp.delete_cookie(key=ADMIN_SESSION_COOKIE_NAME, path="/")
    return resp


# ---- Downloads ----


@ui_router.get("/runs/{run_id}/artifacts/{file_id}")
async def ui_download_run_artifact(run_id: str, file_id: int, request: Request) -> Response:
    """Download one kept artifact file (ACT-36), always as an attachment."""
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    kept, handle = await run_in_threadpool(
        svc.open_run_artifact, ADMIN_PRINCIPAL, run_id, file_id
    )
    return download_response(kept, handle)
