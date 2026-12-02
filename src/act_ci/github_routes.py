"""Routes for the optional GitHub integration.

- ``POST /api/v1/github/webhook``: GitHub webhook receiver. It answers 404 until an admin turns
  the webhook on, and then only accepts requests signed with the webhook secret. It's the only
  route that doesn't need a login or bearer token, and it never returns run details.
- ``/github`` admin pages: settings, per-repository options and fork approvals. They use the same
  admin protection as every other admin page.
"""

from __future__ import annotations

import threading
import time
from typing import Any
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from act_ci import github_store as store
from act_ci.github import parse_github_repo
from act_ci.github_integration import WEBHOOK_PATH, GitHubIntegration
from act_ci.models import ApiError
from act_ci.ui_routes import _render_template, _require_admin_ui, _require_csrf

MAX_WEBHOOK_BODY_BYTES = 5 * 1024 * 1024
WEBHOOK_ACTOR = "github-webhook"
# Anyone can send requests to the webhook, so refused ones are audited at most once a minute
# per reason, with how many more there were.
FAILED_WEBHOOK_AUDIT_SECONDS = 60.0

github_webhook_router = APIRouter(tags=["github"])
github_admin_router = APIRouter(tags=["ui"], dependencies=[Depends(_require_admin_ui)])


def _audit_webhook(request: Request, result: str, repo_name: str | None = None) -> None:
    request.app.state.db.append_audit(
        source="api",
        token_id=None,
        token_name=WEBHOOK_ACTOR,
        role=None,
        action="github.webhook",
        repo_name=repo_name,
        result=result,
    )


class _FailedWebhookAudit:
    """Counts refused webhook requests so they don't fill the audit log."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._skipped: dict[str, int] = {}

    def record(self, request: Request, result: str) -> None:
        now = time.monotonic()
        with self._lock:
            last = self._last.get(result)
            if last is not None and now - last < FAILED_WEBHOOK_AUDIT_SECONDS:
                self._skipped[result] = self._skipped.get(result, 0) + 1
                return
            skipped = self._skipped.pop(result, 0)
            self._last[result] = now
        if skipped:
            result = f"{result} (+{skipped} more not logged)"
        _audit_webhook(request, result)


def _audit_failed_webhook(request: Request, result: str) -> None:
    state = request.app.state
    audit = getattr(state, "failed_webhook_audit", None)
    if audit is None:
        audit = state.failed_webhook_audit = _FailedWebhookAudit()
    audit.record(request, result)


async def _read_body_capped(request: Request) -> bytes | None:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_WEBHOOK_BODY_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_WEBHOOK_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@github_webhook_router.post(WEBHOOK_PATH)
async def github_webhook(request: Request) -> Response:
    gh: GitHubIntegration = request.app.state.github
    if not gh.webhook_enabled():
        # Not audited: while it's off, the webhook is like any unknown path.
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    body = await _read_body_capped(request)
    if body is None:
        _audit_failed_webhook(request, "invalid_request:too_large")
        return JSONResponse({"detail": "Payload too large"}, status_code=413)
    if not gh.check_webhook_signature(body, request.headers.get("x-hub-signature-256")):
        _audit_failed_webhook(request, "unauthorized:bad_signature")
        return JSONResponse({"detail": "Invalid signature"}, status_code=401)
    event = (request.headers.get("x-github-event") or "")[:64]
    result = gh.handle_webhook_event(event, request.headers.get("x-github-delivery"), body)
    repos = result.get("repos") or {}
    _audit_webhook(
        request,
        f"ok:{event}:{result['result']}",
        repo_name=", ".join(sorted(repos))[:256] or None,
    )
    return JSONResponse({"ok": True, "result": result["result"]})


# ---- Admin page ----


def _redirect(flash: str | None = None, error: str | None = None) -> RedirectResponse:
    if error:
        return RedirectResponse(url=f"/github?error={quote_plus(error)}", status_code=303)
    return RedirectResponse(url=f"/github?flash={quote_plus(flash or 'Saved')}", status_code=303)


@github_admin_router.get("/github", response_class=HTMLResponse)
async def ui_github_page(
    request: Request,
    flash: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    gh: GitHubIntegration = request.app.state.github
    db = request.app.state.db
    repo_settings = store.list_repo_settings(db)
    repos: list[dict[str, Any]] = []
    for repo in db.list_repos():
        owner_repo = parse_github_repo(repo["git_url"])
        opts = repo_settings.get(int(repo["id"]), {})
        repos.append(
            {
                "id": repo["id"],
                "name": repo["name"],
                "github_repo": f"{owner_repo[0]}/{owner_repo[1]}" if owner_repo else None,
                "pr_auto_run": bool(opts.get("pr_auto_run")),
                "post_statuses": bool(opts.get("post_statuses")),
            }
        )
    return _render_template(
        request,
        "github.html",
        "github",
        gh=gh.settings_view(),
        repos=repos,
        waiting=store.list_pr_commits(db, states=("awaiting_approval",), limit=100),
        recent=store.list_pr_commits(db, limit=50),
        flash=flash,
        error=error,
    )


@github_admin_router.post("/github/settings")
async def ui_github_settings(
    request: Request,
    csrf_token: str = Form(default=""),
    read_token: str = Form(default=""),
    clear_read_token: str | None = Form(default=None),
    status_token: str = Form(default=""),
    clear_status_token: str | None = Form(default=None),
    public_base_url: str = Form(default=""),
) -> Response:
    _require_csrf(request, csrf_token)
    gh: GitHubIntegration = request.app.state.github
    try:
        gh.save_tokens_admin(
            read_token=read_token,
            clear_read_token=bool(clear_read_token),
            status_token=status_token,
            clear_status_token=bool(clear_status_token),
            public_base_url=public_base_url,
        )
    except ApiError as exc:
        return _redirect(error=exc.detail)
    return _redirect("GitHub settings saved")


@github_admin_router.post("/github/webhook-settings")
async def ui_github_webhook_settings(
    request: Request,
    csrf_token: str = Form(default=""),
    webhook_enabled: str | None = Form(default=None),
    webhook_secret: str = Form(default=""),
) -> Response:
    _require_csrf(request, csrf_token)
    gh: GitHubIntegration = request.app.state.github
    try:
        gh.save_webhook_admin(enabled=bool(webhook_enabled), secret=webhook_secret)
    except ApiError as exc:
        return _redirect(error=exc.detail)
    return _redirect("Webhook settings saved")


@github_admin_router.post("/github/repos/{repo_id}")
async def ui_github_repo_options(
    repo_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    pr_auto_run: str | None = Form(default=None),
    post_statuses: str | None = Form(default=None),
) -> Response:
    _require_csrf(request, csrf_token)
    gh: GitHubIntegration = request.app.state.github
    try:
        gh.set_repo_options_admin(
            repo_id, pr_auto_run=bool(pr_auto_run), post_statuses=bool(post_statuses)
        )
    except ApiError as exc:
        return _redirect(error=exc.detail)
    return _redirect("Repository options saved")


@github_admin_router.post("/github/commits/{commit_id}/approve")
async def ui_github_approve_commit(
    commit_id: int,
    request: Request,
    csrf_token: str = Form(default=""),
    approved_by: str = Form(default=""),
) -> Response:
    _require_csrf(request, csrf_token)
    gh: GitHubIntegration = request.app.state.github
    try:
        run = gh.approve_commit_admin(commit_id, approved_by)
    except ApiError as exc:
        return _redirect(error=exc.detail)
    return RedirectResponse(url=f"/runs/{run['id']}", status_code=303)
