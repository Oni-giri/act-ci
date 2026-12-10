"""Without a password, jobs and other computers can't open any admin page, form or /admin/api
request."""

from __future__ import annotations

import dataclasses
import http.client
import ipaddress
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from act_ci import admin_access, cli
from act_ci.admin_access import (
    FORWARDING_HEADERS,
    REFUSED_MESSAGE,
    default_gateways,
    parse_login_proxies,
)
from act_ci.admin_api_routers import ADMIN_API_ROUTERS
from act_ci.admin_auth import CSRF_HEADER
from act_ci.app import create_app
from act_ci.backup_routes import backup_router
from act_ci.config import Settings, load_settings
from act_ci.spa import SPA_PAGE_PATTERNS
from act_ci.ui_routes import ui_router
from tests.spa_build import INDEX_MARKER, serve_fake_build

GATEWAY, SIDECAR, LAN = "172.18.0.1", "172.18.0.2", "192.168.1.20"
OPEN_PATHS = ("/healthz", "/ui-assets/")
ROUTE_HEADER = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
)


def _route(destination: str, gateway: str, flags: str, mask: str) -> str:
    return f"eth0\t{destination}\t{gateway}\t{flags}\t0\t0\t0\t{mask}\t0\t0\t0\n"


@pytest.fixture(autouse=True)
def network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use the real rules, and a container whose default gateway is 172.18.0.1."""
    monkeypatch.setattr(admin_access, "LOCAL_HOST_NAMES", frozenset({"localhost"}))
    routes = tmp_path / "route"
    routes.write_text(
        ROUTE_HEADER
        + _route("00000000", "010012AC", "0003", "00000000")
        + _route("000012AC", "00000000", "0001", "0000FFFF")
    )
    monkeypatch.setattr(admin_access, "ROUTE_FILE", routes)
    return routes


def _app(settings: Settings) -> FastAPI:
    """The app, serving a fake React build so its page URLs return index.html."""
    app = create_app(settings)
    serve_fake_build(app, settings.data_dir.parent / "spa-build")
    return app


def _client(app: FastAPI, peer: str, host: str = "localhost:8755") -> TestClient:
    return TestClient(
        app, base_url=f"http://{host}", client=(peer, 40000), follow_redirects=False
    )


def _status(
    settings: Settings,
    peer: str,
    headers: dict[str, str] | None = None,
    *,
    proxies: str = "",
    host: str = "localhost:8755",
) -> int:
    """The status of a page (``/tokens``) and of ``/admin/api/session``: always the same."""
    settings = dataclasses.replace(settings, login_proxies=parse_login_proxies(proxies))
    client = _client(_app(settings), peer, host)
    page = client.get("/tokens", headers=headers)
    api = client.get("/admin/api/session", headers=headers)
    assert page.status_code == api.status_code, (page.status_code, api.status_code)
    if page.status_code == 200:
        assert INDEX_MARKER in page.text and "csrf_token" in api.json()
    else:
        assert page.json() == {"detail": REFUSED_MESSAGE}
        assert api.json() == {"detail": REFUSED_MESSAGE, "code": "access_refused"}
    return page.status_code


@pytest.mark.parametrize("peer", ["127.0.0.1", "127.5.5.5", "::1", "::ffff:127.0.0.1", GATEWAY])
def test_direct_connections_from_this_computer_are_allowed(
    test_settings: Settings, peer: str
) -> None:
    assert _status(test_settings, peer) == 200


@pytest.mark.parametrize(
    "peer",
    [SIDECAR, "172.18.0.3", LAN, "8.8.8.8", "0.0.0.0", "::", "fe80::1%eth0", "::ffff:172.18.0.2",
     "testclient", "", "127.0.0.1.example.com"],
)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"},
        {"X-Forwarded-Host": "localhost:8755", "Forwarded": "for=127.0.0.1"},
    ],
)
def test_jobs_and_other_computers_are_refused_whatever_headers_they_send(
    test_settings: Settings, peer: str, headers: dict[str, str]
) -> None:
    for proxies in ("", GATEWAY, "gateway,10.9.0.0/24"):
        assert _status(test_settings, peer, headers, proxies=proxies) == 403


@pytest.mark.parametrize("header", FORWARDING_HEADERS)
@pytest.mark.parametrize("peer", ["127.0.0.1", GATEWAY])
def test_requests_passed_on_by_a_proxy_are_refused(
    test_settings: Settings, peer: str, header: str
) -> None:
    for value in ("127.0.0.1", ""):
        assert _status(test_settings, peer, {header: value}) == 403


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("localhost", True), ("LOCALHOST:8755", True), ("127.0.0.1:8755", True),
        ("127.9.9.9", True), ("[::1]:8755", True), ("[::1]", True),
        ("evil.example", False), ("localhost.evil.example", False), ("localhost:8755:1", False),
        ("localhost:x", False), ("127.0.0.1.evil.example", False), ("172.18.0.3:8080", False),
        ("0.0.0.0:8755", False), ("[::]:8755", False), ("[::1", False), ("[::1]x", False),
        ("act-ci.tailnet.ts.net", False), ("", False), ("user@localhost", False),
    ],
)
def test_only_local_host_names_are_allowed(
    test_settings: Settings, host: str, allowed: bool
) -> None:
    status = _status(test_settings, GATEWAY, {"Host": host})
    assert status == (200 if allowed else 403)


def test_listed_login_proxies_are_allowed_by_connection_address_only(
    test_settings: Settings,
) -> None:
    headers = {  # what Umbrel sends
        "X-Forwarded-For": "127.0.0.1",
        "X-Forwarded-Host": "umbrel.local:8755",
        "X-Forwarded-Proto": "http",
    }

    def status(peer: str, proxies: str) -> int:
        return _status(
            test_settings, peer, headers, proxies=proxies, host="umbrel.local:8755"
        )

    assert status(GATEWAY, "") == 403
    assert status(GATEWAY, "gateway") == 200
    assert status(GATEWAY, " Gateway , 10.0.0.1") == 200
    assert status("10.9.0.7", "10.9.0.0/24") == 200
    assert status("::ffff:10.9.0.7", "10.9.0.0/24") == 200
    assert status("fd00::7", "fd00::/64,10.9.0.0/24") == 200
    for peer in (SIDECAR, "10.9.1.7", "127.0.0.1"):
        assert status(peer, "gateway,10.9.0.0/24") == 403


def _request_url(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def _admin_requests() -> list[tuple[str, str]]:
    """Every admin page URL, the server's own admin routes (login, logout, downloads), and every
    /admin/api route (the forms' replacements), as (method, URL)."""
    pages = [("GET", _request_url(p)) for p in SPA_PAGE_PATTERNS]
    server = [
        (method, _request_url(route.path))
        for router in (ui_router, backup_router)
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    ]
    api = [
        (method, _request_url(route.path))
        for router in ADMIN_API_ROUTERS
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    ]
    return sorted({*pages, *server, *api, ("GET", "/no-such-page")})


def test_every_admin_page_and_form_is_refused_to_jobs(test_settings: Settings) -> None:
    app = _app(test_settings)
    svc = app.state.service
    requests = _admin_requests()
    for expected in (("GET", "/tokens"), ("GET", "/runs/1"), ("POST", "/login"),
                     ("POST", "/logout"), ("GET", "/runs/1/artifacts/1"),
                     ("POST", "/backup/download"), ("POST", "/admin/api/tokens"),
                     ("POST", "/admin/api/runs"), ("PUT", "/admin/api/repos/1"),
                     ("GET", "/admin/api/runs/1/logs")):
        assert expected in requests, expected
    assert len(requests) >= 50

    # A valid CSRF cookie and token, as if a job had somehow got them.
    local = _client(app, "127.0.0.1")
    token = local.get("/admin/api/session").json()["csrf_token"]
    job = _client(app, SIDECAR)
    for name, value in local.cookies.items():
        job.cookies.set(name, value)
    form = {"csrf_token": token, "name": "job", "role": "operator", "password": "x"}
    body = {"name": "job", "role": "operator"}
    headers = {CSRF_HEADER: token, "Origin": "http://localhost:8755", "Accept": "text/html"}
    for method, url in requests:
        if url.startswith("/admin/api/"):
            resp = job.request(method, url, json=None if method == "GET" else body,
                               headers=headers)
        else:
            resp = job.request(method, url, data=None if method == "GET" else form,
                               headers=headers)
        if url.startswith(OPEN_PATHS):
            assert resp.status_code in (200, 404), (method, url)
            continue
        assert INDEX_MARKER not in resp.text
        if url == "/no-such-page":  # the plain 404, not the app's "Page not found" page
            assert resp.status_code == 404
            continue
        assert resp.status_code == 403, (method, url)
        assert resp.json()["detail"] == REFUSED_MESSAGE, (method, url)
        assert INDEX_MARKER not in resp.text
        assert "set-cookie" not in resp.headers
    assert svc.list_tokens() == []
    # The same request works from this computer.
    resp = local.post("/admin/api/tokens", json=body, headers=headers)
    assert resp.status_code == 201
    assert [t["name"] for t in svc.list_tokens()] == ["job"]


def test_api_and_mcp_still_work_from_anywhere_with_a_token(test_settings: Settings) -> None:
    app = _app(test_settings)
    _, token = app.state.service.create_token(name="agent", role="viewer")
    bearer = {"Authorization": f"Bearer {token}"}
    for peer in (SIDECAR, LAN, GATEWAY):
        client = _client(app, peer, "act-ci.example")
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/v1/repos", headers=bearer).status_code == 200
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        assert client.post("/mcp", json=ping, headers=bearer).status_code == 200
        assert client.get("/api/v1/repos").status_code == 401
        assert client.post("/mcp", json=ping).status_code == 401
        assert client.get("/tokens", headers=bearer).status_code == 403
        assert client.get("/admin/api/session", headers=bearer).status_code == 403


def test_with_a_password_everyone_must_log_in(test_settings: Settings) -> None:
    settings = dataclasses.replace(
        test_settings, admin_password_env="correct-horse", login_proxies=("gateway",)
    )
    app = _app(settings)
    forwarded = {"X-Forwarded-For": LAN, "X-Forwarded-Host": "act-ci.example"}
    for peer in (SIDECAR, LAN, GATEWAY, "127.0.0.1"):
        client = _client(app, peer, "act-ci.example")
        for headers in ({}, forwarded):
            resp = client.get("/tokens", headers=headers)
            assert resp.status_code == 303 and resp.headers["location"].startswith("/login")
            for method in ("GET", "POST"):
                resp = client.request(method, "/admin/api/tokens", headers=headers)
                assert resp.status_code == 401, method
                assert resp.json()["code"] == "login_required"
            assert client.get("/login", headers=headers).status_code == 200


def _failed_logins(app: FastAPI, peer: str, forwarded: list[str]) -> list[int]:
    client = _client(app, peer, "act-ci.example")
    statuses = []
    for value in forwarded:
        page = client.get("/login").text
        match = re.search(r'name="csrf_token" value="([^"]+)"', page)
        assert match is not None
        data = {"csrf_token": match.group(1), "password": "wrong"}
        resp = client.post("/login", data=data, headers={"X-Forwarded-For": value})
        statuses.append(resp.status_code)
    return statuses


def test_failed_login_limit_cannot_be_avoided_with_headers(test_settings: Settings) -> None:
    settings = dataclasses.replace(test_settings, admin_password_env="correct-horse")
    fake = [f"10.1.1.{i}" for i in range(12)]
    # A job's own header is ignored.
    assert _failed_logins(create_app(settings), SIDECAR, fake)[-1] == 429
    # A proxy on this computer adds the real client last. The client may have made up the rest.
    made_up = [f"{address}, {LAN}" for address in fake]
    assert _failed_logins(create_app(settings), GATEWAY, made_up)[-1] == 429
    # Different real clients have separate limits.
    assert set(_failed_logins(create_app(settings), GATEWAY, fake)) == {401}
    assert _failed_logins(create_app(settings), GATEWAY, ["not an address"] * 12)[-1] == 429


def test_real_server_keeps_the_connection_address(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run uvicorn with cli.py's own options, and try to fake the address."""
    options: dict[str, Any] = {}
    monkeypatch.setattr(cli, "load_settings", lambda: test_settings)
    monkeypatch.setattr(cli.sys, "setswitchinterval", lambda _seconds: None)
    monkeypatch.setattr(cli.uvicorn, "run", lambda _app, **kwargs: options.update(kwargs))
    # uvicorn can also read this setting from the environment.
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    cli.main()
    options.pop("factory")
    options.update(host="127.0.0.1", port=0, log_level="warning")

    seen: list[Any] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            seen.append(scope["client"][0])
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body"})

    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", **options))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"X-Forwarded-For": "8.8.8.8", "X-Forwarded-Proto": "https"}
        conn.request("GET", "/", headers=headers)
        assert conn.getresponse().status == 204
        conn.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert seen == ["127.0.0.1"]


def test_default_gateways_are_read_safely(
    network: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert default_gateways() == {ipaddress.ip_address(GATEWAY)}
    network.write_text(
        ROUTE_HEADER
        + _route("00000000", "0100150A", "0003", "00000000")
        + _route("00000000", "00000000", "0001", "00000000")  # no gateway
        + _route("00000000", "020012AC", "0003", "0000FFFF")  # not a default route
        + _route("0000A8C0", "030012AC", "0003", "0000FFFF")
        + "short line\n"
    )
    assert default_gateways() == {ipaddress.ip_address("10.21.0.1")}
    for content in ("", ROUTE_HEADER, ROUTE_HEADER + _route("0" * 8, "zz", "0003", "0" * 8)):
        network.write_text(content)
        assert default_gateways() == frozenset()
    monkeypatch.setattr(admin_access, "ROUTE_FILE", network / "missing")
    assert default_gateways() == frozenset()


def test_login_proxy_settings_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACT_CI_LOGIN_PROXIES", raising=False)
    assert load_settings().login_proxies == ()
    monkeypatch.setenv("ACT_CI_LOGIN_PROXIES", " gateway, 10.0.0.5 ,fd00::/64,, ")
    assert load_settings().login_proxies == ("gateway", "10.0.0.5/32", "fd00::/64")
    for bad in ("0.0.0.0/0", "::/0", "caddy", "10.0.0.5/24", "10.0.0.5:80", "*", "gateway,x"):
        monkeypatch.setenv("ACT_CI_LOGIN_PROXIES", bad)
        with pytest.raises(RuntimeError, match="ACT_CI_LOGIN_PROXIES"):
            load_settings()


@pytest.mark.parametrize(
    "name", ["docker-compose.yml", "docker-compose.vps.yml", "docker-compose.multi.yml"]
)
def test_compose_files_keep_every_sidecar_on_its_own_network(name: str) -> None:
    text = (Path(__file__).parent.parent / name).read_text()
    services = text[text.index("\nservices:\n") :] if "\nservices:\n" in text else text
    services = services[: services.index("\nnetworks:\n")]
    blocks = re.split(r"(?m)^  (?=[a-z0-9-]+:\n)", services)[1:]
    networks = {}
    for block in blocks:
        match = re.search(r"(?m)^    networks:\n((?:      - .+\n)+)", block)
        found = re.findall(r"- (\S+)", match.group(1)) if match else ["default"]
        networks[block.partition(":")[0]] = found
        assert "network_mode" not in block
    sidecars = {k: v for k, v in networks.items() if k.startswith("docker")}
    assert networks["web"] == ["default"]
    assert sidecars and all(len(v) == 1 and v != ["default"] for v in sidecars.values())
    assert len({v[0] for v in sidecars.values()}) == len(sidecars)
    # Each slot's optional cache proxy is only on that slot's jobs network, and only shares the
    # cache folder with web.
    proxies = {k: v for k, v in networks.items() if k.startswith("cache")}
    assert sorted(v for v in proxies.values()) == sorted(v for v in sidecars.values())
    for block in blocks:
        if block.startswith("cache"):
            assert re.findall(r"(?m)^      - (\S+):", block) == ["cache-run"]
            assert 'profiles: ["cache"]' in block
    # The same for each slot's optional artifact proxy (ACT-36).
    artifact_proxies = {k: v for k, v in networks.items() if k.startswith("artifacts")}
    assert sorted(artifact_proxies.values()) == sorted(sidecars.values())
    for block in blocks:
        if block.startswith("artifacts"):
            assert re.findall(r"(?m)^      - (\S+):", block) == ["cache-run"]
            assert 'profiles: ["artifacts"]' in block
            assert 'command: ["act-ci-artifact-proxy"]' in block
    assert set(networks) == {"web", *sidecars, *proxies, *artifact_proxies}


def test_refused_message_explains_what_to_do(test_settings: Settings) -> None:
    client = _client(_app(test_settings), LAN)
    for url in ("/", "/admin/api/session"):
        body = client.get(url).json()
        for text in ("ACT_CI_ADMIN_PASSWORD", "ACT_CI_LOGIN_PROXIES", "localhost"):
            assert text in json.dumps(body), url
