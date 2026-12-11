"""``/admin/api`` uses the admin pages' access rules and answers with JSON (ACT-43), and every
HTML response (the app's pages, login, not found, not built) refuses to be shown in a frame."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import threading
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from act_ci.admin_access import REFUSED_MESSAGE
from act_ci.admin_api import (
    FRAME_HEADERS,
    MAX_STEPS_PARAM_CHARS,
    SecurityHeadersMiddleware,
    admin_api_router,
)
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.log_reads import MAX_CONCURRENT_LOG_READS
from act_ci.spa import SPA_PAGE_PATTERNS
from tests.spa_build import INDEX_MARKER

PASSWORD = "correct-horse-battery"
STEPS = json.dumps([{"job_id": "build", "step_id": "s1", "cursor": None}])


def _add_run(app: FastAPI, log: str = "output\n") -> str:
    svc = app.state.service
    if svc.db.get_repo_by_name("app") is None:
        svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    repo = svc.db.get_repo_by_name("app")
    run_id = svc.db.create_run(
        repo_id=repo["id"], repo_name="app", requested_ref="main", workflow_path=None,
        event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]
    svc.db.upsert_step_log(
        run_id, job_id="build", job_name="Build", step_id="s1", step_name="Test",
        status="running", append_text=log,
    )
    return run_id


def _requests(run_id: str) -> list[tuple[str, str]]:
    """Every /admin/api route, and some it doesn't have, as (method, URL)."""
    out = []
    for route in admin_api_router.routes:
        assert isinstance(route, APIRoute)
        url = route.path.replace("{run_id}", run_id)
        if url.endswith("/logs"):
            url += "?steps=" + STEPS
        out += [(method, url) for method in route.methods]
    return out + [
        ("GET", "/admin/api/nope"),
        ("GET", "/admin/api"),
        ("POST", f"/admin/api/runs/{run_id}"),  # 405
        ("GET", f"/admin/api/runs/{run_id}/logs"),  # 422: no steps
        ("GET", f"/admin/api/runs/{run_id}/logs?steps=" + "x" * (MAX_STEPS_PARAM_CHARS + 1)),  # 422
        # The router would redirect these to the request's Host, before any check.
        ("GET", f"/admin/api/runs/{run_id}/"),
        ("GET", f"/admin/api/runs/{run_id}/logs/?steps=" + STEPS),
        ("GET", "/admin/api/"),
    ]


def _assert_api_headers(resp: Any) -> None:
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cross-origin-resource-policy"] == "same-origin"


def _password_app(settings: Settings) -> FastAPI:
    return create_app(dataclasses.replace(settings, admin_password_env=PASSWORD))


def _login(client: TestClient) -> None:
    page = client.get("/login").text
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    resp = client.post("/login", data={"csrf_token": token, "password": PASSWORD})
    assert resp.status_code == 303


def test_every_route_is_covered() -> None:
    paths = {route.path for route in admin_api_router.routes}
    assert paths == {
        "/admin/api/session", "/admin/api/shell",
        "/admin/api/runs/{run_id}", "/admin/api/runs/{run_id}/report",
        "/admin/api/runs/{run_id}/logs", "/admin/api/runs/{run_id}/log.txt",
    }
    assert all(isinstance(r, APIRoute) and r.methods == {"GET"} for r in admin_api_router.routes)


def test_signed_out_gets_json_401_even_for_get(test_settings: Settings) -> None:
    app = _password_app(test_settings)
    run_id = _add_run(app)
    client = TestClient(app, follow_redirects=False)
    for method, url in _requests(run_id):
        resp = client.request(method, url)
        assert resp.status_code == 401, (method, url)
        assert resp.json() == {"detail": "Admin login required", "code": "login_required"}
        _assert_api_headers(resp)
        assert "www-authenticate" not in resp.headers
        assert "location" not in resp.headers
    # Pages still redirect to the login page.
    assert client.get(f"/runs/{run_id}").status_code == 303

    _login(client)
    assert client.get(f"/admin/api/runs/{run_id}").status_code == 200
    assert client.get(f"/admin/api/runs/{run_id}/logs", params={"steps": STEPS}).json()[
        "steps"
    ][0]["text"] == "output\n"
    nope = client.get("/admin/api/nope")
    assert (nope.status_code, nope.json()) == (404, {"detail": "Not Found", "code": "not_found"})
    # A change is checked (origin, CSRF) before the router looks for its method.
    assert client.post(f"/admin/api/runs/{run_id}").json()["code"] == "csrf_invalid"
    token = client.get("/admin/api/session").json()["csrf_token"]
    wrong = client.post(f"/admin/api/runs/{run_id}", headers={"X-CSRF-Token": token})
    assert wrong.status_code == 405 and wrong.json()["code"] == "method_not_allowed"
    assert wrong.headers["allow"] == "GET"
    for url in (f"/admin/api/runs/{run_id}/", "/admin/api/"):
        slash = client.get(url)
        assert (slash.status_code, slash.json()) == (
            404, {"detail": "Not Found", "code": "not_found"}
        ), url
        assert "location" not in slash.headers
        _assert_api_headers(slash)


def test_refused_clients_get_403_with_the_refusal_message(test_settings: Settings) -> None:
    app = create_app(test_settings)
    run_id = _add_run(app)
    for peer, host in (("172.18.0.2", "localhost"), ("127.0.0.1", "act-ci.example")):
        client = TestClient(app, base_url=f"http://{host}", client=(peer, 40000))
        for method, url in _requests(run_id):
            resp = client.request(method, url)
            assert resp.status_code == 403, (peer, method, url)
            assert resp.json() == {"detail": REFUSED_MESSAGE, "code": "access_refused"}
            assert "location" not in resp.headers
            _assert_api_headers(resp)
            assert "output" not in resp.text
    forwarded = TestClient(app).get(
        f"/admin/api/runs/{run_id}", headers={"X-Forwarded-For": "8.8.8.8"}
    )
    assert forwarded.status_code == 403 and forwarded.json()["code"] == "access_refused"


@pytest.mark.parametrize("valid", [True, False])
def test_bearer_tokens_are_rejected_and_recorded(client: TestClient, valid: bool) -> None:
    svc = client.app.state.service
    run_id = _add_run(client.app)
    _, token = svc.create_token(name="agent", role="operator")
    bearer = {"Authorization": f"Bearer {token if valid else 'actci_wrong'}"}
    for method, url in _requests(run_id):
        resp = client.request(method, url, headers=bearer)
        assert resp.status_code == 403, (method, url)
        assert resp.json() == {
            "detail": "Bearer tokens cannot access admin UI routes", "code": "bearer_rejected",
        }
        assert resp.headers["cache-control"] == "no-store"
    audit = svc.db.list_audit_logs(limit=100)
    rejected = [a for a in audit if a["action"].startswith("admin.rejected:")]
    if valid:
        assert len(rejected) == len(_requests(run_id))
        assert {a["result"] for a in rejected} == {"denied:admin_route_forbids_bearer"}
        assert f"admin.rejected:GET:/admin/api/runs/{run_id}" in {a["action"] for a in rejected}
    else:
        # An unknown token is recorded as unauthorized, as on the pages.
        assert len(rejected) == len(_requests(run_id))
        assert all(a["result"].startswith("unauthorized") for a in rejected)


def test_validation_errors_never_repeat_the_submitted_values(client: TestClient) -> None:
    run_id = _add_run(client.app)
    marker = "would-be-secret-" * 2000
    resp = client.get(f"/admin/api/runs/{run_id}/logs", params={"steps": marker})
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "invalid_request" and body["detail"] == "Invalid request"
    assert body["fields"] and set(body["fields"][0]) == {"loc", "msg", "type"}
    assert "would-be-secret" not in resp.text
    missing = client.get(f"/admin/api/runs/{run_id}/logs")
    assert missing.status_code == 422
    assert missing.json()["fields"][0]["loc"] == ["query", "steps"]


def test_api_v1_errors_are_unchanged(client: TestClient) -> None:
    nope = client.get("/api/v1/nope")
    assert (nope.status_code, nope.json()) == (404, {"detail": "Not Found"})
    assert "cache-control" not in nope.headers
    _, token = client.app.state.service.create_token(name="agent", role="operator")
    missing = client.get("/api/v1/runs/run_missing", headers={"Authorization": f"Bearer {token}"})
    assert missing.json() == {"detail": "Run 'run_missing' not found"}
    unauthorized = client.get("/api/v1/repos")
    assert unauthorized.json() == {"detail": "Missing Authorization bearer token"}
    assert unauthorized.headers["www-authenticate"] == "Bearer"
    bad = client.post(
        "/api/v1/runs", content="{", headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        },
    )
    assert bad.status_code == 422 and isinstance(bad.json()["detail"], list)
    assert "code" not in bad.json()


def test_successful_responses_are_no_store_too(client: TestClient) -> None:
    run_id = _add_run(client.app)
    for url in (f"/admin/api/runs/{run_id}", f"/admin/api/runs/{run_id}/report",
                f"/admin/api/runs/{run_id}/logs?steps={STEPS}"):
        resp = client.get(url)
        assert resp.status_code == 200, url
        _assert_api_headers(resp)
        assert resp.headers["content-type"] == "application/json"


def _has_frame_headers(resp: Any) -> bool:
    """The frame headers, or a stricter policy of the response's own with frame-ancestors 'none'
    (the app's index.html, the missing-build page)."""
    for name, value in FRAME_HEADERS:
        sent = resp.headers.get(name, "")
        if name == "content-security-policy":
            if value not in [d.strip() for d in sent.split(";")]:
                return False
        elif sent != value:
            return False
    return True


def test_every_html_page_refuses_frames(client: TestClient, test_settings: Settings) -> None:
    """Every HTML response left: each page URL (the app's index.html), the not-found page, the
    login page and the page that says the app isn't built."""
    run_id = _add_run(client.app)
    urls = [re.sub(r"\{[^}]+\}", "1", p) for p in SPA_PAGE_PATTERNS] + [f"/runs/{run_id}"]
    for url in urls:
        resp = client.get(url)
        assert resp.status_code == 200, url
        assert resp.headers["content-type"].startswith("text/html")
        assert INDEX_MARKER in resp.text
        assert _has_frame_headers(resp), url
    for url in ("/no-such-page", f"/runs/{run_id}/live"):
        missing = client.get(url, headers={"Accept": "text/html"})
        assert missing.status_code == 404 and INDEX_MARKER in missing.text, url
        assert _has_frame_headers(missing), url
    assert client.get("/healthz").headers["content-type"] == "application/json"

    unbuilt = TestClient(create_app(test_settings)).get("/runs")
    assert unbuilt.status_code == 503 and unbuilt.headers["content-type"].startswith("text/html")
    assert _has_frame_headers(unbuilt)

    app = _password_app(test_settings)
    signed_out = TestClient(app, follow_redirects=False)
    login = signed_out.get("/login")
    assert login.status_code == 200 and _has_frame_headers(login)
    token = re.search(r'name="csrf_token" value="([^"]+)"', login.text).group(1)
    wrong = signed_out.post("/login", data={"csrf_token": token, "password": "nope"})
    assert wrong.status_code == 401 and _has_frame_headers(wrong)


def test_frame_headers_keep_a_response_s_own_policy() -> None:
    inner = FastAPI()

    @inner.get("/own")
    def own() -> HTMLResponse:
        return HTMLResponse("x", headers={"Content-Security-Policy": "default-src 'none'; sandbox"})

    @inner.get("/plain")
    def plain() -> HTMLResponse:
        return HTMLResponse("x")

    @inner.get("/json")
    def as_json() -> JSONResponse:
        return JSONResponse({})

    inner.add_middleware(SecurityHeadersMiddleware)
    client = TestClient(inner)
    own_resp = client.get("/own")
    assert own_resp.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert own_resp.headers["x-frame-options"] == "DENY"
    assert _has_frame_headers(client.get("/plain"))
    assert "x-frame-options" not in client.get("/json").headers


def test_unexpected_errors_are_json_and_no_store(client: TestClient, monkeypatch: Any) -> None:
    run_id = _add_run(client.app)

    def boom(*_args: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(client.app.state.service.db, "list_run_step_meta", boom)
    quiet = TestClient(client.app, raise_server_exceptions=False)
    resp = quiet.get(f"/admin/api/runs/{run_id}")
    assert resp.status_code == 500
    assert resp.json() == {"detail": "Internal server error", "code": "internal_error"}
    assert resp.headers["cache-control"] == "no-store"


async def test_log_and_report_reads_use_the_shared_pool(
    app_instance: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most MAX_CONCURRENT_LOG_READS at once, shared with the other log reads."""
    run_id = _add_run(app_instance)
    db = app_instance.state.service.db
    # A failed step: the report then reads every log.
    db.upsert_step_log(
        run_id, job_id="build", job_name="Build", step_id="s1", step_name="Test",
        status="failed", append_text="",
    )
    release = threading.Event()
    started: list[str] = []
    real_get, real_list = db.get_step_log, db.list_run_steps

    def slow_get(*args: Any) -> Any:
        started.append("logs")
        release.wait(timeout=5)
        return real_get(*args)

    def slow_list(*args: Any) -> Any:
        started.append("list")
        release.wait(timeout=5)
        return real_list(*args)

    monkeypatch.setattr(db, "get_step_log", slow_get)
    monkeypatch.setattr(db, "list_run_steps", slow_list)
    transport = httpx.ASGITransport(app=app_instance)
    urls = [f"/admin/api/runs/{run_id}/logs?steps={STEPS}"] * 3 + [
        f"/admin/api/runs/{run_id}/report"
    ]
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        tasks = [asyncio.create_task(http.get(url)) for url in urls]
        try:
            async with asyncio.timeout(4):
                while len(started) < MAX_CONCURRENT_LOG_READS:
                    await asyncio.sleep(0.005)
            await asyncio.sleep(0.1)
            assert len(started) == MAX_CONCURRENT_LOG_READS
            # Run details don't read logs, so they don't wait for the pool.
            async with asyncio.timeout(2):
                assert (await http.get(f"/admin/api/runs/{run_id}")).status_code == 200
        finally:
            release.set()
        assert [r.status_code for r in await asyncio.gather(*tasks)] == [200] * len(urls)
    assert len(started) == len(urls)
