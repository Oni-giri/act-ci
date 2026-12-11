"""Fixes from the security review of the admin API foundation (ACT-46): checks before any body
is read, a body size cap, error sanitising, the CSRF cookie, the runs index and route coverage."""

from __future__ import annotations

import json
import re
import resource
import sqlite3
import tracemalloc
from pathlib import Path
from typing import Any, Iterator, get_args
from urllib.parse import quote

import pytest
from fastapi import FastAPI, Request
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator
from starlette.responses import PlainTextResponse
from starlette.routing import BaseRoute, Mount, Route

from act_ci.admin_api import (
    ADMIN_API_PREFIX,
    MAX_BODY_BYTES,
    is_admin_api_path,
    new_admin_api_router,
)
from act_ci.admin_api_models import SafeValueError, StepStatus
from act_ci.admin_api_schema import admin_openapi
from act_ci.admin_auth import CSRF_HEADER, safe_next_path
from act_ci.admin_views import SIDEBAR_RUN_LIMIT
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.db import VALID_RUN_STATUSES, Database
from act_ci.security import CSRF_COOKIE_NAME, CsrfSigner
from act_ci.service import job_status
from tests.test_admin_api_foundation import (
    ORIGIN,
    PASSWORD,
    _app,
    _error,
    _post,
    _token,
    with_test_routes,
)
from tests.test_spa import BUILD_ID, make_app, write_build


# ---- The CSRF cookie ----


@pytest.mark.parametrize(
    "sid", ["0x" + "a" * 30, "-" + "a" * 31, "a_" * 16, "+" + "1" * 31, " " + "a" * 31,
            "a" * 31 + " ", "A" * 32, "a" * 31 + "\n", "a" * 33],
)
def test_only_lowercase_hex_session_ids_are_valid(sid: str) -> None:
    assert not CsrfSigner.is_valid_session_id(sid)


def test_new_session_ids_are_valid() -> None:
    assert CsrfSigner.is_valid_session_id(CsrfSigner.generate_session_id())
    assert CsrfSigner.is_valid_session_id("0123456789abcdef" * 2)


# ---- The newest runs come from an index ----


def _plan(db: Database, sql: str, params: tuple[Any, ...]) -> list[str]:
    with db.connection() as conn:
        return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]


_NEWEST = "ORDER BY created_at DESC, rowid DESC LIMIT ?"


@pytest.mark.parametrize(
    "sql,params",
    [
        # The sidebar (/admin/api/shell and the pages), and Needs you, which filters its runs.
        (f"SELECT repo_name, requested_ref, status, job_filter FROM runs {_NEWEST}",
         (SIDEBAR_RUN_LIMIT,)),
        # The runs list, all and by status.
        (f"SELECT * FROM runs {_NEWEST}", (500,)),
        (f"SELECT * FROM runs WHERE status = ? {_NEWEST}", ("failed", 500)),
    ],
)
def test_newest_runs_come_from_an_index_without_a_sort(app_instance, sql: str,
                                                        params: tuple[Any, ...]) -> None:
    plan = _plan(app_instance.state.db, sql, params)
    assert any("USING INDEX" in step for step in plan), plan
    assert not any("TEMP B-TREE" in step for step in plan), plan


def test_runs_of_one_repo_come_from_its_index(app_instance) -> None:
    plan = _plan(app_instance.state.db, f"SELECT * FROM runs WHERE repo_name = ? {_NEWEST}",
                 ("api", 500))
    assert plan[0].startswith("SEARCH runs USING INDEX idx_runs_repo_newest"), plan
    assert not any("TEMP B-TREE" in step for step in plan), plan


# The Runs list's pages: from a run (Older: before it, Newer: after it), and how many are newer.
_FILTERS = {
    "none": ([], [], "idx_runs_created"),
    "repo": (["repo_name = ?"], ["api"], "idx_runs_repo_newest"),
    "status": (["status = ?"], ["passed"], "idx_runs_status_created"),
    "repo and status": (["repo_name = ?", "status = ?"], ["api", "passed"],
                        "idx_runs_repo_status_created"),
}
_PLACE = ["2026-06-01T00:00:00.000000Z", "2026-06-01T00:00:00.000000Z", 250_000]


@pytest.mark.parametrize("name", list(_FILTERS))
def test_every_runs_page_and_its_position_come_from_an_index_without_a_sort(app_instance,
                                                                            name: str) -> None:
    clauses, params, index = _FILTERS[name]
    older = " AND ".join([*clauses, "created_at <= ? AND (created_at < ? OR rowid < ?)"])
    newer = " AND ".join([*clauses, "created_at >= ? AND (created_at > ? OR rowid > ?)"])
    queries = [
        (f"SELECT * FROM runs WHERE {older} ORDER BY created_at DESC, rowid DESC LIMIT ?",
         [*params, *_PLACE, 100]),
        (f"SELECT * FROM runs WHERE {newer} ORDER BY created_at ASC, rowid ASC LIMIT ?",
         [*params, *_PLACE, 100]),
        (f"SELECT COUNT(*) FROM runs WHERE {newer}", [*params, *_PLACE]),
    ]
    for sql, args in queries:
        plan = _plan(app_instance.state.db, sql, tuple(args))
        assert plan[0].startswith("SEARCH runs USING") and index in plan[0], (sql, plan)
        assert not any("TEMP B-TREE" in step for step in plan), (sql, plan)


@pytest.mark.parametrize(
    "sql,params",
    [
        # The Runs tabs of one repo: counted from the index alone, never the run rows.
        ("SELECT status, COUNT(*) FROM runs WHERE repo_name = ? GROUP BY status", ("api",)),
        # A repo and status page.
        (f"SELECT * FROM runs WHERE repo_name = ? AND status = ? {_NEWEST}", ("api", "passed", 100)),
    ],
)
def test_repo_counts_and_repo_status_pages_use_the_repo_status_index(app_instance, sql: str,
                                                                     params: tuple[Any, ...]) -> None:
    plan = _plan(app_instance.state.db, sql, params)
    assert plan[0].startswith("SEARCH runs USING") and "idx_runs_repo_status_created" in plan[0], plan
    assert not any("TEMP B-TREE" in step for step in plan), plan
    if "COUNT" in sql:
        assert "COVERING INDEX" in plan[0], plan


def test_existing_databases_get_the_repo_status_index(test_settings: Settings) -> None:
    create_app(test_settings)
    path = test_settings.data_dir / "act_ci.db"
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_runs_repo_status_created")
    create_app(test_settings)
    with sqlite3.connect(path) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_runs_repo_status_created" in names


def test_existing_databases_swap_the_descending_repo_index_on_every_start(test_settings: Settings) -> None:
    create_app(test_settings)
    path = test_settings.data_dir / "act_ci.db"
    # A database from before: the DESC index, not the new one.
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_runs_repo_newest")
        conn.execute("CREATE INDEX idx_runs_repo_created ON runs(repo_name, created_at DESC)")
    for _ in range(2):  # Idempotent: a second start changes nothing.
        create_app(test_settings)
        with sqlite3.connect(path) as conn:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_runs_repo_newest" in names and "idx_runs_repo_created" not in names


def test_existing_databases_get_the_newest_runs_index(test_settings: Settings) -> None:
    create_app(test_settings)
    path = test_settings.data_dir / "act_ci.db"
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_runs_created")
    create_app(test_settings)
    with sqlite3.connect(path) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_runs_created" in names


# ---- Statuses in the generated types, and no route that skips the checks ----


def _enum(schemas: dict[str, Any], model: str, field: str = "status") -> list[str]:
    return sorted(schemas[model]["properties"][field]["enum"])


def test_statuses_are_literal_unions_in_the_schema() -> None:
    schemas = admin_openapi()["components"]["schemas"]
    run_statuses = sorted(VALID_RUN_STATUSES)
    assert _enum(schemas, "AdminRun") == run_statuses
    assert _enum(schemas, "AdminStepLogs") == run_statuses
    step_statuses = ["cancelled", "failed", "passed", "running", "skipped"]
    assert _enum(schemas, "AdminRunStep") == step_statuses
    assert _enum(schemas, "AdminRunJob") == step_statuses


def test_job_statuses_are_step_statuses() -> None:
    for steps in ([], ["running"], ["failed"], ["cancelled"], ["skipped"], ["passed"]):
        assert job_status(steps) in get_args(StepStatus)


def _not_fastapi_routes(app: FastAPI) -> list[str]:
    """Routes that could answer under /admin/api without the router's checks: a plain Starlette
    ``Route``, or a ``Mount`` whose path covers /admin/api or is inside it."""
    found = []
    for ctx in iter_route_contexts(app.routes):
        route = ctx.original_route
        if isinstance(route, APIRoute) or not isinstance(route, (Route, Mount)):
            continue
        path = ctx.path or ""
        under = is_admin_api_path(path)
        covers = isinstance(route, Mount) and (path == "" or is_admin_api_path(path)
                                               or ADMIN_API_PREFIX.startswith(path + "/"))
        if under or covers:
            found.append(f"{type(route).__name__} {path or '/'}")
    return found


def test_no_admin_api_url_is_served_by_anything_but_fastapi_routes(test_settings: Settings) -> None:
    assert _not_fastapi_routes(create_app(test_settings)) == []

    def extra(route: BaseRoute) -> list[str]:
        app = create_app(test_settings)
        app.router.routes.append(route)
        return _not_fastapi_routes(app)

    page = PlainTextResponse("x")
    assert extra(Route("/admin/api/plain", lambda request: page)) == ["Route /admin/api/plain"]
    assert extra(Mount("/admin/api/files", app=page)) == ["Mount /admin/api/files"]
    assert extra(Mount("/admin", app=page)) == ["Mount /admin"]
    assert extra(Mount("", app=page)) == ["Mount /"]
    assert extra(Mount("/static", app=page)) == []
    assert extra(Route("/admin/apiary", lambda request: page)) == []


# ---- Access, origin and CSRF before any body is read, and a size cap ----


@pytest.fixture
def echo_app(test_settings: Settings) -> FastAPI:
    return _app(test_settings)


@pytest.fixture
def api(echo_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(echo_app) as c:
        yield c


CROSS_SITE = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}


def test_another_site_is_origin_rejected_whatever_its_body(api: TestClient) -> None:
    token = _token(api)
    for body in ("[" * 100_000, b'{"items": "\xff\xfe"}', "{" * 50_000 + "}" * 50_000):
        resp = api.post("/admin/api/test/echo", content=body, headers={
            **CROSS_SITE, CSRF_HEADER: token, "Content-Type": "application/json"})
        assert _error(resp) == (403, "origin_rejected"), resp.text
    assert api.app.state.test_calls == []


def test_no_token_is_csrf_invalid_whatever_the_body(api: TestClient) -> None:
    _token(api)  # the CSRF cookie, without its token
    for body in (b'{"items": "\xff\xfe"}', b"\xff" * 10, "[" * 100_000):
        resp = api.post("/admin/api/test/echo", content=body,
                        headers={"Origin": ORIGIN, "Content-Type": "application/json"})
        assert _error(resp) == (403, "csrf_invalid"), resp.text
    assert api.app.state.test_calls == []


class _Body:
    """A request body made as it's read, which counts what was read."""

    def __init__(self, total: int, chunk: int = 64 * 1024) -> None:
        self.total, self.chunk, self.read = total, chunk, 0

    def __iter__(self) -> Iterator[bytes]:
        while self.read < self.total:
            piece = b" " * min(self.chunk, self.total - self.read)
            self.read += len(piece)
            yield piece


def _rss_kib() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def test_signed_out_huge_body_is_401_without_reading_it(test_settings: Settings) -> None:
    c = TestClient(_app(test_settings, password=True), follow_redirects=False)
    body = _Body(37 * 1024 * 1024)
    rss = _rss_kib()
    tracemalloc.start()
    try:
        resp = c.post("/admin/api/test/echo", content=body, headers={
            "Content-Type": "application/json", "Content-Length": str(body.total)})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert _error(resp) == (401, "login_required")
    assert body.read == 0
    assert peak < 2 * 1024 * 1024, peak
    assert _rss_kib() - rss < 20 * 1024


def test_a_body_over_1_mib_is_413_with_the_api_headers(test_settings: Settings,
                                                        tmp_path: Path) -> None:
    app = with_test_routes(make_app(test_settings, write_build(tmp_path / "dist")))
    with TestClient(app) as c:
        token = _token(c)
        items = [{"name": "x" * 1000, "count": 1}] * 1000
        assert len(json.dumps({"items": items})) < MAX_BODY_BYTES
        ok = _post(c, token, body={"items": items})
        assert ok.status_code == 200, ok.text
        body = _Body(MAX_BODY_BYTES + 1)
        big = c.post("/admin/api/test/echo", content=body, headers={
            "Origin": ORIGIN, CSRF_HEADER: token, "Content-Type": "application/json",
            "Content-Length": str(body.total)})
        assert big.json() == {"detail": "The request is too large: 1 MiB at most",
                              "code": "too_large"}
        assert big.status_code == 413 and body.read == 0
        assert big.headers["x-act-ci-build"] == BUILD_ID
        assert big.headers["cache-control"] == "no-store"
        assert big.headers["x-content-type-options"] == "nosniff"
        assert app.state.test_calls == ["post"]


def _scope(headers: dict[str, str], method: str = "POST") -> dict[str, Any]:
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": "/admin/api/test/echo", "raw_path": b"/admin/api/test/echo",
        "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver")]
        + [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }


async def _stream(app: FastAPI, scope: dict[str, Any],
                  chunks: Iterator[bytes]) -> tuple[int, dict[str, Any], int]:
    """Sends a streamed body with no length. Returns the status, the JSON and the bytes read."""
    read = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal read
        piece = next(chunks, None)
        if piece is None:
            return {"type": "http.request", "body": b"", "more_body": False}
        read += len(piece)
        return {"type": "http.request", "body": piece, "more_body": True}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in sent[1:])
    return sent[0]["status"], json.loads(body), read


def _csrf_headers(app: FastAPI) -> dict[str, str]:
    sid = CsrfSigner.generate_session_id()
    return {"origin": ORIGIN, "content-type": "application/json",
            CSRF_HEADER: app.state.csrf.issue(session_id=sid),
            "cookie": f"{CSRF_COOKIE_NAME}={sid}"}


async def test_a_streamed_body_over_1_mib_is_413_after_reading_1_mib(echo_app: FastAPI) -> None:
    chunk = 64 * 1024
    endless = iter(lambda: b" " * chunk, None)
    status, body, read = await _stream(echo_app, _scope(_csrf_headers(echo_app)), endless)
    assert (status, body["code"]) == (413, "too_large")
    assert MAX_BODY_BYTES < read <= MAX_BODY_BYTES + chunk
    assert echo_app.state.test_calls == []


async def test_a_streamed_body_under_1_mib_reaches_the_route(echo_app: FastAPI) -> None:
    text = json.dumps({"items": [{"name": "a", "count": 1}] * 3}).encode()
    pieces = iter([text[:10], text[10:20], text[20:]])
    status, body, _ = await _stream(echo_app, _scope(_csrf_headers(echo_app)), pieces)
    assert (status, body) == (200, {"items": 3})


async def test_refused_requests_never_read_the_body(echo_app: FastAPI) -> None:
    for headers, code in (({"origin": ORIGIN}, "csrf_invalid"),
                          ({"sec-fetch-site": "cross-site"}, "origin_rejected")):
        endless = iter(lambda: b"[", None)
        status, body, read = await _stream(echo_app, _scope(headers), endless)
        assert (status, body["code"], read) == (403, code, 0)


def test_bearer_tokens_are_recorded_once(api: TestClient) -> None:
    svc = api.app.state.service
    _, token = svc.create_token(name="agent", role="operator")
    for method in ("GET", "POST"):
        resp = api.request(method, "/admin/api/shell", headers={"Authorization": f"Bearer {token}"})
        assert _error(resp) == (403, "bearer_rejected")
    results = [a["result"] for a in svc.db.list_audit_logs(limit=50)]
    assert results.count("denied:admin_route_forbids_bearer") == 2


async def test_a_route_that_swallows_the_cut_off_body_still_answers_413(
        echo_app: FastAPI) -> None:
    router = new_admin_api_router()

    @router.post("/test/careless")
    async def careless(request: Request) -> dict[str, str]:
        try:
            await request.body()
        except Exception:  # noqa: BLE001 - the careless part
            pass
        return {"ok": "yes"}

    echo_app.include_router(router)
    scope = {**_scope(_csrf_headers(echo_app)), "path": "/admin/api/test/careless",
             "raw_path": b"/admin/api/test/careless"}
    status, body, _ = await _stream(echo_app, scope, iter(lambda: b" " * 65536, None))
    assert (status, body["code"]) == (413, "too_large")


def test_a_valid_change_with_a_body_too_deep_to_parse_is_a_json_error(api: TestClient) -> None:
    resp = _post(api, _token(api), content="[" * 100_000)
    assert resp.status_code in (400, 422) and resp.json()["code"] in ("bad_request",
                                                                       "invalid_request")


def test_a_trailing_slash_change_is_checked_before_its_404(api: TestClient) -> None:
    resp = api.post("/admin/api/test/echo/", json={"items": []},
                    headers={"Sec-Fetch-Site": "cross-site"})
    assert _error(resp) == (403, "origin_rejected")
    resp = api.post("/admin/api/test/echo/", json={"items": []},
                    headers={"Origin": ORIGIN, CSRF_HEADER: _token(api)})
    assert _error(resp) == (404, "not_found")


# ---- Validation errors never repeat what was submitted ----

ENV_TEXT = "PATH=/usr/bin\nAPI_KEY=sk-live-0123456789abcdef\nDEBUG=0\n"


class _Careless(BaseModel):
    """Fields whose validators quote what they were sent, as careless code would."""

    m: dict[str, int] = {}
    rules: list[dict[str, int]] = []
    name: str = ""
    env: str = ""
    count: int = 0
    pin: str = ""
    note: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if value:
            raise ValueError(f"the name {value.strip().upper()} is taken")
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: str) -> str:
        for line in value.splitlines():
            if line.startswith("API_KEY="):
                raise ValueError(f"line {line!r} looks like a secret")
        return value

    @field_validator("count")
    @classmethod
    def _count(cls, value: int) -> int:
        assert value < 1000, f"{value} is too many"
        return value

    @field_validator("pin")
    @classmethod
    def _pin(cls, value: str) -> str:
        if value:
            raise ValueError(f"pin {value} is wrong")
        return value

    @field_validator("note")
    @classmethod
    def _note(cls, value: str) -> str:
        if len(value) > 3:
            raise SafeValueError("A note has 3 characters at most")
        return value


@pytest.fixture
def careless(echo_app: FastAPI) -> Iterator[TestClient]:
    router = new_admin_api_router()

    @router.post("/test/careless-form")
    def careless_form(body: _Careless) -> dict[str, str]:
        return {"ok": "yes"}

    echo_app.include_router(router)
    with TestClient(echo_app) as c:
        yield c


def _fields(client: TestClient, body: dict[str, Any]) -> tuple[str, dict[tuple[str, ...], dict]]:
    resp = client.post("/admin/api/test/careless-form", json=body,
                       headers={"Origin": ORIGIN, CSRF_HEADER: _token(client)})
    assert resp.status_code == 422, resp.text
    return resp.text, {tuple(f["loc"]): f for f in resp.json()["fields"]}


SECRET_KEY = "hunter2-secret-key"


@pytest.mark.parametrize(("body", "loc"), [
    ({"m": {SECRET_KEY: "x"}}, ("body", "m", "[hidden]")),
    ({"rules": [{"ok": 1}, {SECRET_KEY: "x"}]}, ("body", "rules", "1", "[hidden]")),
])
def test_dict_keys_are_hidden_in_locations(careless: TestClient, body: dict[str, Any],
                                           loc: tuple[str, ...]) -> None:
    text, fields = _fields(careless, body)
    assert SECRET_KEY not in text and "hunter2" not in text
    assert loc in fields


@pytest.mark.parametrize(("body", "loc", "leak", "msg"), [
    # A transformed value: hiding the exact submitted text wouldn't catch it.
    ({"name": "  hunter2-name \n"}, "name", "HUNTER2-NAME", "Value error"),
    # One line of a multi-line .env text: not the whole text, so not hidden by matching it.
    ({"env": ENV_TEXT}, "env", "sk-live-0123456789abcdef", "Value error"),
    # Numbers aren't strings, and short strings are too common to hide by matching.
    ({"count": 31337}, "count", "31337", "Assertion failed"),
    ({"pin": "42x"}, "pin", "42x", "Value error"),
])
def test_validator_messages_are_fixed(careless: TestClient, body: dict[str, Any], loc: str,
                                      leak: str, msg: str) -> None:
    text, fields = _fields(careless, body)
    assert leak not in text and leak.lower() not in text.lower()
    assert fields[("body", loc)]["msg"] == msg


def test_a_safe_value_error_keeps_its_message(careless: TestClient) -> None:
    _, fields = _fields(careless, {"note": "toolong"})
    assert fields[("body", "note")]["msg"] == "Value error, A note has 3 characters at most"


def test_declared_names_and_indexes_stay_in_locations(careless: TestClient) -> None:
    _, fields = _fields(careless, {"rules": [{"a": "x"}], "count": "many", "nope": 1})
    assert ("body", "rules", "0", "a") not in fields  # "a" is a key the client chose
    assert ("body", "rules", "0", "[hidden]") in fields
    assert ("body", "count") in fields


# ---- "Sign in again" returns to the page (the React app's /login?next=<path> links) ----

APP_PATHS = ["/", "/runs", "/runs?status=failed&repo=api", "/runs/run_1#job-2",
             "/repos?edit=3", "/runs/run_1/jobs/j%2F1?step=2"]


@pytest.mark.parametrize("path", APP_PATHS)
def test_the_apps_sign_in_links_return_to_the_page(test_settings: Settings, path: str) -> None:
    assert safe_next_path(path) == path
    c = TestClient(_app(test_settings, password=True), follow_redirects=False)
    page = c.get(f"/login?next={quote(path, safe='')}")
    assert page.status_code == 200
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    resp = c.post("/login", data={"csrf_token": token, "password": PASSWORD, "next": path})
    assert (resp.status_code, resp.headers["location"]) == (303, path)
    # Already signed in (another tab got there first): straight back.
    again = c.get(f"/login?next={quote(path, safe='')}")
    assert (again.status_code, again.headers["location"]) == (303, path)
