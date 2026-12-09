"""Serving the React app (ACT-45): index.html, built files, CSP, caching, gzip and missing builds.

These tests use a small fake build, so they don't need Node.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import os
from pathlib import Path

import anyio
import pytest
from fastapi.testclient import TestClient

from act_ci import spa
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.spa import (
    HASHED_CACHE_CONTROL,
    SPA_PAGE_PATTERNS,
    accepts_gzip,
    build_id,
    content_security_policy,
    inline_scripts,
    script_hash,
    validate_page_pattern,
)

THEME_SCRIPT = '\n  (function () { document.documentElement.setAttribute("data-theme", "dark"); })();\n'
BUILD_ID = "0123456789abcdef0123"
JS = b"console.log('app');\n" * 200
CSS = b"body { color: red; }\n" * 100
PAGES = ["/spa-test", "/spa-test/{item}"]


def write_build(dist: Path, *, build: str = BUILD_ID, theme: str = THEME_SCRIPT) -> Path:
    assets = dist / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<meta name=\"act-ci-build\" content=\"{build}\">"
        f"<script>{theme}</script>"
        '<script type="module" crossorigin src="/ui-assets/app/assets/index-AbCd1234.js"></script>'
        '</head><body><div id="root"></div></body></html>',
        encoding="utf-8",
    )
    (assets / "index-AbCd1234.js").write_bytes(JS)
    (assets / "index-AbCd1234.js.gz").write_bytes(gzip.compress(JS))
    (assets / "index-Zz_9-xYw.css").write_bytes(CSS)
    (assets / "index-Zz_9-xYw.css.gz").write_bytes(gzip.compress(CSS))
    (assets / "logo-Qq12Ww34.svg").write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    (assets / "unhashed.js").write_bytes(b"1;")
    (dist / "build-manifest.json").write_text(
        json.dumps({"build_id": build, "theme_script_sha256": script_hash(theme)}),
        encoding="utf-8",
    )
    return dist


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    return write_build(tmp_path / "dist")


def make_app(settings: Settings, dist_dir: Path):
    app = create_app(settings)
    app.state.spa.dist_dir = dist_dir
    app.state.spa.add_pages(PAGES)
    return app


@pytest.fixture
def spa_app(test_settings: Settings, dist: Path):
    return make_app(test_settings, dist)


@pytest.fixture
def spa_client(spa_app) -> TestClient:
    with TestClient(spa_app) as c:
        yield c


def is_index(resp) -> bool:
    return '<div id="root">' in resp.text


# ---- index.html ----


def test_no_page_urls_by_default_so_jinja_keeps_every_page(client: TestClient) -> None:
    assert SPA_PAGE_PATTERNS == ()
    assert client.app.state.spa.page_patterns == []
    resp = client.get("/runs")
    assert resp.status_code == 200
    assert "om-sidebar" in resp.text and not is_index(resp)


def test_index_is_served_for_page_urls_with_csp_and_no_cache(spa_client: TestClient) -> None:
    for url in ("/spa-test", "/spa-test/abc", "/spa-test/abc?x=1"):
        resp = spa_client.get(url)
        assert resp.status_code == 200, url
        assert is_index(resp)
        assert resp.headers["content-type"] == "text/html; charset=utf-8"
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["x-act-ci-build"] == BUILD_ID
        assert resp.headers["etag"] == f'"{BUILD_ID}"'
        assert resp.headers["content-security-policy"] == (
            "default-src 'self'; "
            f"script-src 'self' 'sha256-{script_hash(THEME_SCRIPT)}'; "
            "style-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'"
        )
        assert "content-encoding" not in resp.headers


def test_csp_hash_is_the_one_inline_script_in_the_built_file(spa_client: TestClient) -> None:
    resp = spa_client.get("/spa-test")
    scripts = inline_scripts(resp.text)
    assert scripts == [THEME_SCRIPT]
    assert f"'sha256-{script_hash(scripts[0])}'" in resp.headers["content-security-policy"]
    assert "unsafe-inline" not in resp.headers["content-security-policy"]


def test_index_revalidates_with_etag(spa_client: TestClient) -> None:
    resp = spa_client.get("/spa-test", headers={"If-None-Match": f'"{BUILD_ID}"'})
    assert resp.status_code == 304
    assert resp.content == b""
    assert resp.headers["cache-control"] == "no-cache"
    assert spa_client.get("/spa-test", headers={"If-None-Match": '"old"'}).status_code == 200


def test_head_request(spa_client: TestClient) -> None:
    resp = spa_client.head("/spa-test")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-cache"


def test_post_to_a_page_url_is_not_allowed(spa_client: TestClient) -> None:
    assert spa_client.post("/spa-test").status_code == 405


def test_a_new_build_is_picked_up_without_a_restart(spa_client: TestClient, dist: Path) -> None:
    assert spa_client.get("/spa-test").headers["x-act-ci-build"] == BUILD_ID
    write_build(dist, build="feedfacefeedface", theme="/* new */")
    manifest = dist / "build-manifest.json"
    os.utime(manifest, ns=(1, 1))  # make sure the change is visible even on coarse clocks
    resp = spa_client.get("/spa-test")
    assert resp.headers["x-act-ci-build"] == "feedfacefeedface"
    assert script_hash("/* new */") in resp.headers["content-security-policy"]
    assert build_id(spa_client.app) == "feedfacefeedface"


def test_build_id_helper(spa_app, test_settings: Settings, tmp_path: Path) -> None:
    assert build_id(spa_app) == BUILD_ID
    missing = create_app(dataclasses.replace(test_settings, data_dir=tmp_path / "other"))
    missing.state.spa.dist_dir = tmp_path / "nothing-here"
    assert build_id(missing) is None


# ---- Missing or damaged build ----


def test_missing_build_returns_503_and_the_api_keeps_working(
    test_settings: Settings, tmp_path: Path
) -> None:
    app = make_app(test_settings, tmp_path / "no-build")
    svc = app.state.service
    _, token = svc.create_token(name="agent", role="viewer")
    with TestClient(app) as c:
        resp = c.get("/spa-test")
        assert resp.status_code == 503
        assert "web interface isn't built" in resp.text
        assert "<script" not in resp.text
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-frame-options"] == "DENY"
        assert "x-act-ci-build" not in resp.headers
        assert c.get("/healthz").json() == {"status": "ok"}
        api = c.get("/api/v1/runs", headers={"Authorization": f"Bearer {token}"})
        assert api.status_code == 200
        mcp = c.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert mcp.status_code == 200 and "result" in mcp.json()
        assert c.get("/ui-assets/app/assets/index-AbCd1234.js").status_code == 404
        # The Jinja pages don't need the build.
        assert c.get("/runs").status_code == 200


@pytest.mark.parametrize(
    "damage",
    ["no-manifest", "bad-json", "bad-id", "wrong-hash", "two-scripts", "no-index"],
)
def test_damaged_build_returns_503(test_settings: Settings, tmp_path: Path, damage: str) -> None:
    dist = write_build(tmp_path / "dist")
    manifest = dist / "build-manifest.json"
    index = dist / "index.html"
    if damage == "no-manifest":
        manifest.unlink()
    elif damage == "bad-json":
        manifest.write_text("{", encoding="utf-8")
    elif damage == "bad-id":
        manifest.write_text(
            json.dumps({"build_id": '"><x', "theme_script_sha256": script_hash(THEME_SCRIPT)}),
            encoding="utf-8",
        )
    elif damage == "wrong-hash":
        manifest.write_text(
            json.dumps({"build_id": BUILD_ID, "theme_script_sha256": script_hash("other")}),
            encoding="utf-8",
        )
    elif damage == "two-scripts":
        index.write_text(
            index.read_text(encoding="utf-8").replace("</head>", "<script>evil()</script></head>"),
            encoding="utf-8",
        )
    elif damage == "no-index":
        index.unlink()
    app = make_app(test_settings, dist)
    with TestClient(app) as c:
        resp = c.get("/spa-test")
        assert resp.status_code == 503
        assert not is_index(resp)
    assert build_id(app) is None


# ---- Built files ----


def test_hashed_assets_are_cached_for_a_year_and_gzipped(spa_client: TestClient) -> None:
    for name, body, ctype in (
        ("index-AbCd1234.js", JS, "text/javascript; charset=utf-8"),
        ("index-Zz_9-xYw.css", CSS, "text/css; charset=utf-8"),
    ):
        url = f"/ui-assets/app/assets/{name}"
        resp = spa_client.get(url, headers={"Accept-Encoding": "gzip, deflate, br"})
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == HASHED_CACHE_CONTROL
        assert resp.headers["content-encoding"] == "gzip"
        assert resp.headers["content-type"] == ctype
        assert resp.headers["vary"] == "Accept-Encoding"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.content == body  # decoded by the client
        assert int(resp.headers["content-length"]) == len(gzip.compress(body))

        plain = spa_client.get(url, headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in plain.headers
        assert plain.headers["vary"] == "Accept-Encoding"
        assert plain.headers["content-type"] == ctype
        assert plain.content == body
        assert int(plain.headers["content-length"]) == len(body)


def test_gzip_refused_with_q_zero(spa_client: TestClient) -> None:
    for header in ("gzip;q=0", "br", "*;q=0", "gzip;q=0, *"):
        resp = spa_client.get(
            "/ui-assets/app/assets/index-AbCd1234.js", headers={"Accept-Encoding": header}
        )
        assert "content-encoding" not in resp.headers, header


def test_accepts_gzip_parsing() -> None:
    assert accepts_gzip("gzip")
    assert accepts_gzip("deflate, gzip;q=0.5")
    assert accepts_gzip("*")
    assert accepts_gzip("GZIP ; q=1.0")
    assert accepts_gzip("x-gzip")
    assert not accepts_gzip(None)
    assert not accepts_gzip("")
    assert not accepts_gzip("gzip;q=0")
    assert not accepts_gzip("gzip;q=0.000")
    assert not accepts_gzip("gzip;q=abc")
    assert not accepts_gzip("br, zstd")
    assert not accepts_gzip("gzip;q=0, *;q=1")


def test_other_assets(spa_client: TestClient) -> None:
    svg = spa_client.get("/ui-assets/app/assets/logo-Qq12Ww34.svg")
    assert svg.status_code == 200
    assert svg.headers["content-type"] == "image/svg+xml"
    assert svg.headers["cache-control"] == HASHED_CACHE_CONTROL
    assert "vary" not in svg.headers
    # A file without a content hash in its name could change, so it's revalidated.
    unhashed = spa_client.get("/ui-assets/app/assets/unhashed.js")
    assert unhashed.status_code == 200
    assert unhashed.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize(
    "url",
    [
        "/ui-assets/app/assets/missing-AbCd1234.js",
        "/ui-assets/app/assets/index-AbCd1234.js.gz",
        "/ui-assets/app/assets/",
        "/ui-assets/app/assets",
        "/ui-assets/app/",
        "/ui-assets/app",
        "/ui-assets/app/index.html",
        "/ui-assets/app/build-manifest.json",
        "/ui-assets/app/assets/.hidden",
        "/ui-assets/app/assets/sub/index-AbCd1234.js",
        "/ui-assets/app/assets/..%2findex.html",
        "/ui-assets/app/assets/%2e%2e/index.html",
        "/ui-assets/app/assets/..%2f..%2fomakase%2fcss%2fomakase.css",
        "/ui-assets/app/..%2fact-ci-mark.svg",
        "/ui-assets/app/assets/%2e%2e%2f%2e%2e%2f%2e%2e%2fspa.py",
        "/ui-assets/app/assets/index-AbCd1234.js%00.png",
    ],
)
def test_missing_hidden_and_traversal_asset_urls_are_404(spa_client: TestClient, url: str) -> None:
    resp = spa_client.get(url)
    assert resp.status_code == 404, url
    assert not is_index(resp)
    assert b"console.log" not in resp.content


def test_symlink_out_of_the_assets_folder_is_404(spa_client: TestClient, dist: Path, tmp_path: Path) -> None:
    secret = tmp_path / "secret.js"
    secret.write_text("secret", encoding="utf-8")
    (dist / "assets" / "link-AbCd1234.js").symlink_to(secret)
    assert spa_client.get("/ui-assets/app/assets/link-AbCd1234.js").status_code == 404


def test_existing_ui_assets_still_work(spa_client: TestClient) -> None:
    resp = spa_client.get("/ui-assets/omakase/css/omakase.css")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/css")
    assert spa_client.get("/ui-assets/act-ci-mark.svg").status_code == 200
    assert spa_client.get("/ui-assets/..%2f..%2fpyproject.toml").status_code == 404
    assert spa_client.get("/ui-assets/%2e%2e/spa.py").status_code == 404


# ---- URLs that must never get index.html ----


@pytest.mark.parametrize(
    "method,url",
    [
        ("GET", "/api"),
        ("GET", "/api/"),
        ("GET", "/api/v1/nope"),
        ("GET", "/api/spa-test"),
        ("GET", "/mcp/nope"),
        ("GET", "/mcp/spa-test"),
        ("GET", "/admin/api"),
        ("GET", "/admin/api/session"),
        ("GET", "/admin/api/spa-test"),
        ("GET", "/ui-assets/nope.js"),
        ("GET", "/ui-assets/app/spa-test"),
        ("GET", "/ui-assets/spa-test"),
        ("GET", "/spa-test/a/b"),
        ("GET", "/totally-unknown"),
        ("POST", "/spa-test"),
    ],
)
def test_unknown_urls_never_get_index(spa_client: TestClient, method: str, url: str) -> None:
    resp = spa_client.request(method, url, headers={"Accept": "text/html"})
    assert resp.status_code in (401, 404, 405), (url, resp.status_code)
    assert not is_index(resp), url


@pytest.mark.parametrize(
    "pattern",
    [
        "/api",
        "/api/v1/runs",
        "/apix",
        "/mcp",
        "/admin/api/x",
        "/ui-assets/app/x",
        "/healthz",
        "/login",
        "/logout",
        "/backup/download",
        "/{page}",
        "/a{page}",
        "/ad{rest}",
        "/runs/{rest:path}",
        "runs",
        "//runs",
    ],
)
def test_page_patterns_that_could_match_reserved_urls_are_refused(pattern: str) -> None:
    with pytest.raises(ValueError):
        validate_page_pattern(pattern)


@pytest.mark.parametrize(
    "pattern", ["/", "/runs", "/runs/{run_id}", "/repos/{repo_id}/limits", "/backup"]
)
def test_real_page_patterns_are_allowed(pattern: str) -> None:
    assert validate_page_pattern(pattern) == pattern


def test_page_url_does_not_swallow_downloads(test_settings: Settings, dist: Path) -> None:
    app = create_app(test_settings)
    app.state.spa.dist_dir = dist
    app.state.spa.add_pages(["/runs/{run_id}"])
    with TestClient(app) as c:
        assert is_index(c.get("/runs/abc"))
        download = c.get("/runs/abc/artifacts/1")
        assert download.status_code == 404 and not is_index(download)
        live = c.get("/runs/abc/live")
        assert not is_index(live)


def test_install_spa_with_injected_patterns(test_settings: Settings, dist: Path) -> None:
    app = create_app(test_settings)
    server = spa.install_spa(app, dist_dir=dist, page_patterns=["/injected"])
    assert app.state.spa is server
    with TestClient(app) as c:
        assert is_index(c.get("/injected"))


# ---- Access ----


def test_signed_out_page_request_redirects_to_login(test_settings: Settings, dist: Path) -> None:
    app = make_app(dataclasses.replace(test_settings, admin_password_env="pw-123456"), dist)
    with TestClient(app, follow_redirects=False) as c:
        resp = c.get("/spa-test/abc?x=1")
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login?next=%2Fspa-test%2Fabc%3Fx%3D1"
        assert not is_index(resp)
        # Assets need no login, like the rest of /ui-assets; they never contain private data.
        assert c.get("/ui-assets/app/assets/index-AbCd1234.js").status_code == 200


def test_signed_out_gets_login_redirect_even_without_a_build(
    test_settings: Settings, tmp_path: Path
) -> None:
    app = make_app(
        dataclasses.replace(test_settings, admin_password_env="pw-123456"), tmp_path / "none"
    )
    with TestClient(app, follow_redirects=False) as c:
        assert c.get("/spa-test").status_code == 303


def test_signed_in_admin_gets_index(test_settings: Settings, dist: Path) -> None:
    app = make_app(dataclasses.replace(test_settings, admin_password_env="pw-123456"), dist)
    with TestClient(app, follow_redirects=False) as c:
        page = c.get("/login").text
        import re

        token = re.search(r'name="csrf_token" value="([^"]+)"', page)
        assert token is not None
        login = c.post(
            "/login",
            data={"password": "pw-123456", "csrf_token": token.group(1), "next": "/spa-test"},
            headers={"Origin": "http://testserver"},
        )
        assert login.status_code == 303
        resp = c.get("/spa-test")
        assert resp.status_code == 200 and is_index(resp)


@pytest.mark.parametrize(
    "client_ip,headers",
    [
        ("203.0.113.9", {}),
        ("172.18.0.5", {}),
        ("127.0.0.1", {"X-Forwarded-For": "203.0.113.9"}),
        ("127.0.0.1", {"Forwarded": "for=203.0.113.9"}),
        ("127.0.0.1", {"Host": "act-ci.example.com"}),
    ],
)
def test_refused_without_password(
    spa_app, client_ip: str, headers: dict[str, str], tmp_path: Path
) -> None:
    with TestClient(spa_app, client=(client_ip, 50000)) as c:
        resp = c.get("/spa-test", headers=headers)
        assert resp.status_code == 403
        assert "ACT_CI_ADMIN_PASSWORD" in resp.json()["detail"]
        assert not is_index(resp)


def test_refused_without_a_build_still_says_refused(test_settings: Settings, tmp_path: Path) -> None:
    app = make_app(test_settings, tmp_path / "none")
    with TestClient(app, client=("203.0.113.9", 50000)) as c:
        assert c.get("/spa-test").status_code == 403


def test_login_proxy_is_allowed(test_settings: Settings, dist: Path) -> None:
    app = make_app(dataclasses.replace(test_settings, login_proxies=("10.21.0.0/16",)), dist)
    with TestClient(app, client=("10.21.0.7", 50000)) as c:
        resp = c.get("/spa-test", headers={"X-Forwarded-For": "192.168.1.20"})
        assert resp.status_code == 200 and is_index(resp)


def test_bearer_tokens_are_refused_on_pages_and_assets(spa_app) -> None:
    _, token = spa_app.state.service.create_token(name="agent", role="operator")
    with TestClient(spa_app) as c:
        for url in ("/spa-test", "/ui-assets/app/assets/index-AbCd1234.js"):
            resp = c.get(url, headers={"Authorization": f"Bearer {token}"})
            assert resp.status_code == 403, url
            assert not is_index(resp)


def test_content_security_policy_text() -> None:
    assert content_security_policy("X") == (
        "default-src 'self'; script-src 'self' 'sha256-X'; style-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )


def test_python_and_build_script_find_inline_scripts_the_same_way() -> None:
    html = '<script>\n  a();\n</script><script type="module" src="/x.js"></script><SCRIPT >b()</SCRIPT>'
    assert inline_scripts(html) == ["\n  a();\n", "b()"]
    # Same vectors as frontend/scripts/buildinfo.test.mjs.
    assert script_hash("") == "47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU="
    assert script_hash("é") == "SplVfkAzw1Od4utlRyAXytX5VX96BiWgnxw/biumnEw="


# ---- The general /ui-assets route never serves the app's folder (raw paths) ----


async def _raw_asgi_get(app, path: str) -> tuple[int, dict[str, str], bytes]:
    """Call the app with a hand-built scope, so no client normalises '.' or '..' segments."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    sent: list[dict] = []
    requested = False
    done = anyio.Event()

    async def receive() -> dict:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            done.set()

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], headers, body


@pytest.fixture
def packaged_app_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A static folder like the image's: Omakase files plus a built app in static/app."""
    from act_ci import ui_routes

    static = tmp_path / "static"
    (static / "omakase").mkdir(parents=True)
    (static / "omakase" / "x.css").write_text("body{}", encoding="utf-8")
    (static / "app.css").write_text("/* not the app folder */", encoding="utf-8")
    write_build(static / "app")
    monkeypatch.setattr(ui_routes, "STATIC_DIR", static)
    return static


@pytest.mark.parametrize(
    "path",
    [
        "/ui-assets/./app/index.html",
        "/ui-assets/x/../app/index.html",
        "/ui-assets/x/../app/build-manifest.json",
        "/ui-assets/./app/assets/index-AbCd1234.js",
        "/ui-assets/omakase/../app/index.html",
        "/ui-assets/app/./index.html",
        "/ui-assets/app/../app/index.html",
        "/ui-assets//app/index.html",
        "/ui-assets/omakase/./x.css",
        "/ui-assets/omakase/../omakase/x.css",
        "/ui-assets/omakase//x.css",
        "/ui-assets/omakase/x.css/.",
    ],
)
def test_ui_assets_refuses_dot_segments_and_the_app_folder(
    spa_client: TestClient, packaged_app_dir: Path, path: str
) -> None:
    status, headers, body = spa_client.portal.call(_raw_asgi_get, spa_client.app, path)
    assert status == 404, (path, status)
    assert b'<div id="root">' not in body and b"build_id" not in body and b"console.log" not in body


def test_ui_assets_still_serves_normal_files_next_to_the_app_folder(
    spa_client: TestClient, packaged_app_dir: Path
) -> None:
    status, _, body = spa_client.portal.call(_raw_asgi_get, spa_client.app, "/ui-assets/omakase/x.css")
    assert (status, body) == (200, b"body{}")
    # A name that only starts with "app" isn't the app folder.
    status, _, body = spa_client.portal.call(_raw_asgi_get, spa_client.app, "/ui-assets/app.css")
    assert status == 200 and body.startswith(b"/* not the app")
    # The app's own route still serves its hashed files.
    assert spa_client.get("/ui-assets/app/assets/index-AbCd1234.js").status_code == 200
