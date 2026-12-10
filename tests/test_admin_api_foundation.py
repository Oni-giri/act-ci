"""The admin API foundation (ACT-46): ``/session``, ``/shell``, the CSRF and origin checks on
changes, the error shape, the build header, and the declared response models."""

from __future__ import annotations

import asyncio
import dataclasses
import re
import time
import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator

from act_ci import __version__
from act_ci.admin_access import REFUSED_MESSAGE, parse_login_proxies
from act_ci.admin_api import (
    ADMIN_API_PREFIX,
    MAX_FIELD_ERRORS,
    admin_api_router,
    new_admin_api_router,
)
from act_ci.admin_auth import CSRF_HEADER, require_admin_api, require_admin_api_csrf
from act_ci.admin_views import SIDEBAR_RUN_LIMIT, filter_attention_runs, shell_summary
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.security import CSRF_COOKIE_NAME, CSRF_DEFAULT_TTL_SECONDS
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.test_spa import BUILD_ID, make_app, write_build

PASSWORD = "correct-horse-battery"
ORIGIN = "http://testserver"
SECRET = "hunter2-very-secret-value"
GATEWAY = "172.17.0.1"


# ---- A test-only route that changes data ----


class Item(BaseModel):
    name: str
    count: int

    @field_validator("name")
    @classmethod
    def no_bad_names(cls, value: str) -> str:
        if value.startswith("bad"):
            # Deliberately careless: a validator that repeats what it was sent.
            raise ValueError(f"the name {value} is not allowed")
        return value


class Body(BaseModel):
    items: list[Item]
    ref: uuid.UUID | None = None


class Echo(BaseModel):
    items: int


def with_test_routes(app: FastAPI) -> FastAPI:
    """Adds ``POST`` and ``DELETE /admin/api/test/echo`` with the real router's checks. Production
    never has them; the real app's changes get the same dependencies from the same factory."""
    router = new_admin_api_router()
    calls: list[str] = []

    @router.post("/test/echo", response_model=Echo)
    def echo(body: Body) -> Echo:
        calls.append("post")
        return Echo(items=len(body.items))

    @router.delete("/test/echo", response_model=Echo)
    def delete_echo() -> Echo:
        calls.append("delete")
        return Echo(items=0)

    app.include_router(router)
    app.state.test_calls = calls
    return app


def _app(settings: Settings, *, password: bool = False, proxies: str = "") -> FastAPI:
    settings = dataclasses.replace(
        settings,
        admin_password_env=PASSWORD if password else None,
        login_proxies=parse_login_proxies(proxies),
    )
    return with_test_routes(create_app(settings))


@pytest.fixture
def app(test_settings: Settings) -> FastAPI:
    return _app(test_settings)


@pytest.fixture
def api(app: FastAPI) -> TestClient:
    with TestClient(app) as c:
        yield c


def _token(client: TestClient) -> str:
    resp = client.get("/admin/api/session")
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def _post(client: TestClient, token: str | None, *, body: Any = None, content: str | None = None,
          headers: dict[str, str] | None = None) -> httpx.Response:
    sent = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
    if token is not None:
        sent[CSRF_HEADER] = token
    sent.update(headers or {})
    if content is not None:
        sent["Content-Type"] = "application/json"
        return client.post("/admin/api/test/echo", content=content, headers=sent)
    return client.post(
        "/admin/api/test/echo", json={"items": []} if body is None else body, headers=sent
    )


def _login(client: TestClient) -> None:
    page = client.get("/login").text
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    assert client.post("/login", data={"csrf_token": token, "password": PASSWORD}).status_code == 303


def _error(resp: httpx.Response) -> tuple[int, str]:
    return resp.status_code, resp.json()["code"]


# ---- /session ----


def test_session_returns_a_token_and_what_the_app_needs(api: TestClient) -> None:
    resp = api.get("/admin/api/session")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"csrf_token", "password_login", "version", "build_id"}
    assert body["password_login"] is False
    assert body["version"] == __version__
    assert body["build_id"] is None  # no build in Level 1
    assert resp.headers["cache-control"] == "no-store"
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith(f"{CSRF_COOKIE_NAME}=")
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
    assert f"Max-Age={CSRF_DEFAULT_TTL_SECONDS}" in cookie
    assert "Secure" not in cookie
    # The token works for a change.
    assert _post(api, body["csrf_token"]).status_code == 200


def _same_cookie_renewed(resp: httpx.Response, sid: str) -> bool:
    """The response sets the CSRF cookie again with the same value and a full lifetime."""
    cookie = resp.headers.get("set-cookie", "")
    return (cookie.startswith(f"{CSRF_COOKIE_NAME}={sid};")
            and f"Max-Age={CSRF_DEFAULT_TTL_SECONDS}" in cookie and "HttpOnly" in cookie)


def test_session_keeps_a_valid_cookie_so_tabs_never_invalidate_each_other(api: TestClient) -> None:
    first = api.get("/admin/api/session")
    sid = api.cookies.get(CSRF_COOKIE_NAME)
    tokens = [first.json()["csrf_token"]]
    for _ in range(3):
        again = api.get("/admin/api/session")
        # Kept, with its expiry moved on: a tab open all day keeps a working cookie.
        assert _same_cookie_renewed(again, sid)
        tokens.append(again.json()["csrf_token"])
    assert api.cookies.get(CSRF_COOKIE_NAME) == sid
    assert len(set(tokens)) == len(tokens)
    # Every token handed out still works, oldest first.
    for token in tokens:
        assert _post(api, token).status_code == 200


async def test_two_tabs_refreshing_session_at_once_both_get_working_tokens(app: FastAPI) -> None:
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        await browser.get("/admin/api/session")
        sid = browser.cookies.get(CSRF_COOKIE_NAME)
        tab_a, tab_b = await asyncio.gather(
            browser.get("/admin/api/session"), browser.get("/admin/api/session")
        )
        assert _same_cookie_renewed(tab_a, sid) and _same_cookie_renewed(tab_b, sid)
        assert browser.cookies.get(CSRF_COOKIE_NAME) == sid
        for tab in (tab_a, tab_b):
            resp = await browser.post(
                "/admin/api/test/echo", json={"items": []},
                headers={"Origin": ORIGIN, CSRF_HEADER: tab.json()["csrf_token"]},
            )
            assert resp.status_code == 200, resp.text


def test_session_replaces_a_malformed_cookie(api: TestClient) -> None:
    resp = api.get("/admin/api/session", headers={"Cookie": f"{CSRF_COOKIE_NAME}=not-a-session-id"})
    assert re.match(f"{CSRF_COOKIE_NAME}=[0-9a-f]{{32}};", resp.headers["set-cookie"])
    assert _post(api, resp.json()["csrf_token"]).status_code == 200


def test_session_cookie_is_secure_behind_https(test_settings: Settings) -> None:
    app = _app(test_settings, password=True)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        _login(c)
        c.cookies.delete(CSRF_COOKIE_NAME)
        resp = c.get("/admin/api/session")
        assert resp.status_code == 200
        assert "Secure" in resp.headers["set-cookie"]
        assert resp.json()["password_login"] is True


def test_session_reports_the_build(test_settings: Settings, tmp_path) -> None:
    app = make_app(test_settings, write_build(tmp_path / "dist"))
    with TestClient(app) as c:
        resp = c.get("/admin/api/session")
        assert resp.json()["build_id"] == BUILD_ID
        assert resp.headers["x-act-ci-build"] == BUILD_ID


# ---- Who may use the API (rule 2), on /session, /shell and a change ----


def test_signed_out_gets_401_before_anything_else(test_settings: Settings) -> None:
    app = _app(test_settings, password=True)
    c = TestClient(app, follow_redirects=False)
    for method, url in (("GET", "/admin/api/session"), ("GET", "/admin/api/shell")):
        resp = c.request(method, url)
        assert _error(resp) == (401, "login_required")
        assert "set-cookie" not in resp.headers  # no CSRF cookie or token before login
    # A change with a bad body from another site: still 401 first.
    bad = c.post("/admin/api/test/echo", content="{", headers={
        "Content-Type": "application/json", "Origin": "https://evil.example",
        "Sec-Fetch-Site": "cross-site",
    })
    assert _error(bad) == (401, "login_required")
    assert app.state.test_calls == []
    _login(c)
    token = _token(c)
    assert c.get("/admin/api/shell").status_code == 200
    assert _post(c, token).status_code == 200


@pytest.mark.parametrize(
    "peer,host,headers",
    [
        ("172.18.0.2", "localhost", {}),  # a job's container
        ("127.0.0.1", "act-ci.example", {}),  # a non-local Host (DNS rebinding)
        ("127.0.0.1", "localhost", {"X-Forwarded-For": "8.8.8.8"}),  # passed on by a proxy
        ("127.0.0.1", "localhost", {"Forwarded": "for=8.8.8.8"}),
        ("127.0.0.1", "localhost", {"Via": "1.1 proxy"}),
    ],
)
def test_refused_without_a_password(test_settings: Settings, peer: str, host: str,
                                    headers: dict[str, str]) -> None:
    app = _app(test_settings)
    c = TestClient(app, base_url=f"http://{host}", client=(peer, 40000))
    for method, url in (("GET", "/admin/api/session"), ("GET", "/admin/api/shell"),
                        ("POST", "/admin/api/test/echo")):
        resp = c.request(method, url, headers=headers, content="{")
        assert resp.status_code == 403, (method, url)
        assert resp.json() == {"detail": REFUSED_MESSAGE, "code": "access_refused"}
        assert "set-cookie" not in resp.headers
    assert app.state.test_calls == []


def test_this_computer_and_login_proxies_are_allowed(test_settings: Settings) -> None:
    for peer in ("127.0.0.1", "::1"):
        c = TestClient(_app(test_settings), base_url="http://localhost:8755", client=(peer, 1))
        assert c.get("/admin/api/shell").status_code == 200
    # Umbrel's login proxy: its own address, forwarding headers and its own Host.
    app = _app(test_settings, proxies="10.9.0.0/24")
    proxied = {"X-Forwarded-For": "192.168.1.20", "X-Forwarded-Host": "umbrel.local:8755",
               "X-Forwarded-Proto": "http"}
    c = TestClient(app, base_url="http://act-ci_web_1:8755", client=("10.9.0.7", 1), headers=proxied)
    token = c.get("/admin/api/session").json()["csrf_token"]
    assert c.get("/admin/api/shell").status_code == 200
    ok = c.post("/admin/api/test/echo", json={"items": []}, headers={
        "Origin": "http://umbrel.local:8755", CSRF_HEADER: token})
    assert ok.status_code == 200, ok.text
    other = c.post("/admin/api/test/echo", json={"items": []}, headers={
        "Origin": "http://act-ci_web_1:8755", CSRF_HEADER: token})
    assert _error(other) == (403, "origin_rejected")
    # The same headers from anywhere else are refused.
    outsider = TestClient(app, base_url="http://act-ci_web_1:8755", client=("10.9.1.7", 1),
                          headers=proxied)
    assert _error(outsider.get("/admin/api/session")) == (403, "access_refused")


def test_bearer_tokens_are_rejected_on_session_shell_and_changes(api: TestClient) -> None:
    _, token = api.app.state.service.create_token(name="agent", role="operator")
    for method, url in (("GET", "/admin/api/session"), ("GET", "/admin/api/shell"),
                        ("POST", "/admin/api/test/echo")):
        resp = api.request(method, url, headers={"Authorization": f"Bearer {token}"})
        assert _error(resp) == (403, "bearer_rejected"), url
    assert api.app.state.test_calls == []


# ---- CSRF and origin checks on changes ----


def test_changes_need_a_valid_csrf_token(api: TestClient, app: FastAPI) -> None:
    assert _error(_post(api, None)) == (403, "csrf_invalid")  # no cookie, no token
    token = _token(api)
    assert _error(_post(api, None)) == (403, "csrf_invalid")
    assert _error(_post(api, "")) == (403, "csrf_invalid")
    assert _error(_post(api, token[:-1] + ("0" if token[-1] != "0" else "1"))) == (
        403, "csrf_invalid")
    # A token from a form field isn't enough: /admin/api reads the header only.
    resp = api.post("/admin/api/test/echo", data={"csrf_token": token},
                    headers={"Origin": ORIGIN})
    assert _error(resp) == (403, "csrf_invalid")
    # A token for another CSRF cookie.
    other = app.state.csrf.issue(session_id="f" * 32)
    assert _error(_post(api, other)) == (403, "csrf_invalid")
    # No cookie.
    sid = api.cookies.get(CSRF_COOKIE_NAME)
    api.cookies.delete(CSRF_COOKIE_NAME)
    assert _error(_post(api, token)) == (403, "csrf_invalid")
    api.cookies.set(CSRF_COOKIE_NAME, sid)
    assert app.state.test_calls == []
    assert _post(api, token).json() == {"items": 0}
    delete = api.delete("/admin/api/test/echo", headers={CSRF_HEADER: token, "Origin": ORIGIN})
    assert delete.status_code == 200
    assert _error(api.delete("/admin/api/test/echo")) == (403, "csrf_invalid")
    assert app.state.test_calls == ["post", "delete"]


def test_expired_token_is_csrf_invalid_and_one_new_token_fixes_it(api: TestClient,
                                                                  app: FastAPI) -> None:
    _token(api)
    sid = api.cookies.get(CSRF_COOKIE_NAME)
    old = app.state.csrf.issue(session_id=sid, now=int(time.time()) - CSRF_DEFAULT_TTL_SECONDS - 5)
    first = _post(api, old)
    assert _error(first) == (403, "csrf_invalid")
    assert app.state.test_calls == []  # rejected before doing anything, so a retry is safe
    # What the app does: ask /session again, then retry once.
    fresh = _token(api)
    assert api.cookies.get(CSRF_COOKIE_NAME) == sid
    assert _post(api, fresh).status_code == 200
    assert app.state.test_calls == ["post"]


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "https://evil.example", "Sec-Fetch-Site": ""},
        {"Origin": "http://testserver.evil.example", "Sec-Fetch-Site": ""},
        {"Origin": "null", "Sec-Fetch-Site": ""},  # null without a same-origin sign
        {"Origin": "null", "Sec-Fetch-Site": "", "Referer": "https://evil.example/x"},
        {"Referer": "https://evil.example/page", "Origin": "", "Sec-Fetch-Site": ""},
    ],
)
def test_other_sites_get_origin_rejected_before_csrf_and_validation(
    api: TestClient, app: FastAPI, headers: dict[str, str]
) -> None:
    token = _token(api)
    sent = {k: v for k, v in headers.items()}
    good = _post(api, token, headers=sent)
    assert _error(good) == (403, "origin_rejected"), good.text
    # A malformed body or a body that fails validation: origin_rejected, never 422.
    for kwargs in ({"content": "{"}, {"body": {"items": "nope"}}, {"content": "[" * 5000}):
        resp = _post(api, token, headers=sent, **kwargs)
        assert _error(resp) == (403, "origin_rejected"), (kwargs, resp.text[:200])
        assert "fields" not in resp.json()
    # Without a token too.
    assert _error(_post(api, None, headers=sent, content="{")) == (403, "origin_rejected")
    assert app.state.test_calls == []


def test_bad_body_without_a_token_is_csrf_invalid_not_422(api: TestClient) -> None:
    _token(api)
    for kwargs in ({"content": "{"}, {"body": {"items": [{"name": SECRET}]}}):
        resp = _post(api, None, **kwargs)
        assert _error(resp) == (403, "csrf_invalid")
        assert SECRET not in resp.text


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "null", "Sec-Fetch-Site": "same-origin"},  # Safari (PR #18)
        {"Origin": "null", "Sec-Fetch-Site": "", "Referer": "http://testserver/runs"},
        {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"},
        {"Origin": "", "Sec-Fetch-Site": "none"},
        {"Origin": "", "Sec-Fetch-Site": ""},  # old browsers: the token still protects it
    ],
)
def test_same_origin_requests_pass(api: TestClient, headers: dict[str, str]) -> None:
    token = _token(api)
    sent = {k: v for k, v in headers.items() if v != ""}
    resp = api.post("/admin/api/test/echo", json={"items": [{"name": "a", "count": 1}]},
                    headers={CSRF_HEADER: token, **sent})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"items": 1}


def test_every_admin_api_route_has_the_access_and_csrf_checks(app_instance: FastAPI) -> None:
    routes = _admin_api_routes(app_instance)
    assert routes
    for route in routes:
        calls = [d.call for d in route.dependant.dependencies]
        assert calls[:2] == [require_admin_api, require_admin_api_csrf], route.path


def test_gets_never_need_a_token(api: TestClient) -> None:
    for url in ("/admin/api/session", "/admin/api/shell"):
        assert api.get(url, headers={"Origin": ORIGIN}).status_code == 200


# ---- Errors ----


def test_validation_errors_are_fields_without_any_submitted_value(api: TestClient) -> None:
    token = _token(api)
    body = {
        "items": [
            {"name": SECRET, "count": f"{SECRET}-count"},  # count isn't a number
            {"name": f"bad-{SECRET}", "count": 1},  # the validator repeats the name
            {"count": 2, SECRET: 1},
        ],
        "ref": f"{SECRET}-not-a-uuid",
    }
    resp = _post(api, token, body=body)
    assert resp.status_code == 422
    data = resp.json()
    assert set(data) == {"detail", "code", "fields"}
    assert data["code"] == "invalid_request"
    assert "hunter2" not in resp.text
    for field in data["fields"]:
        assert set(field) == {"loc", "msg", "type"}
        assert all(isinstance(part, str) for part in field["loc"])
    locs = {tuple(f["loc"]): f for f in data["fields"]}
    assert ("body", "items", "0", "count") in locs
    assert locs[("body", "items", "1", "name")]["msg"] == "Value error"
    assert locs[("body", "items", "2", "name")]["type"] == "missing"
    assert locs[("body", "ref")]["msg"] == "Input should be a valid UUID"


def test_malformed_json_is_422_without_the_body(api: TestClient) -> None:
    token = _token(api)
    resp = _post(api, token, content='{"items": "' + SECRET)
    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_request"
    assert "hunter2" not in resp.text
    assert api.app.state.test_calls == []


def test_validation_errors_are_capped(api: TestClient) -> None:
    token = _token(api)
    resp = _post(api, token, body={"items": [{"name": 1, "count": "x"}] * 200})
    assert resp.status_code == 422
    assert len(resp.json()["fields"]) == MAX_FIELD_ERRORS


def test_api_v1_validation_errors_keep_their_format(api: TestClient) -> None:
    _, token = api.app.state.service.create_token(name="agent", role="operator")
    resp = api.post("/api/v1/runs", json={"repo": 5},
                    headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 422
    body = resp.json()
    assert set(body) == {"detail"} and isinstance(body["detail"], list)
    assert "input" in body["detail"][0]  # FastAPI's own format, unchanged on /api/v1


# ---- X-Act-CI-Build ----


def test_every_admin_api_response_carries_the_build_id(test_settings: Settings, tmp_path) -> None:
    dist = write_build(tmp_path / "dist")
    settings = dataclasses.replace(test_settings, admin_password_env=PASSWORD)
    app = with_test_routes(make_app(settings, dist))
    c = TestClient(app, follow_redirects=False, raise_server_exceptions=False)

    def check(resp: httpx.Response, status: int) -> None:
        assert resp.status_code == status, (resp.request.url, resp.text[:200])
        assert resp.headers["x-act-ci-build"] == BUILD_ID, resp.request.url

    check(c.get("/admin/api/shell"), 401)
    check(c.get("/admin/api/nope"), 401)
    check(c.get("/admin/api/shell", headers={"Authorization": "Bearer x"}), 403)
    _login(c)
    token = _token(c)
    check(c.get("/admin/api/session"), 200)
    check(c.get("/admin/api/shell"), 200)
    check(c.get("/admin/api/nope"), 404)
    check(c.get("/admin/api/shell/"), 404)
    # A change is checked (origin, CSRF) before the router looks for its method.
    check(c.put("/admin/api/shell"), 403)
    check(c.put("/admin/api/shell", headers={"Origin": ORIGIN, CSRF_HEADER: token}), 405)
    check(_post(c, token, content="{"), 422)
    check(_post(c, None), 403)
    check(_post(c, token, headers={"Sec-Fetch-Site": "cross-site"}), 403)
    check(_post(c, token), 200)
    check(c.get("/admin/api/runs/run_missing"), 404)
    # Pages don't get it (index.html has its own <meta>), nor /api/v1.
    assert "x-act-ci-build" not in c.get("/runs").headers
    assert "x-act-ci-build" not in c.get("/api/v1/repos").headers
    # A new build is noticed without a restart.
    write_build(dist, build="feedfacefeedface")
    check_new = c.get("/admin/api/shell")
    assert check_new.headers["x-act-ci-build"] == "feedfacefeedface"


def test_unexpected_errors_carry_the_build_id(test_settings: Settings, tmp_path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(test_settings, write_build(tmp_path / "dist"))

    def boom(*_args: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr("act_ci.admin_api.shell_summary", boom)
    resp = TestClient(app, raise_server_exceptions=False).get("/admin/api/shell")
    assert resp.status_code == 500
    assert resp.json() == {"detail": "Internal server error", "code": "internal_error"}
    assert resp.headers["x-act-ci-build"] == BUILD_ID


def test_no_build_header_without_a_build(api: TestClient) -> None:
    assert "x-act-ci-build" not in api.get("/admin/api/shell").headers


# ---- /shell: the same numbers as the pages' sidebar ----


def _old_sidebar(svc) -> dict[str, Any]:
    """The pages' sidebar calculation before ACT-46, kept here as the reference."""
    all_runs = svc.db.list_runs(limit=500)
    counts: dict[str, int] = {}
    for r in all_runs:
        counts[r["repo_name"]] = counts.get(r["repo_name"], 0) + 1
    att = filter_attention_runs(all_runs)
    palette = ("var(--project-sky)", "var(--project-pink)", "var(--project-amber)")
    return {
        "repos": [
            {"id": repo["id"], "name": repo["name"], "color": palette[i % 3],
             "run_count": counts.get(repo["name"], 0)}
            for i, repo in enumerate(svc.db.list_repos())
        ],
        "runs": len(all_runs),
        "needs_you": len(att),
        "needs_you_failed": any(r["status"] in ("failed", "timed_out") for r in att),
        "repos_count": len(svc.db.list_repos()),
        "tokens": sum(1 for t in svc.db.list_tokens() if not t["revoked_at"]),
        "blocked": sum(1 for a in svc.db.list_audit_logs(limit=200)
                       if a["result"].startswith(("denied", "unauthorized"))),
    }


def _jinja_sidebar(html: str) -> dict[str, Any]:
    """The numbers the pages' sidebar shows."""
    nav = html.split('<nav class="om-sidebar"', 1)[1].split("</nav>", 1)[0]

    def count_after(label: str) -> int:
        m = re.search(re.escape(label) + r'\s*<span class="om-count">(\d+)</span>', nav)
        assert m, label
        return int(m.group(1))

    needs = re.search(r'om-count-danger">(\d+)<span class="om-sr"> runs needing you', nav)
    blocked = re.search(r'om-count-danger">(\d+)<span class="om-sr"> blocked requests', nav)
    repos = re.findall(
        r'<span class="om-proj" style="--p:var\(--project-(\w+)\)">([^<]+)</span>\s*'
        r'<span class="om-count">(\d+)</span>', nav)
    return {
        "runs": count_after("Runs"),
        "needs_you": int(needs.group(1)) if needs else 0,
        "repos_count": count_after("Repositories"),
        "tokens": count_after("API tokens"),
        "blocked": int(blocked.group(1)) if blocked else 0,
        "repos": [(name, color, int(n)) for color, name, n in repos],
    }


def _json_sidebar(shell: dict[str, Any]) -> dict[str, Any]:
    c = shell["counts"]
    return {
        "runs": c["runs"],
        "needs_you": c["needs_you"] if c["needs_you_failed"] else 0,
        "repos_count": c["repos"],
        "tokens": c["active_tokens"],
        "blocked": c["blocked_requests"],
        "repos": [(r["name"], r["color"], r["run_count"]) for r in shell["repos"]],
    }


def _add_runs(app: FastAPI, n: int, *, repo: str, status: str, ref: str = "main",
              job_filter: str | None = None) -> None:
    db = app.state.db
    row = db.get_repo_by_name(repo)
    for _ in range(n):
        run_id = db.create_run(
            repo_id=row["id"], repo_name=repo, requested_ref=ref, workflow_path=None,
            event_name=None, is_private=False, has_overlay=False,
            has_replacement_workflow=False, encrypted_payload="", callback_url=None,
            triggered_by="admin-ui",
        )["id"]
        with db.connection(write=True) as conn:
            conn.execute("UPDATE runs SET status = ?, job_filter = ? WHERE id = ?",
                         (status, job_filter, run_id))


def _check_sidebars_match(c: TestClient) -> dict[str, Any]:
    app = c.app
    shell = c.get("/admin/api/shell").json()
    jinja = _jinja_sidebar(c.get("/runs").text)
    assert _json_sidebar(shell) == jinja
    old = _old_sidebar(app.state.service)
    summary = shell_summary(app.state.db)
    assert [dataclasses.asdict(r) | {"color": f"var(--project-{r.color})"} for r in summary.repos] \
        == old["repos"]
    assert (summary.runs, summary.needs_you, summary.needs_you_failed, summary.repo_count,
            summary.active_tokens, summary.blocked_requests) == (
        old["runs"], old["needs_you"], old["needs_you_failed"], old["repos_count"],
        old["tokens"], old["blocked"])
    return shell


def test_shell_matches_the_pages_sidebar_on_bench_data(test_settings: Settings) -> None:
    from scripts.ui_bench import seed

    app = _app(test_settings)
    seed.seed(app)
    svc = app.state.service
    # Revoked tokens, blocked requests, partial passes and a cleared failure on top.
    _, revoked = svc.create_token(name="old", role="viewer")
    svc.db.revoke_token(svc.db.list_tokens()[0]["id"])
    for result in ("denied:admin_route_forbids_bearer", "unauthorized", "ok", "Denied"):
        svc.db.append_audit(source="api", token_id=None, token_name="x", role=None,
                            action="test", result=result)
    _add_runs(app, 2, repo="billing", status="failed", ref="fix")
    _add_runs(app, 1, repo="billing", status="passed", ref="other", job_filter='["e2e"]')
    with TestClient(app) as c:
        shell = _check_sidebars_match(c)
    assert shell["counts"]["runs"] > 200 and len(shell["repos"]) == 8
    assert shell["counts"]["needs_you"] > 0 and shell["counts"]["blocked_requests"] > 0
    assert [r["color"] for r in shell["repos"][:4]] == ["sky", "pink", "amber", "sky"]


def test_shell_counts_only_the_newest_500_runs(test_settings: Settings) -> None:
    app = _app(test_settings)
    svc = app.state.service
    for name in ("alpha", "beta"):
        svc.create_repo_admin(name=name, git_url=f"https://github.com/example/{name}.git")
    _add_runs(app, 30, repo="alpha", status="failed")
    _add_runs(app, SIDEBAR_RUN_LIMIT - 10, repo="beta", status="passed", ref="dev")
    with TestClient(app) as c:
        shell = _check_sidebars_match(c)
        counts = shell["counts"]
        assert counts["runs"] == SIDEBAR_RUN_LIMIT
        assert [r["run_count"] for r in shell["repos"]] == [10, SIDEBAR_RUN_LIMIT - 10]
        # A pass on another branch of beta doesn't clear alpha's failure.
        assert counts["needs_you"] == 1 and counts["needs_you_failed"] is True
        _add_runs(app, 1, repo="alpha", status="passed", job_filter='["lint"]')
        assert c.get("/admin/api/shell").json()["counts"]["needs_you"] == 1  # partial pass
        _add_runs(app, 1, repo="alpha", status="passed")
        assert c.get("/admin/api/shell").json()["counts"]["needs_you"] == 0
        _check_sidebars_match(c)


def test_shell_on_an_empty_server(api: TestClient) -> None:
    assert api.get("/admin/api/shell").json() == {
        "repos": [],
        "counts": {"runs": 0, "needs_you": 0, "needs_you_failed": False, "repos": 0,
                   "active_tokens": 0, "blocked_requests": 0},
    }
    _check_sidebars_match(api)


def test_session_and_shell_read_no_logs(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = api.app.state.service
    svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    _add_runs(api.app, 3, repo="app", status="failed")
    db = api.app.state.db

    def no_logs(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("read a log")

    for name in ("get_step_log", "list_run_steps", "list_run_step_meta", "get_run_logs"):
        if hasattr(db, name):
            monkeypatch.setattr(db, name, no_logs)
    queries: list[str] = []
    real_connect = db._connect

    def counting_connect():
        conn = real_connect()
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(db, "_connect", counting_connect)
    assert api.get("/admin/api/session").status_code == 200
    assert queries == []  # no database at all
    assert api.get("/admin/api/shell").status_code == 200
    selects = [q for q in queries if q.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 4, selects  # repos, runs, tokens, audit: no N+1
    assert not any("step" in q.lower() or "chunk" in q.lower() for q in queries)


# ---- Response models (for the generated types) ----


def _admin_api_routes(app: FastAPI) -> list[APIRoute]:
    from fastapi.routing import iter_route_contexts

    found = []
    for ctx in iter_route_contexts(app.routes):
        route = getattr(ctx, "route", None) or getattr(ctx, "original_route", None)
        if isinstance(route, APIRoute) and (route.path == ADMIN_API_PREFIX
                                            or route.path.startswith(ADMIN_API_PREFIX + "/")):
            found.append(route)
    return found


def test_every_admin_api_route_declares_its_response_model(app_instance: FastAPI) -> None:
    routes = _admin_api_routes(app_instance)
    from act_ci import admin_api_repos
    from act_ci.admin_api_admin import admin_pages_router

    assert {r.path for r in routes} == {
        r.path for r in [*admin_api_router.routes, *admin_pages_router.routes, *admin_api_repos.router.routes]
    }
    for route in routes:
        # Every /admin/api route comes from new_admin_api_router(), with its checks (pages'
        # modules have routers of their own, ACT-47 to ACT-49).
        checks = {d.call for d in route.dependant.dependencies}
        assert {require_admin_api, require_admin_api_csrf} <= checks, route.path
    for route in routes:
        # A JSON route declares its model; a non-JSON route would declare its response class.
        assert route.response_model is not None or route.response_class.media_type not in (
            None, "application/json"), f"{route.path} needs response_model="


def test_run_routes_answer_what_their_models_declare(api: TestClient) -> None:
    from act_ci.admin_api_models import AdminRunDetails, AdminRunReport, AdminStepLogs
    from tests.test_admin_api import STEPS, _add_run

    run_id = _add_run(api.app)
    api.app.state.db.upsert_step_log(
        run_id, job_id="build", job_name="Build", step_id="s2", step_name="Fail",
        status="failed", append_text="FAILED tests/test_x.py::test_y - assert 1 == 2\n",
    )
    for url, model in (
        (f"/admin/api/runs/{run_id}", AdminRunDetails),
        (f"/admin/api/runs/{run_id}/report", AdminRunReport),
        (f"/admin/api/runs/{run_id}/logs?steps={STEPS}", AdminStepLogs),
    ):
        body = api.get(url).json()
        assert model.model_validate(body).model_dump(mode="json") == body, url
    report = api.get(f"/admin/api/runs/{run_id}/report").json()
    assert report["failures"] is not None
