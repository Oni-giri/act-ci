"""Server-rendered Admin Web UI routes (protected by Umbrel's app_proxy login)."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from act_ci import github_store, insights, rerun_failed, schedules
from act_ci.admin_access import (
    REFUSED_MESSAGE,
    AdminAccess,
    is_this_computer,
    parse_ip,
    peer_address,
)
from act_ci.artifacts import download_response
from act_ci.config import DEFAULT_RUNNER_IMAGE, DEFAULT_TIMEOUT_SECONDS, Settings
from act_ci.db import VALID_RUN_STATUSES
from act_ci.failed_tests import failures_text
from act_ci.log_reads import encode_pieces, json_response, text_pieces
from act_ci.models import (
    ApiError,
    ForbiddenError,
    NotFoundError,
    Principal,
    SetResourceLimitsRequest,
    TriggerRunRequest,
    UnauthorizedError,
    ValidationApiError,
)
from act_ci.security import (
    ADMIN_SESSION_COOKIE_NAME,
    AdminSessionSigner,
    CSRF_COOKIE_NAME,
    CsrfSigner,
    LoginRateLimiter,
)
from act_ci.branch_secrets import default_branch_only_keys
from act_ci.service import CiService, validate_job_allowed_networks, validate_relative_workspace_path
from act_ci.service import clean_runner_build_mode

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

PROJECT_PALETTE = (
    "var(--project-sky)",
    "var(--project-pink)",
    "var(--project-amber)",
)


class AdminLoginRedirect(Exception):
    """Raised when an unauthenticated browser hits a standalone Admin UI page."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


def _safe_next_path(raw_next: str | None) -> str:
    if not raw_next:
        return "/runs"
    cleaned = raw_next.strip()
    if (
        not cleaned.startswith("/")
        or cleaned.startswith("//")
        or cleaned.startswith("/\\")
        or "://" in cleaned
        or any(ch in cleaned for ch in ("\r", "\n", "\x00"))
    ):
        return "/runs"
    if cleaned.startswith("/login") or cleaned.startswith("/logout"):
        return "/runs"
    return cleaned


def _is_https_request(request: Request) -> bool:
    return (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "")
        .split(",", 1)[0]
        .strip()
        .lower()
        == "https"
    )


def _client_ip_for_login(request: Request) -> str:
    """The address to limit failed logins by.

    Only a proxy on this computer, or a login proxy, can say who the client is. Use the last
    address, because that's the one the proxy added: the client can make up any before it.
    """
    peer = peer_address(request)
    if peer is None:
        return "unknown"
    access: AdminAccess = request.app.state.admin_access
    if is_this_computer(peer) or access.is_login_proxy(peer):
        forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
        client = parse_ip(forwarded.rpartition(",")[2].strip())
        if client is not None:
            return str(client)
    return str(peer)


def _require_admin_ui(request: Request) -> None:
    """Reject bearer tokens on all UI routes, and enforce optional standalone admin login."""
    auth = request.headers.get("authorization")
    if auth:
        # Also record attempted bearer access against admin UI in audit log if token is parseable
        svc: CiService = request.app.state.service
        try:
            p = svc.authenticate_bearer(
                auth,
                source="api",
                attempted_action=f"admin.rejected:{request.method}:{request.url.path}",
            )
            svc.db.append_audit(
                source="api",
                token_id=p.token_id,
                token_name=p.token_name,
                role=p.role,
                action=f"admin.rejected:{request.method}:{request.url.path}",
                result="denied:admin_route_forbids_bearer",
            )
        except ApiError:
            pass
        raise ForbiddenError("Bearer tokens cannot access admin UI routes")

    admin_session: AdminSessionSigner | None = getattr(
        request.app.state, "admin_session", None
    )
    path = request.url.path
    if path == "/healthz" or path.startswith("/ui-assets/"):
        return
    if admin_session is None:
        access: AdminAccess = request.app.state.admin_access
        if not access.allowed_without_password(request):
            raise ForbiddenError(REFUSED_MESSAGE)
        return
    if path in ("/login", "/logout"):
        return

    cookie_val = request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
    if admin_session.verify(cookie_val):
        return

    if request.method in ("GET", "HEAD") and not path.endswith("/live"):
        from urllib.parse import quote

        target = path + (f"?{request.url.query}" if request.url.query else "")
        safe_target = _safe_next_path(target)
        raise AdminLoginRedirect(f"/login?next={quote(safe_target, safe='')}")
    raise UnauthorizedError("Admin login required")


ui_router = APIRouter(tags=["ui"], dependencies=[Depends(_require_admin_ui)])

ADMIN_PRINCIPAL = Principal(
    role="admin",
    token_id=None,
    token_name="admin-ui",
    source="admin",
)


def _effective_request_host(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        return forwarded.split(",", 1)[0].strip().lower()
    host = request.headers.get("host")
    if host:
        return host.strip().lower()
    return request.url.netloc.lower()


def _verify_same_origin_headers(request: Request) -> None:
    """Enforce same-origin headers on state-changing UI requests.

    Safari (even with no extensions) can send ``Origin: null`` on legitimate
    same-origin form POSTs (e.g. Private Browsing, tracking protection, or
    post-redirect) while still sending ``Sec-Fetch-Site: same-origin`` and/or a
    same-host ``Referer``. Allow ``Origin: null`` only when one of those
    same-origin signals matches; always reject cross-site Fetch Metadata and
    always enforce the HttpOnly CSRF cookie + HMAC token in ``_require_csrf``.
    """
    expected_host = _effective_request_host(request)
    if not expected_host:
        return

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        raise ForbiddenError(
            f"Cross-origin request rejected (Sec-Fetch-Site: {sec_fetch_site})"
        )

    referer = request.headers.get("referer")
    referer_host_matches = False
    if referer:
        parsed_ref = urlparse(referer.strip())
        if not parsed_ref.netloc or parsed_ref.netloc.lower() != expected_host:
            raise ForbiddenError("Cross-origin request rejected (Referer mismatch)")
        referer_host_matches = True

    origin = request.headers.get("origin")
    if origin:
        if origin.strip().lower() == "null":
            if sec_fetch_site == "same-origin" or referer_host_matches:
                return
            raise ForbiddenError("Cross-origin request rejected (null Origin)")
        parsed = urlparse(origin.strip())
        if not parsed.netloc or parsed.netloc.lower() != expected_host:
            raise ForbiddenError("Cross-origin request rejected (Origin mismatch)")


def _require_csrf(request: Request, csrf_token: str | None) -> None:
    _verify_same_origin_headers(request)
    signer: CsrfSigner = request.app.state.csrf
    session_id = request.cookies.get(CSRF_COOKIE_NAME) or ""
    if not CsrfSigner.is_valid_session_id(session_id):
        raise ForbiddenError("Invalid or missing CSRF session cookie")
    if not signer.verify(csrf_token, session_id=session_id):
        raise ForbiddenError("Invalid or missing CSRF token")


def _is_partial_run(r: Any) -> bool:
    if isinstance(r, dict):
        return bool(r.get("job_filter"))
    return bool(getattr(r, "partial", False))


def _filter_attention_runs(runs: list[Any]) -> list[Any]:
    """Return unresolved failures that need human attention.

    Assuming ``runs`` is ordered newest-first, a ``failed`` or ``timed_out`` run
    needs attention only when no newer run on the same repository has ``passed``
    and no newer active or completed run on the same ``(repo, ref)`` supersedes it.
    """
    attention: list[Any] = []
    passed_repos: set[str] = set()
    seen_refs: set[tuple[str, str]] = set()
    for r in runs:
        repo_name = r["repo_name"] if isinstance(r, dict) else r.repo
        ref = r["requested_ref"] if isinstance(r, dict) else r.ref
        st = r["status"] if isinstance(r, dict) else r.status
        key = (repo_name, ref)
        if st in ("running", "queued"):
            seen_refs.add(key)
        elif st == "passed":
            if _is_partial_run(r):
                # Only some jobs ran, so this pass doesn't show a failure was fixed.
                continue
            passed_repos.add(repo_name)
            seen_refs.add(key)
        elif st in ("failed", "timed_out"):
            if repo_name not in passed_repos and key not in seen_refs:
                attention.append(r)
            seen_refs.add(key)
    return attention


def _shell_counts_and_repos(svc: CiService) -> dict[str, Any]:
    raw_repos = svc.db.list_repos()
    all_runs = svc.db.list_runs(limit=500)
    run_counts_by_repo: dict[str, int] = {}
    status_counts: dict[str, int] = {s: 0 for s in VALID_RUN_STATUSES}
    for r in all_runs:
        rname = r["repo_name"]
        run_counts_by_repo[rname] = run_counts_by_repo.get(rname, 0) + 1
        st = r["status"]
        if st in status_counts:
            status_counts[st] += 1

    att_runs = _filter_attention_runs(all_runs)
    attention_count = len(att_runs)
    attention_failed = any(
        r["status"] in ("failed", "timed_out") for r in att_runs
    )

    sidebar_repos = []
    for idx, repo in enumerate(raw_repos):
        sidebar_repos.append(
            {
                "id": repo["id"],
                "name": repo["name"],
                "color": PROJECT_PALETTE[idx % len(PROJECT_PALETTE)],
                "run_count": run_counts_by_repo.get(repo["name"], 0),
            }
        )

    tokens = svc.db.list_tokens()
    active_token_count = sum(1 for t in tokens if not t["revoked_at"])
    recent_audits = svc.db.list_audit_logs(limit=200)
    denied_audit_count = sum(
        1
        for a in recent_audits
        if a["result"].startswith(("denied", "unauthorized"))
    )

    return {
        "sidebar_repos": sidebar_repos,
        "nav_runs_count": len(all_runs),
        "nav_attention_count": attention_count,
        "nav_attention_failed": attention_failed,
        "nav_repos_count": len(raw_repos),
        "nav_tokens_count": active_token_count,
        "nav_denied_count": denied_audit_count,
        "all_status_counts": status_counts,
        "all_runs_total": len(all_runs),
    }


def _render_template(
    request: Request,
    template_name: str,
    active_nav: str,
    *,
    status_code: int = 200,
    **extra: Any,
) -> HTMLResponse:
    svc: CiService = request.app.state.service
    signer: CsrfSigner = request.app.state.csrf
    existing_sid = request.cookies.get(CSRF_COOKIE_NAME)
    if CsrfSigner.is_valid_session_id(existing_sid):
        session_id = existing_sid  # type: ignore[assignment]
        needs_cookie = False
    else:
        session_id = signer.generate_session_id()
        needs_cookie = True

    ctx: dict[str, Any] = {
        "request": request,
        "active_nav": active_nav,
        "csrf_token": signer.issue(session_id=session_id),
        "admin_auth_enabled": getattr(request.app.state, "admin_session", None)
        is not None,
    }
    ctx.update(_shell_counts_and_repos(svc))
    ctx.update(extra)
    # Same output as TemplateResponse, but encoded in pieces: run pages can include large logs.
    pieces = templates.get_template(template_name).generate(ctx)
    resp = HTMLResponse(encode_pieces(pieces), status_code=status_code)
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if needs_cookie:
        resp.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=session_id,
            max_age=signer.ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            path="/",
        )
    return resp


def _render_login_template(
    request: Request,
    *,
    next_path: str,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    signer: CsrfSigner = request.app.state.csrf
    existing_sid = request.cookies.get(CSRF_COOKIE_NAME)
    if CsrfSigner.is_valid_session_id(existing_sid):
        session_id = existing_sid  # type: ignore[assignment]
        needs_cookie = False
    else:
        session_id = signer.generate_session_id()
        needs_cookie = True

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
        resp.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=session_id,
            max_age=signer.ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            path="/",
        )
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
    static_root = STATIC_DIR.resolve()
    candidate = (static_root / asset_path).resolve()
    if (
        candidate == static_root
        or static_root not in candidate.parents
        or not candidate.is_file()
    ):
        return Response(status_code=404)
    return FileResponse(candidate)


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


# ---- Runs List & Trigger ----


@ui_router.get("/", response_class=HTMLResponse)
@ui_router.get("/runs", response_class=HTMLResponse)
def ui_runs_list(  # sync on purpose: FastAPI runs it in a worker thread, off the event loop
    request: Request,
    repo: str | None = Query(default=None),
    status: str | None = Query(default=None),
    flash: str | None = Query(default=None),
) -> HTMLResponse:
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    repos = svc.list_repos(ADMIN_PRINCIPAL)
    clean_repo = repo.strip() if repo and repo.strip() else None
    raw_status = status.strip() if status and status.strip() else None
    is_attention = raw_status == "attention"
    clean_status = raw_status if raw_status in VALID_RUN_STATUSES else None

    repo_scoped_runs = svc.list_runs(
        ADMIN_PRINCIPAL, repo=clean_repo, status=None, limit=200
    )
    tab_counts: dict[str, int] = {s: 0 for s in VALID_RUN_STATUSES}
    for r in repo_scoped_runs:
        if r.status in tab_counts:
            tab_counts[r.status] += 1

    attention_runs = _filter_attention_runs(repo_scoped_runs)
    attention_count = len(attention_runs)
    attention_has_failed = any(
        r.status in ("failed", "timed_out") for r in attention_runs
    )

    if is_attention:
        runs = attention_runs[:100]
        selected_status = "attention"
    else:
        runs = svc.list_runs(
            ADMIN_PRINCIPAL, repo=clean_repo, status=clean_status, limit=100
        )
        selected_status = clean_status or ""

    step_counts = svc.db.count_run_steps_by_status([r.id for r in runs])
    step_summaries: dict[str, dict[str, int]] = {
        run_id: {
            "passed": counts.get("passed", 0),
            "failed": counts.get("failed", 0),
            "total": sum(counts.values()),
        }
        for run_id, counts in step_counts.items()
    }

    return _render_template(
        request,
        "runs.html",
        "runs",
        runs=runs,
        repos=repos,
        selected_repo=clean_repo or "",
        selected_status=selected_status,
        statuses=VALID_RUN_STATUSES,
        tab_counts=tab_counts,
        tab_total=len(repo_scoped_runs),
        attention_count=attention_count,
        attention_has_failed=attention_has_failed,
        step_summaries=step_summaries,
        log_retention=svc.log_retention_summary_admin(),
        queue_status=svc.current_queue_status(),
        flash=flash,
    )


@ui_router.post("/runs/trigger")
async def ui_trigger_run(
    request: Request,
    csrf_token: str = Form(default=""),
    repo: str = Form(...),
    ref: str = Form(default="HEAD"),
    workflow: str = Form(default=""),
    event: str = Form(default=""),
    private: str | None = Form(default=None),
    group: str = Form(default=""),
    ram_mb: str = Form(default=""),
    cpus: str = Form(default=""),
    job: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    parsed_ram: int | None = None
    parsed_cpus: float | None = None
    if ram_mb.strip():
        try:
            parsed_ram = int(ram_mb.strip())
        except ValueError as exc:
            raise ValidationApiError("ram_mb must be an integer") from exc
    if cpus.strip():
        try:
            parsed_cpus = float(cpus.strip())
        except ValueError as exc:
            raise ValidationApiError("cpus must be a number") from exc
    optional: dict[str, Any] = {}
    if group.strip():
        # Leave it unset when blank, so the repository's default group still applies.
        optional["group"] = group.strip()
    req = TriggerRunRequest(
        repo=repo.strip(),
        ref=ref.strip() or "HEAD",
        workflow=workflow.strip() or None,
        event=event.strip() or None,
        private=bool(private),
        ram_mb=parsed_ram,
        cpus=parsed_cpus,
        job=job.strip() or None,
        **optional,
    )
    run = svc.trigger_run(ADMIN_PRINCIPAL, req)
    return RedirectResponse(url=f"/runs/{run.id}", status_code=303)


def _format_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _format_duration(seconds: float | None) -> str:
    """Short step duration, like ``4.2 s``, ``38 s``, ``3 m 05 s`` or ``1 h 02 m``."""
    if seconds is None:
        return ""
    secs = max(0.0, float(seconds))
    if secs < 9.95:
        return f"{secs:.1f} s"
    if secs < 59.5:
        return f"{secs:.0f} s"
    whole = int(round(secs))
    if whole < 3600:
        return f"{whole // 60} m {whole % 60:02d} s"
    return f"{whole // 3600} h {(whole % 3600) // 60:02d} m"


templates.env.filters["filesize"] = _format_bytes
templates.env.filters["duration"] = _format_duration
templates.env.filters["text_pieces"] = text_pieces


@ui_router.post("/runs/clear-logs")
async def ui_clear_old_logs(
    request: Request,
    csrf_token: str = Form(default=""),
    days: int = Form(...),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    try:
        # VACUUM can take a moment on a large database; keep the event loop free.
        stats = await run_in_threadpool(svc.clear_logs_older_than_admin, days)
    except ApiError as exc:
        return RedirectResponse(url=f"/runs?flash={quote_plus(exc.detail)}", status_code=303)
    if stats["runs"]:
        noun = "run" if stats["runs"] == 1 else "runs"
        msg = (
            f"Cleared logs from {stats['runs']} {noun} older than {days} days, "
            f"freeing about {_format_bytes(stats['bytes'])}"
        )
    else:
        msg = f"No logs older than {days} days to clear"
    return RedirectResponse(url=f"/runs?flash={quote_plus(msg)}", status_code=303)


@ui_router.post("/queue/drain")
async def ui_set_drain_mode(
    request: Request,
    csrf_token: str = Form(default=""),
    draining: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    on = draining == "1"
    svc.set_drain_mode(ADMIN_PRINCIPAL, on)
    msg = (
        "Drain mode on: no new runs start, active runs finish"
        if on
        else "Drain mode off: queued runs start again"
    )
    return RedirectResponse(url=f"/runs?flash={quote_plus(msg)}", status_code=303)


@ui_router.get("/runs/{run_id}", response_class=HTMLResponse)
async def ui_run_detail(run_id: str, request: Request) -> HTMLResponse:
    _require_admin_ui(request)
    return await request.app.state.log_reads.run(_run_detail_response, request, run_id)


def _run_detail_response(request: Request, run_id: str) -> HTMLResponse:
    svc: CiService = request.app.state.service
    run = svc.get_run_status(ADMIN_PRINCIPAL, run_id)
    logs = svc.get_run_logs(ADMIN_PRINCIPAL, run_id)
    has_failed_step = any(st.status == "failed" for job in logs.jobs for st in job.steps)
    failures = svc.get_run_failures(ADMIN_PRINCIPAL, run_id) if has_failed_step else None
    overlay_info = svc.get_run_private_overlay_admin_or_operator(ADMIN_PRINCIPAL, run_id)
    pr_commit = github_store.pr_commit_for_run_or_original(svc.db, run_id)
    fork_pr_run = bool(pr_commit and pr_commit["is_fork"])
    row = svc.db.get_run(run_id)
    artifacts = svc.list_run_artifacts(ADMIN_PRINCIPAL, run_id)
    return _render_template(
        request,
        "run_detail.html",
        "runs",
        run=run,
        logs=logs,
        failures=failures,
        failures_text=failures_text(failures) if failures else "",
        artifacts=artifacts,
        overlay_info=overlay_info,
        # Fork pull request code only runs through approval (ACT-3): no "Re-run commit".
        fork_pr_run=fork_pr_run,
        # Failed jobs the "Rerun failed jobs" button would rerun (ACT-37).
        rerun_jobs=[] if fork_pr_run or not row else rerun_failed.rerunnable_jobs(svc, row),
        flash=request.query_params.get("flash"),
        error=request.query_params.get("error"),
    )


@ui_router.get("/runs/{run_id}/artifacts/{file_id}")
async def ui_download_run_artifact(run_id: str, file_id: int, request: Request) -> Response:
    """Download one kept artifact file (ACT-36), always as an attachment."""
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    kept, handle = await run_in_threadpool(
        svc.open_run_artifact, ADMIN_PRINCIPAL, run_id, file_id
    )
    return download_response(kept, handle)


@ui_router.get("/runs/{run_id}/live")
async def ui_run_live_fragment(run_id: str, request: Request) -> Response:
    """Admin-only JSON endpoint polled by the Run Detail page while a run is queued or running."""
    _require_admin_ui(request)
    return await request.app.state.log_reads.run(_run_live_response, request, run_id)


def _run_live_response(request: Request, run_id: str) -> Response:
    svc: CiService = request.app.state.service
    run = svc.get_run_status(ADMIN_PRINCIPAL, run_id)
    logs = svc.get_run_logs(ADMIN_PRINCIPAL, run_id)
    return json_response(
        {
            "run": run.model_dump(),
            "jobs": [j.model_dump() for j in logs.jobs],
        }
    )


@ui_router.post("/runs/{run_id}/cancel")
async def ui_cancel_run(
    run_id: str,
    request: Request,
    csrf_token: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    svc.cancel_run(ADMIN_PRINCIPAL, run_id)
    return RedirectResponse(url=f"/runs/{run_id}", status_code=303)


@ui_router.post("/runs/{run_id}/run-again")
async def ui_run_again(
    run_id: str,
    request: Request,
    csrf_token: str = Form(default=""),
) -> Response:
    """Run the same commit and settings again, even if a passing result could be reused."""
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    run = svc.run_again(ADMIN_PRINCIPAL, run_id)
    return RedirectResponse(url=f"/runs/{run.id}", status_code=303)


@ui_router.post("/runs/{run_id}/rerun-failed")
async def ui_rerun_failed_jobs(
    run_id: str,
    request: Request,
    csrf_token: str = Form(default=""),
) -> Response:
    """Queue one partial run per failed job of a finished run, at the same commit (ACT-37)."""
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    page = f"/runs/{quote_plus(run_id)}"
    try:
        result = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, run_id)
    except ValidationApiError as exc:
        return RedirectResponse(url=f"{page}?error={quote_plus(exc.detail)}", status_code=303)
    if len(result.runs) == 1:
        return RedirectResponse(url=f"/runs/{quote_plus(result.runs[0].id)}", status_code=303)
    msg = f"Queued {len(result.runs)} partial runs, one per failed job"
    return RedirectResponse(url=f"{page}?flash={quote_plus(msg)}", status_code=303)


# ---- Repos Page ----


@ui_router.get("/repos", response_class=HTMLResponse)
async def ui_repos_page(
    request: Request,
    edit: int | None = Query(default=None),
    flash: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    cfg: Settings = request.app.state.settings
    dep_cache = request.app.state.worker.dep_cache
    raw_repos = svc.db.list_repos()
    repo_items = []
    edit_repo: dict[str, Any] | None = None
    for r in raw_repos:
        sec_keys = json.loads(r.get("secret_keys_json") or "[]")
        item = {
            "id": r["id"],
            "name": r["name"],
            "git_url": r["git_url"],
            "credential_type": r["credential_type"],
            "has_credential": bool(r["encrypted_credential"]),
            "default_image": r["default_image"],
            "timeout_seconds": r["timeout_seconds"],
            "allow_dind": bool(cfg.allow_dind_jobs and r.get("allow_dind")),
            "reuse_max_age_hours": int(r.get("reuse_max_age_hours") or 0),
            "max_active_runs": r.get("max_active_runs"),
            "queue_priority": int(r.get("queue_priority") or 0),
            "cancel_outdated_branches": bool(r.get("cancel_outdated_branches")),
            "default_branch": r.get("default_branch") or "",
            "secret_keys": sec_keys,
            "default_branch_secret_keys": sorted(
                default_branch_only_keys(r) & set(sec_keys)
            ),
            "updated_at": r["updated_at"],
            "job_allowed_networks": str(r.get("job_allowed_networks") or "").split(),
            "runner_build": str(r.get("runner_build") or "off"),
        }
        repo_items.append(item)
        if edit is not None and r["id"] == edit:
            edit_repo = item

    return _render_template(
        request,
        "repos.html",
        "repos",
        repos=repo_items,
        edit_repo=edit_repo,
        default_image=cfg.default_runner_image,
        default_timeout=DEFAULT_TIMEOUT_SECONDS,
        allow_dind_jobs=cfg.allow_dind_jobs,
        server_job_networks=cfg.job_allowed_networks,
        global_credential=svc.get_global_git_credential_status(),
        slot_statuses=request.app.state.worker.slot_statuses(),
        cache_bytes=await run_in_threadpool(dep_cache.saved_bytes) if dep_cache.enabled else None,
        cache_max_bytes=dep_cache.max_bytes,
        cache_problem=(
            await run_in_threadpool(request.app.state.worker.cache_problem)
            if dep_cache.enabled
            else None
        ),
        flash=flash,
        error=error,
    )


@ui_router.post("/repos/clear-cache")
async def ui_clear_dependency_cache(
    request: Request,
    csrf_token: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    try:
        size = await run_in_threadpool(request.app.state.worker.dep_cache.clear)
    except (OSError, sqlite3.Error):
        return RedirectResponse(
            url="/repos?error=The+dependency+cache+could+not+be+cleared", status_code=303
        )
    msg = quote_plus(f"Cleared {_format_bytes(size)} from the dependency cache")
    return RedirectResponse(url=f"/repos?flash={msg}", status_code=303)


@ui_router.post("/repos/git-credential")
async def ui_set_global_git_credential(
    request: Request,
    csrf_token: str = Form(default=""),
    git_credential_type: str = Form(default="token"),
    git_credential_value: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    from urllib.parse import quote_plus

    try:
        svc.set_global_git_credential_admin(
            credential_type=git_credential_type,
            credential_value=git_credential_value,
        )
        return RedirectResponse(
            url="/repos?flash=Global+Git+connection+saved", status_code=303
        )
    except ApiError as exc:
        return RedirectResponse(
            url=f"/repos?error={quote_plus(exc.detail)}", status_code=303
        )


@ui_router.post("/repos")
async def ui_create_repo(
    request: Request,
    csrf_token: str = Form(default=""),
    name: str = Form(...),
    git_url: str = Form(...),
    credential_type: str = Form(default="global"),
    credential_value: str = Form(default=""),
    default_image: str = Form(default=DEFAULT_RUNNER_IMAGE),
    timeout_seconds: int = Form(default=DEFAULT_TIMEOUT_SECONDS),
    allow_dind: str | None = Form(default=None),
    secrets_text: str = Form(default=""),
    reuse_hours: str = Form(default=""),
    max_active_runs: str = Form(default=""),
    queue_priority: str = Form(default="0"),
    cancel_outdated_branches: str | None = Form(default=None),
    default_branch: str = Form(default=""),
    default_branch_secrets_text: str = Form(default=""),
    job_allowed_networks: str = Form(default=""),
    runner_build: str = Form(default="off"),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    try:
        allowed_networks = validate_job_allowed_networks(job_allowed_networks)
        clean_runner_build = clean_runner_build_mode(runner_build)
        secrets_dict = _parse_dotenv_secrets(secrets_text)
        svc.clean_queue_limits(max_active_runs, queue_priority)
        svc.clean_branch_rules(default_branch)
        default_branch_secrets = _parse_dotenv_secrets(default_branch_secrets_text)
        secrets_dict.update(default_branch_secrets)
        created = svc.create_repo_admin(
            name=name,
            git_url=git_url,
            credential_type=credential_type,
            credential_value=credential_value,
            default_image=default_image,
            timeout_seconds=timeout_seconds,
            allow_dind=bool(allow_dind),
            secrets_dict=secrets_dict,
            reuse_max_age_hours=reuse_hours.strip() or 0,
            # Saved with the secrets, so no run sees them unmarked (ACT-32).
            default_branch_secret_keys=default_branch_secrets,
        )
        svc.set_repo_queue_limits_admin(
            created["id"], max_active_runs=max_active_runs, queue_priority=queue_priority
        )
        svc.set_repo_branch_rules_admin(
            created["id"],
            cancel_outdated_branches=bool(cancel_outdated_branches),
            default_branch=default_branch,
        )
        if allowed_networks:
            svc.set_job_allowed_networks_admin(created["id"], job_allowed_networks)
        if clean_runner_build != "off":
            svc.set_runner_build_admin(created["id"], clean_runner_build)
        return RedirectResponse(url="/repos?flash=Repository+saved", status_code=303)
    except ApiError as exc:
        from urllib.parse import quote_plus

        return RedirectResponse(
            url=f"/repos?error={quote_plus(exc.detail)}", status_code=303
        )


@ui_router.post("/repos/{repo_id}/edit")
async def ui_update_repo(
    repo_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    name: str = Form(...),
    git_url: str = Form(...),
    credential_type: str = Form(default="global"),
    credential_value: str = Form(default=""),
    default_image: str = Form(default=DEFAULT_RUNNER_IMAGE),
    timeout_seconds: int = Form(default=DEFAULT_TIMEOUT_SECONDS),
    allow_dind: str | None = Form(default=None),
    secrets_text: str = Form(default=""),
    clear_secrets: str | None = Form(default=None),
    reuse_hours: str = Form(default=""),
    max_active_runs: str = Form(default=""),
    queue_priority: str = Form(default="0"),
    cancel_outdated_branches: str | None = Form(default=None),
    default_branch: str = Form(default=""),
    default_branch_secrets_text: str = Form(default=""),
    default_branch_secrets: list[str] = Form(default=[]),
    default_branch_marks_shown: str | None = Form(default=None),
    job_allowed_networks: str = Form(default=""),
    job_networks_shown: str | None = Form(default=None),
    runner_build: str | None = Form(default=None),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    try:
        if job_networks_shown:
            validate_job_allowed_networks(job_allowed_networks)
        # Left out of the form: keep the repository's setting.
        clean_runner_build = (
            None if runner_build is None else clean_runner_build_mode(runner_build)
        )
        secrets_updates = _parse_dotenv_secrets(secrets_text)
        svc.clean_queue_limits(max_active_runs, queue_priority)
        svc.clean_branch_rules(default_branch)
        new_default_branch_secrets = _parse_dotenv_secrets(default_branch_secrets_text)
        secrets_updates.update(new_default_branch_secrets)
        existing = svc.db.get_repo_by_id(repo_id)
        # Without the tick boxes on the form, keep the marks the repository already has.
        marked = (
            set(default_branch_secrets)
            if default_branch_marks_shown
            else (default_branch_only_keys(existing) if existing else set())
        )
        marked |= set(new_default_branch_secrets)
        svc.update_repo_admin(
            repo_id,
            name=name,
            git_url=git_url,
            credential_type=credential_type,
            credential_value=credential_value,
            keep_existing_credential=True,
            default_image=default_image,
            timeout_seconds=timeout_seconds,
            allow_dind=bool(allow_dind),
            secrets_updates=secrets_updates,
            replace_secrets=bool(clear_secrets),
            reuse_max_age_hours=reuse_hours.strip() or 0,
            # Saved with the secrets, so no run sees a new one unmarked (ACT-32).
            default_branch_secret_keys=marked,
        )
        svc.set_repo_queue_limits_admin(
            repo_id, max_active_runs=max_active_runs, queue_priority=queue_priority
        )
        svc.set_repo_branch_rules_admin(
            repo_id,
            cancel_outdated_branches=bool(cancel_outdated_branches),
            default_branch=default_branch,
        )
        if job_networks_shown:
            svc.set_job_allowed_networks_admin(repo_id, job_allowed_networks)
        if clean_runner_build is not None:
            svc.set_runner_build_admin(repo_id, clean_runner_build)
        return RedirectResponse(url="/repos?flash=Repository+updated", status_code=303)
    except ApiError as exc:
        from urllib.parse import quote_plus

        return RedirectResponse(
            url=f"/repos?edit={repo_id}&error={quote_plus(exc.detail)}",
            status_code=303,
        )


@ui_router.post("/repos/{repo_id}/delete")
async def ui_delete_repo(
    repo_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    svc.delete_repo_admin(repo_id)
    return RedirectResponse(url="/repos?flash=Repository+removed", status_code=303)


# ---- Repository and workflow limits ----


def _parse_limit_form(ram_mb: str, cpus: str) -> tuple[int | None, float | None]:
    """Blank fields clear a limit."""
    parsed_ram: int | None = None
    parsed_cpus: float | None = None
    if ram_mb.strip():
        try:
            parsed_ram = int(ram_mb.strip())
        except ValueError as exc:
            raise ValidationApiError("RAM must be a whole number of MB, or blank") from exc
    if cpus.strip():
        try:
            parsed_cpus = float(cpus.strip())
        except ValueError as exc:
            raise ValidationApiError("CPUs must be a number, or blank") from exc
        if not math.isfinite(parsed_cpus):
            raise ValidationApiError("CPUs must be a number, or blank")
    return parsed_ram, parsed_cpus


def _repo_or_404(svc: CiService, repo_id: int) -> dict[str, Any]:
    repo_row = svc.db.get_repo_by_id(repo_id)
    if not repo_row:
        raise NotFoundError(f"Repository id={repo_id} not found")
    return repo_row


@ui_router.get("/repos/{repo_id}/limits", response_class=HTMLResponse)
def ui_repo_limits_page(  # sync on purpose: FastAPI runs it in a worker thread
    repo_id: int,
    request: Request,
    flash: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    repo_row = _repo_or_404(svc, repo_id)
    return _render_template(
        request,
        "repo_limits.html",
        "repos",
        repo_id=repo_id,
        limits=svc.resource_limits_view(repo_row),
        **_repo_limits_extra(svc, repo_row),
        flash=flash,
        error=error,
    )


def _repo_limits_extra(svc: CiService, repo_row: dict[str, Any]) -> dict[str, Any]:
    """Suggested RAM limits for the limits page."""
    return {
        "suggestions": insights.ram_suggestions(svc.db, svc.settings, repo_row),
        "suggestion_min_runs": insights.SUGGESTION_MIN_RUNS,
        "suggestion_headroom_pct": round(insights.SUGGESTION_HEADROOM * 100),
    }


@ui_router.post("/repos/{repo_id}/limits")
async def ui_set_repo_limits(
    repo_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    workflow: str = Form(default=""),
    ram_mb: str = Form(default=""),
    cpus: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    repo_row = _repo_or_404(svc, repo_id)
    page = f"/repos/{repo_id}/limits"
    try:
        parsed_ram, parsed_cpus = _parse_limit_form(ram_mb, cpus)
        svc.set_resource_limits(
            ADMIN_PRINCIPAL,
            repo_row["name"],
            SetResourceLimitsRequest(
                workflow=workflow.strip() or None, ram_mb=parsed_ram, cpus=parsed_cpus
            ),
        )
    except ApiError as exc:
        return RedirectResponse(url=f"{page}?error={quote_plus(exc.detail)}", status_code=303)
    cleared = parsed_ram is None and parsed_cpus is None
    msg = "Limits cleared" if cleared else "Limits saved"
    return RedirectResponse(url=f"{page}?flash={quote_plus(msg)}", status_code=303)


@ui_router.post("/repos/{repo_id}/limits/accept")
async def ui_accept_ram_suggestion(
    repo_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    workflow: str = Form(default=""),
    ram_mb: str = Form(...),
) -> Response:
    """Save a suggested RAM limit for a workflow (or the repository), keeping its CPU limit."""
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    repo_row = _repo_or_404(svc, repo_id)
    page = f"/repos/{repo_id}/limits"
    try:
        parsed_ram, _ = _parse_limit_form(ram_mb, "")
        if parsed_ram is None:
            raise ValidationApiError("RAM must be a whole number of MB")
        wf = workflow.strip() or None
        current = svc.resource_limits_view(repo_row)
        if wf:
            norm_wf = validate_relative_workspace_path(wf)
            keep_cpus = next(
                (w.cpus for w in current.workflows if w.workflow == norm_wf), None
            )
        else:
            keep_cpus = current.default_cpus
        svc.set_resource_limits(
            ADMIN_PRINCIPAL,
            repo_row["name"],
            SetResourceLimitsRequest(workflow=wf, ram_mb=parsed_ram, cpus=keep_cpus),
        )
    except ApiError as exc:
        return RedirectResponse(url=f"{page}?error={quote_plus(exc.detail)}", status_code=303)
    msg = f"Saved {parsed_ram} MB RAM for {wf or 'the repository'}"
    return RedirectResponse(url=f"{page}?flash={quote_plus(msg)}", status_code=303)


# ---- Scheduled runs (ACT-39) ----


def _schedule_form_args(
    cron: str, ref: str, workflow: str, event: str, enabled: str
) -> dict[str, Any]:
    return {
        "cron": cron,
        "ref": ref,
        "workflow": workflow.strip() or None,
        "event": event.strip() or None,
        "enabled": bool(enabled.strip()),
    }


@ui_router.get("/repos/{repo_id}/schedules", response_class=HTMLResponse)
def ui_repo_schedules_page(  # sync on purpose: FastAPI runs it in a worker thread
    repo_id: int,
    request: Request,
    flash: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    repo_row = _repo_or_404(svc, repo_id)
    return _render_template(
        request,
        "repo_schedules.html",
        "repos",
        repo_id=repo_id,
        repo_name=repo_row["name"],
        default_ref=repo_row.get("default_branch") or "main",
        schedules=[schedules.to_view(r) for r in schedules.list_schedule_rows(svc, repo_id)],
        min_interval_minutes=schedules.MIN_INTERVAL_MINUTES,
        max_schedules=schedules.MAX_SCHEDULES_PER_REPO,
        draining=svc.queue_control.draining,
        flash=flash,
        error=error,
    )


@ui_router.post("/repos/{repo_id}/schedules")
async def ui_create_schedule(
    repo_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    cron: str = Form(default=""),
    ref: str = Form(default=""),
    workflow: str = Form(default=""),
    event: str = Form(default=""),
    enabled: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    _repo_or_404(svc, repo_id)
    page = f"/repos/{repo_id}/schedules"
    try:
        schedules.create_schedule_admin(
            svc, repo_id, **_schedule_form_args(cron, ref, workflow, event, enabled)
        )
    except ApiError as exc:
        return RedirectResponse(url=f"{page}?error={quote_plus(exc.detail)}", status_code=303)
    return RedirectResponse(url=f"{page}?flash=Schedule+added", status_code=303)


@ui_router.post("/repos/{repo_id}/schedules/{schedule_id}/edit")
async def ui_update_schedule(
    repo_id: int,
    schedule_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    cron: str = Form(default=""),
    ref: str = Form(default=""),
    workflow: str = Form(default=""),
    event: str = Form(default=""),
    enabled: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    _repo_or_404(svc, repo_id)
    page = f"/repos/{repo_id}/schedules"
    try:
        schedules.update_schedule_admin(
            svc, repo_id, schedule_id, **_schedule_form_args(cron, ref, workflow, event, enabled)
        )
    except ApiError as exc:
        return RedirectResponse(url=f"{page}?error={quote_plus(exc.detail)}", status_code=303)
    return RedirectResponse(url=f"{page}?flash=Schedule+saved", status_code=303)


@ui_router.post("/repos/{repo_id}/schedules/{schedule_id}/delete")
async def ui_delete_schedule(
    repo_id: int,
    schedule_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    _repo_or_404(svc, repo_id)
    page = f"/repos/{repo_id}/schedules"
    if not schedules.delete_schedule_admin(svc, repo_id, schedule_id):
        return RedirectResponse(
            url=f"{page}?error={quote_plus('Schedule not found')}", status_code=303
        )
    return RedirectResponse(url=f"{page}?flash=Schedule+removed", status_code=303)


# ---- Impact page ----


@ui_router.get("/impact", response_class=HTMLResponse)
def ui_impact_page(  # sync on purpose: FastAPI runs it in a worker thread
    request: Request,
    days: int = Query(default=insights.DEFAULT_IMPACT_WINDOW_DAYS),
    flash: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    cfg: Settings = request.app.state.settings
    summary = insights.impact_summary(
        svc.db, cfg, days=days, slot_count=len(cfg.effective_docker_hosts())
    )
    return _render_template(
        request,
        "impact.html",
        "impact",
        summary=summary,
        window_choices=insights.IMPACT_WINDOW_CHOICES_DAYS,
        impact_repos=[{"id": r["id"], "name": r["name"]} for r in svc.db.list_repos()],
        flash=flash,
        error=error,
    )


@ui_router.post("/impact/settings")
async def ui_save_impact_settings(
    request: Request,
    csrf_token: str = Form(default=""),
    rate_per_minute: str = Form(default=""),
    repo_ids: list[int] = Form(default=[]),
    days: int = Form(default=insights.DEFAULT_IMPACT_WINDOW_DAYS),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    try:
        rate = insights.parse_rate(rate_per_minute)
        insights.save_impact_settings(svc.db, rate_per_minute=rate, repo_ids=repo_ids)
    except ApiError as exc:
        return RedirectResponse(
            url=f"/impact?days={days}&error={quote_plus(exc.detail)}", status_code=303
        )
    return RedirectResponse(url=f"/impact?days={days}&flash=Settings+saved", status_code=303)


# ---- Tokens Page ----


@ui_router.get("/tokens", response_class=HTMLResponse)
async def ui_tokens_page(
    request: Request,
    flash: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    tokens = _tokens_with_queue_limits(svc)
    return _render_template(
        request,
        "tokens.html",
        "tokens",
        tokens=tokens,
        created_token=None,
        created_token_meta=None,
        flash=flash,
        error=error,
    )


@ui_router.post("/tokens", response_class=HTMLResponse)
async def ui_create_token(
    request: Request,
    csrf_token: str = Form(default=""),
    name: str = Form(...),
    role: str = Form(...),
    max_active_runs: str = Form(default=""),
    queue_priority: str = Form(default="0"),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    try:
        svc.clean_queue_limits(max_active_runs, queue_priority)
        meta, raw_token = svc.create_token(name=name, role=role)
        svc.set_token_queue_limits_admin(
            meta["id"], max_active_runs=max_active_runs, queue_priority=queue_priority
        )
    except ApiError as exc:
        from urllib.parse import quote_plus

        return RedirectResponse(
            url=f"/tokens?error={quote_plus(exc.detail)}", status_code=303
        )

    # Render directly in response to POST (never put raw token in URL query string or DB!)
    tokens = _tokens_with_queue_limits(svc)
    return _render_template(
        request,
        "tokens.html",
        "tokens",
        status_code=201,
        tokens=tokens,
        created_token=raw_token,
        created_token_meta=meta,
        flash=None,
        error=None,
    )


@ui_router.post("/tokens/{token_id}/revoke")
async def ui_revoke_token(
    token_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    svc.revoke_token(token_id)
    return RedirectResponse(url="/tokens?flash=Token+revoked", status_code=303)


def _tokens_with_queue_limits(svc: CiService) -> list[dict[str, Any]]:
    limits = svc.db.list_token_queue_limits()
    return [
        {**t, **limits.get(int(t["id"]), {"max_active_runs": None, "queue_priority": 0})}
        for t in svc.list_tokens()
    ]


@ui_router.post("/tokens/{token_id}/queue")
async def ui_set_token_queue_limits(
    token_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    max_active_runs: str = Form(default=""),
    queue_priority: str = Form(default="0"),
) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    svc: CiService = request.app.state.service
    try:
        svc.set_token_queue_limits_admin(
            token_id, max_active_runs=max_active_runs, queue_priority=queue_priority
        )
    except ApiError as exc:
        return RedirectResponse(url=f"/tokens?error={quote_plus(exc.detail)}", status_code=303)
    return RedirectResponse(url="/tokens?flash=Queue+settings+saved", status_code=303)


# ---- Audit Activity Page ----


@ui_router.get("/activity", response_class=HTMLResponse)
async def ui_activity_page(
    request: Request,
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> HTMLResponse:
    _require_admin_ui(request)
    svc: CiService = request.app.state.service
    entries = svc.db.list_audit_logs(limit=limit, offset=offset)
    total = svc.db.count_audit_logs()
    ok_count = sum(1 for e in entries if e["result"] == "ok" or e["result"].startswith("noop"))
    blocked_count = sum(
        1 for e in entries if e["result"].startswith(("denied", "unauthorized"))
    )
    api_count = sum(1 for e in entries if e["source"] == "api")
    mcp_count = sum(1 for e in entries if e["source"] == "mcp")
    return _render_template(
        request,
        "activity.html",
        "activity",
        entries=entries,
        total=total,
        ok_count=ok_count,
        blocked_count=blocked_count,
        api_count=api_count,
        mcp_count=mcp_count,
        limit=limit,
        offset=offset,
    )
