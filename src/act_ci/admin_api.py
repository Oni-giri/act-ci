"""The admin JSON API (``/admin/api``), for the admin pages' scripts.

Every request gets the admin pages' access rules (``require_admin_api``) and, for methods that
change data, the CSRF and origin checks (``require_admin_api_csrf``) in ``SecurityHeadersMiddleware``,
before the app sees it or any of its body is read; the router runs them again as dependencies, so
no route can forget them. Bodies are capped at ``MAX_BODY_BYTES`` (``413 too_large``). Errors are
``{"detail", "code"}`` (plus ``fields`` for validation errors, never with the submitted values).
Signed-out and refused clients get ``401``/``403`` before anything else, including body parsing,
validation errors and unknown URLs and methods. Every response is ``Cache-Control: no-store`` and
carries the web interface's build ID (``X-Act-CI-Build``). ``/api/v1`` errors don't change.

Validation errors (``422``) never repeat what was submitted: ``input`` and ``ctx`` are dropped,
locations keep only declared field names and list indexes (a dict key is submitted text, so it
becomes ``[hidden]``; a union's member names and tags are left out, as they'd tell the value's type), and a validator's ``ValueError``/``AssertionError`` message is replaced by a
fixed one. **Request validators must never put a submitted value in an error message**; one whose
message is known to hold none can raise ``SafeValueError`` (``admin_api_models``) to show it.

Every route declares its ``response_model`` (``admin_api_models``): the React app's types are
generated from them (``scripts/admin_api_types.py``).

This module also adds frame protection to every HTML page (``SecurityHeadersMiddleware``).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import types
from collections import abc
from typing import (
    Annotated,
    Any,
    TypeAliasType,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from act_ci import __version__, live_logs, spa
from act_ci.admin_api_models import (
    AdminError,
    AdminRunDetails,
    AdminRunReport,
    AdminSession,
    AdminShell,
    AdminStepLogs,
    SafeValueError,
    ShellCounts,
    ShellRepo,
)
from act_ci.admin_auth import (
    AdminApiError,
    csrf_session_id,
    require_admin_api,
    require_admin_api_csrf,
    set_csrf_cookie,
)
from act_ci.admin_views import shell_summary
from act_ci.log_cursors import CURSOR_CHARS
from act_ci.log_reads import json_response
from act_ci.models import ApiError
from act_ci.security import CsrfSigner

logger = logging.getLogger(__name__)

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

# The largest request body: far more than any change needs.
MAX_BODY_BYTES = 1024 * 1024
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


# A body can fail in many places at once; the first ones are enough to fix it.
MAX_FIELD_ERRORS = 50
# Pydantic messages that end with details of the submitted value: keep only the part before.
_MESSAGES_WITH_VALUE_DETAILS = frozenset({
    "complex_str_parsing", "date_from_datetime_parsing", "date_parsing",
    "datetime_from_date_parsing", "datetime_parsing", "get_attribute_error", "json_invalid",
    "time_delta_parsing", "time_parsing", "url_parsing", "url_syntax_violation", "uuid_parsing",
})
_FIXED_MESSAGES = {"union_tag_invalid": "Input tag doesn't match any of the expected tags"}
_DETAILS_START = re.compile(r"[,:] ")
# Submitted text shorter than this isn't hidden in messages: it would hide ordinary words.
MIN_HIDDEN_CHARS = 4


def _submitted_strings(value: Any, out: list[str], budget: list[int]) -> None:
    """The strings inside a submitted value (bounded), to hide from error messages."""
    if budget[0] <= 0:
        return
    budget[0] -= 1
    if isinstance(value, str):
        if len(value) >= MIN_HIDDEN_CHARS:
            out.append(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            _submitted_strings(key, out, budget)
            _submitted_strings(item, out, budget)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _submitted_strings(item, out, budget)


HIDDEN = "[hidden]"
# Where FastAPI says a value came from: the first part of every location.
_LOCATION_SOURCES = frozenset({"body", "query", "path", "header", "cookie"})
# Validator errors: their text is the validator's, which may quote the value.
_VALIDATOR_MESSAGES = {"value_error": "Value error", "assertion_error": "Assertion failed"}


_NONE = type(None)
# An unknown type: every name below it is what was submitted.
_UNKNOWN: Any = object()


def _strip(annotation: Any) -> Any:
    """The type inside ``Annotated[...]`` and ``type X = ...`` aliases."""
    while True:
        if get_origin(annotation) is Annotated:
            annotation = get_args(annotation)[0]
        elif isinstance(annotation, TypeAliasType):
            annotation = annotation.__value__
        else:
            return annotation


def _is_union(annotation: Any) -> bool:
    return get_origin(annotation) in (Union, types.UnionType)


def _field_types(annotation: Any) -> dict[str, Any] | None:
    """A model's (or dataclass's, or TypedDict's) field names and aliases, with their types."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        fields: dict[str, Any] = {}
        for name, info in annotation.model_fields.items():
            for key in (name, info.alias, info.validation_alias):
                if isinstance(key, str):
                    fields[key] = info.annotation
        return fields
    if isinstance(annotation, type) and (
        dataclasses.is_dataclass(annotation) or is_typeddict(annotation)
    ):
        try:
            return dict(get_type_hints(annotation, include_extras=True))
        except Exception:  # noqa: BLE001 - an unresolvable hint: its names stay hidden
            return {}
    return None


def _item_type(annotation: Any, index: int) -> Any:
    origin = get_origin(annotation) or annotation
    args = get_args(annotation)
    if origin is tuple and args and args[-1] is not Ellipsis:
        return args[index] if 0 <= index < len(args) else _UNKNOWN
    if isinstance(origin, type) and issubclass(origin, (list, tuple, set, frozenset, abc.Sequence,
                                                         abc.Set)):
        return args[0] if args else _UNKNOWN
    return _UNKNOWN


def _mapping_types(annotation: Any) -> tuple[Any, Any] | None:
    origin = get_origin(annotation) or annotation
    if isinstance(origin, type) and issubclass(origin, abc.Mapping):
        args = get_args(annotation)
        return (args[0], args[1]) if len(args) == 2 else (_UNKNOWN, _UNKNOWN)
    return None


def _member_for(members: list[Any], rest: tuple[Any, ...]) -> Any:
    """The union member a location continues into: the first that has the next name."""
    if not rest:
        return _UNKNOWN
    for member in members:
        fields = _field_types(_strip(member))
        if fields is not None and rest[0] in fields:
            return member
        if isinstance(rest[0], int) and _item_type(_strip(member), rest[0]) is not _UNKNOWN:
            return member
    return _UNKNOWN


def _walk(annotation: Any, parts: tuple[Any, ...], out: list[str]) -> None:
    """Follows a location through the declared type: field names and list indexes stay, a dict
    key or unknown name (submitted text) becomes ``[hidden]``, and a union's member name or tag
    (Pydantic adds one for each member it tried) is left out: it would tell the value's type or
    shape."""
    while parts:
        head, rest = parts[0], parts[1:]
        current = _strip(annotation)
        if _is_union(current):
            members = [m for m in get_args(current) if _strip(m) is not _NONE]
            if len(members) == 1:  # Optional[X]: Pydantic adds no label
                annotation = members[0]
                continue
            if isinstance(head, str):
                annotation, parts = _member_for(members, rest), rest
                continue
            annotation = _UNKNOWN
            continue
        if isinstance(head, int) and not isinstance(head, bool):
            out.append(str(head))
            annotation, parts = _item_type(current, head), rest
            continue
        fields = _field_types(current)
        if fields is not None and isinstance(head, str) and head in fields:
            out.append(head)
            annotation, parts = fields[head], rest
            continue
        out.append(HIDDEN)
        mapping = _mapping_types(current) if fields is None else None
        if mapping is not None and rest[:1] == ("[key]",):
            # A key that failed its own validation: Pydantic's fixed marker, then the key's type.
            out.append("[key]")
            annotation, parts = mapping[0], rest[1:]
        else:
            annotation, parts = (mapping[1] if mapping else _UNKNOWN), rest


@dataclasses.dataclass(frozen=True)
class RouteInputs:
    """Where a route's input comes from, by location source (``body``, ``query``…): each
    parameter's name and alias with its type. ``body`` is the body's own type when the route
    takes one body parameter that isn't embedded."""

    params: dict[str, dict[str, Any]]
    body: Any = None


_NO_INPUTS = RouteInputs(params={})
_INPUTS_ATTR = "_act_ci_route_inputs"


def route_inputs(route: Any) -> RouteInputs:
    """A route's ``RouteInputs`` (cached per route)."""
    dependant = getattr(route, "dependant", None)
    if dependant is None:
        return _NO_INPUTS
    cached = getattr(route, _INPUTS_ATTR, None)
    if isinstance(cached, RouteInputs):
        return cached
    params: dict[str, dict[str, Any]] = {
        "path": {}, "query": {}, "header": {}, "cookie": {}, "body": {}}
    body_fields: list[Any] = []
    pending = [dependant]
    while pending:
        dep = pending.pop()
        for source, found in (("path", dep.path_params), ("query", dep.query_params),
                              ("header", dep.header_params), ("cookie", dep.cookie_params),
                              ("body", dep.body_params)):
            for param in found:
                for key in (param.name, param.alias):
                    params[source][key] = param.field_info.annotation
        body_fields.extend(dep.body_params)
        pending.extend(dep.dependencies)
    body = None
    if body_fields and not getattr(route, "_embed_body_fields", True):
        body = body_fields[0].field_info.annotation
    inputs = RouteInputs(params=params, body=body)
    setattr(route, _INPUTS_ATTR, inputs)
    return inputs


def safe_loc(loc: Any, inputs: RouteInputs = _NO_INPUTS) -> list[str]:
    """A location with only the names the route declares and list indexes (``_walk``)."""
    parts = tuple(loc or ())
    if not parts:
        return []
    source = parts[0]
    if not (isinstance(source, str) and source in _LOCATION_SOURCES):
        out: list[str] = []
        _walk(_UNKNOWN, parts, out)
        return out
    out = [source]
    rest = parts[1:]
    if source == "body" and inputs.body is not None:
        _walk(inputs.body, rest, out)
        return out
    fields = inputs.params.get(source, {})
    if rest and isinstance(rest[0], str) and rest[0] in fields:
        out.append(rest[0])
        _walk(fields[rest[0]], rest[1:], out)
    else:
        _walk(_UNKNOWN, rest, out)
    return out


def _is_safe_validator_error(err: dict[str, Any]) -> bool:
    ctx = err.get("ctx")
    return isinstance(ctx, dict) and isinstance(ctx.get("error"), SafeValueError)


def safe_field_error(err: dict[str, Any], inputs: RouteInputs = _NO_INPUTS) -> dict[str, Any]:
    """One validation error without the submitted value: ``input`` and ``ctx`` are dropped, the
    location keeps only declared names and indexes (``safe_loc``), and a message that could
    repeat any of the value (a parser's details, a validator's text) loses it."""
    kind = str(err.get("type", ""))
    msg = _FIXED_MESSAGES.get(kind) or str(err.get("msg", ""))
    if kind in _VALIDATOR_MESSAGES and not _is_safe_validator_error(err):
        msg = _VALIDATOR_MESSAGES[kind]
    if kind in _MESSAGES_WITH_VALUE_DETAILS:
        msg = _DETAILS_START.split(msg, maxsplit=1)[0]
    submitted: list[str] = []
    _submitted_strings(err.get("input"), submitted, [1000])
    for text in sorted(set(submitted), key=len, reverse=True):
        if text in msg:
            msg = msg.replace(text, "[hidden]")
    return {"loc": safe_loc(err.get("loc"), inputs), "msg": msg, "type": kind}


def _csrf_problem(request: Request) -> JSONResponse | None:
    """The CSRF and origin checks' answer if they refuse this request, else ``None``."""
    try:
        require_admin_api_csrf(request)
    except ApiError as denied:
        return api_error_response(denied)
    return None


def validation_error_response(request: Request, exc: RequestValidationError) -> JSONResponse:
    """A ``422`` with the fields that failed, never the submitted values (``input``, ``ctx``).

    FastAPI can reject a body (malformed JSON) before any dependency runs, so check access, then
    for a change the origin and CSRF token, first: a client that may not send the request never
    learns how its body is wrong."""
    refused = _access_problem(request) or _csrf_problem(request)
    if refused is not None:
        return refused
    errors = exc.errors()
    inputs = route_inputs(request.scope.get("route"))
    fields = [safe_field_error(err, inputs) for err in errors[:MAX_FIELD_ERRORS]]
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
# On every /admin/api response, errors too: JSON is never sniffed as something else, and other
# sites can't embed it.
ADMIN_API_HEADERS = (
    ("cache-control", "no-store"),
    ("x-content-type-options", "nosniff"),
    ("cross-origin-resource-policy", "same-origin"),
)


def _build_id(scope: Scope) -> str | None:
    app = scope.get("app")
    if app is None:
        return None
    try:
        return spa.build_id(app)
    except Exception:  # noqa: BLE001 - a header must never break the response
        return None


TOO_LARGE_MESSAGE = f"The request is too large: {MAX_BODY_BYTES // (1024 * 1024)} MiB at most"


def _declared_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", ()):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


def _refusal(request: Request) -> JSONResponse | None:
    """Access, then for a change the origin and CSRF token: the answer if one refuses."""
    try:
        require_admin_api(request)
        require_admin_api_csrf(request)
    except ApiError as denied:
        return api_error_response(denied)
    return None


async def _admin_api_refusal(scope: Scope) -> JSONResponse | None:
    """``_refusal`` for a request whose body hasn't been read (and won't be, if it's refused)."""
    request = Request(scope)
    if "authorization" in request.headers:
        # A bearer token is recorded in the audit log: the database, off the event loop.
        return await run_in_threadpool(_refusal, request)
    return _refusal(request)


class SecurityHeadersMiddleware:
    """``no-store``, ``nosniff`` and same-origin on every ``/admin/api`` response, and frame
    protection on every HTML page.

    Pure ASGI, so it sees the error responses of exception handlers, and streams pass through.
    ``/admin/api`` responses also get ``X-Act-CI-Build`` when the server has a build.
    Headers a response already sets (such as an artifact download's own CSP) are kept.

    It also checks every ``/admin/api`` request before the app sees it: access, then for a change
    the origin and CSRF token, then the body's size (``MAX_BODY_BYTES``, from ``Content-Length``
    and again as the body arrives). A refused request's body is never read, so a client that may
    not send it can't make the server parse it (or learn how it's wrong) or hold it in memory.
    The router's dependencies run the same checks again, as a second line.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        admin_api = is_admin_api_path(get_route_path(scope))
        started = False
        too_large = False
        replaced = False

        def add_headers(message: Message) -> None:
            headers = MutableHeaders(scope=message)
            if admin_api:
                for name, value in ADMIN_API_HEADERS:
                    headers[name] = value
                # Errors too (401, 403, 404, 500): an old tab learns about an upgrade from
                # any answer, and loads the new app at its next navigation.
                build = _build_id(scope)
                if build is not None:
                    headers[spa.BUILD_HEADER] = build
            if headers.get("content-type", "").lower().startswith("text/html"):
                for name, value in FRAME_HEADERS:
                    if name not in headers:
                        headers[name] = value

        async def send_own(message: Message) -> None:
            if message["type"] == "http.response.start":
                add_headers(message)
            await send(message)

        async def send_with_headers(message: Message) -> None:
            nonlocal started, replaced
            if replaced:
                return
            if message["type"] == "http.response.start":
                started = True
                if too_large and message["status"] != 413:
                    # Whatever the app made of a cut-off body, the answer is 413.
                    replaced = True
                    await _too_large()(scope, receive, send_own)
                    return
            await send_own(message)

        if not admin_api:
            await self.app(scope, receive, send_with_headers)
            return

        refused = await _admin_api_refusal(scope)
        if refused is None and get_route_path(scope).endswith("/"):
            # No URL here ends with "/": the router would redirect it, to the request's own Host.
            refused = error_response(404, "Not Found", "not_found")
        if refused is None and (_declared_length(scope) or 0) > MAX_BODY_BYTES:
            refused = _too_large()
        if refused is not None:
            await refused(scope, receive, send_own)
            return

        received = 0
        completed = False

        async def limited_receive() -> Message:
            # Past the cap, the body ends as a client disconnect: whatever reads it stops quietly
            # (a JSON body fails to parse, a stream ends), and the answer becomes 413 below.
            nonlocal received, too_large
            if too_large:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    too_large = True
                    return {"type": "http.disconnect"}
            return message

        async def send_tracked(message: Message) -> None:
            nonlocal completed
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                completed = True
            await send_with_headers(message)

        try:
            await self.app(scope, limited_receive, send_tracked)
        except Exception:
            if not started:
                if too_large:
                    await _too_large()(scope, receive, send_own)
                    return
                # An unexpected error: answer with JSON too, then let the server log it.
                await error_response(500, "Internal server error", "internal_error")(
                    scope, receive, send_own
                )
            raise
        if too_large and not started:
            await _too_large()(scope, receive, send_own)
        elif too_large and not completed and not replaced:
            # The answer had started, so it can't become 413: end it properly.
            await send({"type": "http.response.body", "body": b"", "more_body": False})


def _too_large() -> JSONResponse:
    return error_response(413, TOO_LARGE_MESSAGE, "too_large")


def new_admin_api_router() -> APIRouter:
    """A router with ``/admin/api``'s prefix and checks. The app has one (``admin_api_router``);
    tests use another to add routes of their own."""
    return APIRouter(
        prefix=ADMIN_API_PREFIX,
        tags=["admin-api"],
        # Access first, then (for changes) origin and CSRF, all before body validation.
        dependencies=[Depends(require_admin_api), Depends(require_admin_api_csrf)],
        # In the generated types instead of FastAPI's own 422 body, which /admin/api never sends.
        responses={
            "4XX": {"model": AdminError, "description": "Refused or invalid"},
            "5XX": {"model": AdminError, "description": "Server error"},
        },
        # Short, stable operation names in the generated types: the handler's name.
        generate_unique_id_function=lambda route: route.name,
    )


admin_api_router = new_admin_api_router()


@admin_api_router.get("/session", response_model=AdminSession)
async def admin_session(request: Request, response: Response) -> AdminSession:
    """A CSRF token for changes, and what the app needs to know about the server.

    Keeps a valid CSRF cookie's value (makes a new one only when it's missing or malformed), so
    tabs that ask at the same time all get tokens that work, and sets it again either way so its
    expiry moves on: a tab that stays open keeps a working cookie."""
    signer: CsrfSigner = request.app.state.csrf
    session_id, _ = csrf_session_id(request)
    set_csrf_cookie(response, request, session_id)
    return AdminSession(
        csrf_token=signer.issue(session_id=session_id),
        password_login=getattr(request.app.state, "admin_session", None) is not None,
        version=__version__,
        build_id=spa.build_id(request.app),
    )


@admin_api_router.get("/shell", response_model=AdminShell)
def admin_shell(request: Request) -> AdminShell:
    """The sidebar's repos and counts, the same as the pages' sidebar (sync: a worker thread)."""
    shell = shell_summary(request.app.state.service.db)
    return AdminShell(
        repos=[
            ShellRepo(id=r.id, name=r.name, color=r.color, run_count=r.run_count)
            for r in shell.repos
        ],
        counts=ShellCounts(
            runs=shell.runs,
            needs_you=shell.needs_you,
            needs_you_failed=shell.needs_you_failed,
            repos=shell.repo_count,
            active_tokens=shell.active_tokens,
            blocked_requests=shell.blocked_requests,
        ),
    )


# The run routes build their JSON themselves (in the log read pool for logs): their models
# describe it for the generated types, and a test checks real responses against them.
@admin_api_router.get("/runs/{run_id}", response_model=AdminRunDetails)
def admin_run_details(run_id: str, request: Request) -> Response:
    """Polled: the run, its jobs and steps, without reading any log (sync: a worker thread)."""
    return json_response(
        live_logs.run_details(request.app.state.service, request.app.state.log_cursors, run_id)
    )


@admin_api_router.get("/runs/{run_id}/report", response_model=AdminRunReport)
async def admin_run_report(run_id: str, request: Request) -> Response:
    """The failures summary and kept artifacts, fetched once: it reads every log."""
    return await request.app.state.log_reads.run(_report_response, request, run_id)


def _report_response(request: Request, run_id: str) -> Response:
    return json_response(live_logs.run_report(request.app.state.service, run_id))


# A valid ``steps`` list nests 3 deep at most: the list, a step, a value.
MAX_STEPS_NESTING = 3
_JSON_ESCAPE = re.compile(r"\\.", re.DOTALL)
_JSON_STRING = re.compile(r'"[^"]*"')
_NOT_BRACKET = re.compile(r"[^\[\]{}]")


def _nesting_depth(raw: str) -> int:
    """How deep the brackets of a JSON text nest, outside strings (linear, no recursion)."""
    brackets = _NOT_BRACKET.sub("", _JSON_STRING.sub("", _JSON_ESCAPE.sub("", raw)))
    depth = deepest = 0
    for ch in brackets:
        if ch in "[{":
            depth += 1
            deepest = max(deepest, depth)
        else:
            depth -= 1
    return deepest


def _is_utf8(value: str) -> bool:
    """False for a string with a lone surrogate (JSON allows "\\ud800"): it can't be stored,
    looked up or sent back."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _parse_steps(raw: str) -> list[live_logs.StepRequest]:
    def invalid(detail: str) -> AdminApiError:
        return AdminApiError(422, detail, "invalid_request")

    # Deep nesting can make the JSON parser raise RecursionError (Python 3.12): refuse it first.
    if (raw.count("[") + raw.count("{") > MAX_STEPS_NESTING
            and _nesting_depth(raw) > MAX_STEPS_NESTING):
        raise invalid("steps must be a JSON list of steps")
    try:
        items = json.loads(raw)
    except (ValueError, RecursionError):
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
        if not _is_utf8(job_id) or not _is_utf8(step_id):
            raise invalid("A job_id or step_id isn't valid text")
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4 * CURSOR_CHARS):
            raise invalid("A cursor must be the string a previous response gave, or null")
        if (job_id, step_id) in seen:
            raise invalid("A step is listed twice")
        seen.add((job_id, step_id))
        wanted.append(live_logs.StepRequest(job_id, step_id, cursor))
    return wanted


def run_page_preloads(request: Request, params: abc.Mapping[str, str]) -> list[str]:
    """What Run details asks for as soon as it opens, beyond the run's details (which the build's
    preload map already lists): its report, its actions, and the logs of the steps open by
    default (spa.SpaServer.add_preload_provider, ACT-51).

    Only for a run that has ended: then its steps, their status and the report's phase no longer
    change, so the URLs are exactly the ones the app is about to ask for
    (frontend/src/lib/runs.ts loadRunPage, openSteps and fetchLogs). An active run gets none.
    """
    run_id = params.get("runId", "")
    db = request.app.state.service.db
    row = db.get_run(run_id)
    if row is None or row["status"] in live_logs.ACTIVE_RUN_STATUSES:
        return []
    jobs: dict[str, list[dict[str, Any]]] = {}
    for step in db.list_run_step_meta(run_id):
        jobs.setdefault(step["job_id"], []).append(step)
    # openSteps: failed, running and each job's last step start open; the first request asks
    # for up to MAX_LOG_STEPS_PER_REQUEST of them, in the page's order, with no cursor.
    shown = [
        {"job_id": step["job_id"], "step_id": step["step_id"], "cursor": None}
        for steps in jobs.values()
        for i, step in enumerate(steps)
        if step["status"] in ("failed", "running") or i == len(steps) - 1
    ][: live_logs.MAX_LOG_STEPS_PER_REQUEST]
    base = f"/runs/{_uri_component(run_id)}"
    out = [f"{base}/report", f"{base}/actions"]
    if shown:
        # JSON.stringify's output, then encodeURIComponent: the same bytes as the app's URL.
        steps = json.dumps(shown, separators=(",", ":"), ensure_ascii=False)
        out.append(f"{base}/logs?steps={_uri_component(steps)}")
    return out


def _uri_component(value: str) -> str:
    """JavaScript's encodeURIComponent."""
    return quote(value, safe=spa.URI_COMPONENT_SAFE)


@admin_api_router.get("/runs/{run_id}/logs", response_model=AdminStepLogs)
async def admin_run_logs(
    run_id: str,
    request: Request,
    steps: str = Query(..., max_length=MAX_STEPS_PARAM_CHARS),
) -> Response:
    """New log text for the listed steps: ``steps`` is a JSON list of
    ``{"job_id", "step_id", "cursor"}``, with the cursor a previous response gave, or null."""
    wanted = _parse_steps(steps)
    return await request.app.state.log_reads.run(_logs_response, request, run_id, wanted)


# Text, never HTML: no sniffing (on every /admin/api answer), and nothing in it can run even if
# a browser rendered it.
LOG_TEXT_HEADERS = {"content-security-policy": "default-src 'none'; sandbox"}


# Not in the generated types: the app only links to it (the schema describes JSON answers).
@admin_api_router.get(
    "/runs/{run_id}/log.txt", response_class=PlainTextResponse, include_in_schema=False
)
async def admin_run_log_text(
    run_id: str,
    request: Request,
    job_id: str | None = Query(None, max_length=MAX_STEPS_PARAM_CHARS),
    step_id: str | None = Query(None, max_length=MAX_STEPS_PARAM_CHARS),
) -> Response:
    """"Open as text" for a long log: one step's whole masked log (``job_id`` and ``step_id``),
    or without them the run's combined log, in the order the steps ran, streamed a step at a
    time. Each step is read and masked in the log read pool."""
    if (job_id is None) != (step_id is None):
        raise AdminApiError(422, "Give both job_id and step_id, or neither", "invalid_request")
    svc = request.app.state.service
    reads = request.app.state.log_reads
    if job_id is not None and step_id is not None:
        text = await reads.run(live_logs.step_log_text, svc, run_id, job_id, step_id)
        return PlainTextResponse(_encode_text(text), headers=LOG_TEXT_HEADERS)
    # Unknown run: a 404 before anything is sent.
    plan = await reads.run(live_logs.run_log_text, svc, run_id)

    async def body() -> abc.AsyncIterator[bytes]:
        first = True
        for step in plan.steps:
            try:
                piece = await reads.run(plan.piece, step)
            except Exception:  # noqa: BLE001 - the status is sent: the text must show the cut
                logger.exception("Couldn't read the log of run %s past step %s/%s",
                                 run_id, step["job_id"], step["step_id"])
                yield _encode_text(("" if first else "\n") + live_logs.LOG_CUT + "\n")
                return
            if piece:
                yield _encode_text(piece if first else "\n" + piece)
                first = False

    return StreamingResponse(
        body(), media_type=PlainTextResponse.media_type, headers=LOG_TEXT_HEADERS
    )


def _encode_text(text: str) -> bytes:
    return text.encode("utf-8", "replace")


def _logs_response(
    request: Request, run_id: str, wanted: list[live_logs.StepRequest]
) -> Response:
    # Built here, inside the log read pool: the body can hold up to MAX_LOG_RESPONSE_BYTES.
    return json_response(
        live_logs.step_logs(
            request.app.state.service, request.app.state.log_cursors, run_id, wanted
        )
    )
