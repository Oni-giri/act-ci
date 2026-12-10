"""Routes for the optional GitHub integration.

- ``POST /api/v1/github/webhook``: GitHub webhook receiver. It answers 404 until an admin turns
  the webhook on, and then only accepts requests signed with the webhook secret. It's the only
  route that doesn't need a login or bearer token, and it never returns run details.

The admin settings, per-repository options and fork approvals are in ``/admin/api/github``
(``admin_api_admin.py``), shown by the React app's GitHub page.
"""

from __future__ import annotations

import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from act_ci.github_integration import WEBHOOK_PATH, GitHubIntegration

MAX_WEBHOOK_BODY_BYTES = 5 * 1024 * 1024
WEBHOOK_ACTOR = "github-webhook"
# Anyone can send requests to the webhook, so refused ones are audited at most once a minute
# per reason, with how many more there were.
FAILED_WEBHOOK_AUDIT_SECONDS = 60.0

github_webhook_router = APIRouter(tags=["github"])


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
