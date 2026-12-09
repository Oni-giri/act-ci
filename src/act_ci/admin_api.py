"""The admin JSON API (``/admin/api``), for the admin pages' scripts.

Every route uses the admin pages' access rules (``require_admin_api``), as a router dependency so
no route can forget it. Errors are ``{"detail", "code"}``. Signed-out and refused clients get
``401``/``403`` before anything else, including validation errors and unknown URLs. Every
response is ``Cache-Control: no-store``. ``/api/v1`` errors don't change.

This module also adds frame protection to every HTML page (``SecurityHeadersMiddleware``).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from act_ci import live_logs
from act_ci.admin_auth import AdminApiError, require_admin_api
from act_ci.log_cursors import CURSOR_CHARS
from act_ci.log_reads import json_response
from act_ci.models import ApiError

ADMIN_API_PREFIX = "/admin/api"

# Codes for errors that don't set their own.
_STATUS_CODES = {
    400: "bad_request",
    401: "login_required",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "too_large",
    422: "invalid_request",
    429: "rate_limited",
    503: "unavailable",
}

MAX_ID_CHARS = 512
MAX_STEPS_PARAM_CHARS = live_logs.MAX_LOG_STEPS_PER_REQUEST * (
    2 * MAX_ID_CHARS + CURSOR_CHARS + 64
)


def is_admin_api_path(path: str) -> bool:
    return path == ADMIN_API_PREFIX or path.startswith(ADMIN_API_PREFIX + "/")


def error_response(
    status_code: int,
    detail: str,
    code: str,
    *,
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"detail": detail, "code": code, **extra},
        headers=headers,
    )


def api_error_response(exc: ApiError) -> JSONResponse:
    code = getattr(exc, "code", None) or _STATUS_CODES.get(exc.status_code, "error")
    return error_response(exc.status_code, exc.detail, code)


def _access_problem(request: Request) -> JSONResponse | None:
    """The access check's answer if it refuses this request, else ``None``."""
    try:
        require_admin_api(request)
    except ApiError as denied:
        return api_error_response(denied)
    return None


def validation_error_response(request: Request, exc: RequestValidationError) -> JSONResponse:
    """A ``422`` with the fields that failed, never the submitted values (``input``, ``ctx``).

    FastAPI can reject a request before the access dependency runs, so check access first."""
    refused = _access_problem(request)
    if refused is not None:
        return refused
    fields = [
        {
            "loc": [str(part) for part in err.get("loc", ())],
            "msg": str(err.get("msg", "")),
            "type": str(err.get("type", "")),
        }
        for err in exc.errors()
    ]
    return error_response(422, "Invalid request", "invalid_request", fields=fields)


def http_error_response(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Unknown URLs (``404``) and methods (``405``): access first, then the error as JSON."""
    refused = _access_problem(request)
    if refused is not None:
        return refused
    return error_response(
        exc.status_code,
        str(exc.detail),
        _STATUS_CODES.get(exc.status_code, "error"),
        headers=dict(exc.headers) if exc.headers else None,
    )


FRAME_HEADERS = (
    ("content-security-policy", "frame-ancestors 'none'"),
    ("x-frame-options", "DENY"),
    ("x-content-type-options", "nosniff"),
)


class SecurityHeadersMiddleware:
    """``no-store`` on every ``/admin/api`` response, and frame protection on every HTML page.

    Pure ASGI, so it sees the error responses of exception handlers, and streams pass through.
    Headers a response already sets (such as an artifact download's own CSP) are kept.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        admin_api = is_admin_api_path(scope.get("path", ""))
        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                if admin_api:
                    headers["cache-control"] = "no-store"
                if headers.get("content-type", "").lower().startswith("text/html"):
                    for name, value in FRAME_HEADERS:
                        if name not in headers:
                            headers[name] = value
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            # An unexpected error: answer /admin/api with JSON too, then let the server log it.
            if admin_api and not started:
                response = error_response(500, "Internal server error", "internal_error")
                await response(scope, receive, send_with_headers)
            raise


admin_api_router = APIRouter(
    prefix=ADMIN_API_PREFIX, tags=["admin-api"], dependencies=[Depends(require_admin_api)]
)


@admin_api_router.get("/runs/{run_id}")
def admin_run_details(run_id: str, request: Request) -> Response:
    """Polled: the run, its jobs and steps, without reading any log (sync: a worker thread)."""
    return json_response(live_logs.run_details(request.app.state.service, run_id))


@admin_api_router.get("/runs/{run_id}/report")
async def admin_run_report(run_id: str, request: Request) -> Response:
    """The failures summary and kept artifacts, fetched once: it reads every log."""
    return await request.app.state.log_reads.run(_report_response, request, run_id)


def _report_response(request: Request, run_id: str) -> Response:
    return json_response(live_logs.run_report(request.app.state.service, run_id))


def _parse_steps(raw: str) -> list[live_logs.StepRequest]:
    def invalid(detail: str) -> AdminApiError:
        return AdminApiError(422, detail, "invalid_request")

    try:
        items = json.loads(raw)
    except ValueError:
        raise invalid("steps must be a JSON list") from None
    if not isinstance(items, list) or not items:
        raise invalid("steps must be a non-empty JSON list")
    if len(items) > live_logs.MAX_LOG_STEPS_PER_REQUEST:
        raise invalid(
            f"Ask for at most {live_logs.MAX_LOG_STEPS_PER_REQUEST} steps at once"
        )
    wanted: list[live_logs.StepRequest] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict):
            raise invalid("Each step must be an object with job_id, step_id and cursor")
        job_id, step_id, cursor = item.get("job_id"), item.get("step_id"), item.get("cursor")
        if not isinstance(job_id, str) or not isinstance(step_id, str):
            raise invalid("Each step needs a job_id and a step_id")
        if not 0 < len(job_id) <= MAX_ID_CHARS or not 0 < len(step_id) <= MAX_ID_CHARS:
            raise invalid("A job_id or step_id is empty or too long")
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4 * CURSOR_CHARS):
            raise invalid("A cursor must be the string a previous response gave, or null")
        if (job_id, step_id) in seen:
            raise invalid("A step is listed twice")
        seen.add((job_id, step_id))
        wanted.append(live_logs.StepRequest(job_id, step_id, cursor))
    return wanted


@admin_api_router.get("/runs/{run_id}/logs")
async def admin_run_logs(
    run_id: str,
    request: Request,
    steps: str = Query(..., max_length=MAX_STEPS_PARAM_CHARS),
) -> Response:
    """New log text for the listed steps: ``steps`` is a JSON list of
    ``{"job_id", "step_id", "cursor"}``, with the cursor a previous response gave, or null."""
    wanted = _parse_steps(steps)
    return await request.app.state.log_reads.run(_logs_response, request, run_id, wanted)


def _logs_response(
    request: Request, run_id: str, wanted: list[live_logs.StepRequest]
) -> Response:
    # Built here, inside the log read pool: the body can hold up to MAX_LOG_RESPONSE_BYTES.
    return json_response(
        live_logs.step_logs(
            request.app.state.service, request.app.state.log_cursors, run_id, wanted
        )
    )
