"""Serving the React app (ACT-45): index.html, built files, CSP, caching, gzip and missing builds.

These tests use a small fake build, so they don't need Node.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import logging
import os
import re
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

from tests.spa_build import (  # noqa: E402 - the fake build is shared with conftest.py
    BUILD_ID,
    CSS,
    EARLY,
    ENTRY,
    JS,
    PAGES,
    ROUTES,
    THEME_SCRIPT,
)
from tests import spa_build  # noqa: E402


def write_build(dist: Path, *, routes: list[str] | None = None, **kwargs) -> Path:
    """The shared fake build, listing this file's extra test pages (PAGES) too by default."""
    return spa_build.write_build(dist, routes=ROUTES if routes is None else routes, **kwargs)


def manifest_for(*, routes: list[str] | None = None, **kwargs) -> dict:
    return spa_build.manifest_for(routes=ROUTES if routes is None else routes, **kwargs)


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


def test_the_app_serves_every_admin_page(client: TestClient) -> None:
    """ACT-50: every admin page is the app, at the URL the Jinja page had, query strings included."""
    assert SPA_PAGE_PATTERNS == (
        "/",
        "/runs",
        "/runs/{run_id}",
        "/repos",
        "/repos/{repo_id}/limits",
        "/repos/{repo_id}/schedules",
        "/impact",
        "/tokens",
        "/github",
        "/activity",
        "/backup",
    )
    assert client.app.state.spa.page_patterns == list(SPA_PAGE_PATTERNS)
    for url in (
        "/",
        "/runs?repo=web&status=failed",
        "/runs/0123abcd",
        "/repos?edit=3",
        "/repos/3/limits",
        "/repos/3/schedules",
        "/impact?days=30",
        "/tokens",
        "/github",
        "/activity?limit=50&offset=100",
        "/backup?flash=Saved",
    ):
        resp = client.get(url)
        assert resp.status_code == 200 and is_index(resp), url
        assert resp.headers["cache-control"] == "no-cache", url


@pytest.mark.parametrize(
    "url",
    [
        "/runs/trigger",
        "/runs/clear-logs",
        "/queue/drain",
        "/runs/abc/cancel",
        "/runs/abc/run-again",
        "/runs/abc/rerun-failed",
        "/repos",
        "/repos/1/edit",
        "/repos/1/delete",
        "/repos/git-credential",
        "/repos/clear-cache",
        "/repos/1/limits",
        "/repos/1/limits/accept",
        "/repos/1/schedules",
        "/repos/1/schedules/2/edit",
        "/repos/1/schedules/2/delete",
        "/impact/settings",
        "/tokens",
        "/tokens/1/revoke",
        "/tokens/1/queue",
        "/github/settings",
        "/github/webhook-settings",
        "/github/repos/1",
        "/github/commits/1/approve",
    ],
)
def test_the_old_form_posts_are_gone(client: TestClient, url: str) -> None:
    """Every Jinja form POST was replaced by /admin/api and removed: nothing changes, even with a
    valid CSRF token, and no page is served."""
    session = client.get("/admin/api/session").json()
    resp = client.post(
        url,
        data={"csrf_token": session["csrf_token"], "name": "x", "days": "30", "draining": "1"},
        headers={"Origin": "http://testserver"},
    )
    assert resp.status_code in (404, 405), (url, resp.status_code)
    assert not is_index(resp), url


def test_the_old_live_endpoint_is_gone(client: TestClient) -> None:
    resp = client.get("/runs/abc/live")
    assert resp.status_code == 404 and resp.json() == {"detail": "Not Found"}
    # A browser asking for it gets the app's not-found page, as for any unknown URL.
    page = client.get("/runs/abc/live", headers={"Accept": "text/html"})
    assert page.status_code == 404 and is_index(page)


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
        # The build and the variant (spa.page_etag): the test client isn't Chromium.
        assert resp.headers["etag"] == f'"{BUILD_ID}-early"'
        assert resp.headers["vary"] == "User-Agent"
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
    resp = spa_client.get("/spa-test", headers={"If-None-Match": f'"{BUILD_ID}-early"'})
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
        for url in ("/spa-test", *(u.replace("{run_id}", "x").replace("{repo_id}", "1") for u in SPA_PAGE_PATTERNS)):
            resp = c.get(url)
            assert resp.status_code == 503, url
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
        # The server routes that stay don't need the build.
        assert c.get("/login", follow_redirects=False).status_code == 303
        assert c.get("/admin/api/session").status_code == 200
        # Unknown URLs are a plain 404 without a build.
        unknown = c.get("/totally-unknown", headers={"Accept": "text/html"})
        assert unknown.status_code == 404 and unknown.json() == {"detail": "Not Found"}


DAMAGED_MANIFESTS = {
    "no-entry": lambda m: m.pop("entry"),
    "entry-outside-assets": lambda m: m.update(entry="../spa.py"),
    "first-load-missing-file": lambda m: m["first_load_js"].append("assets/gone-AbCd1234.js"),
    "first-load-without-entry": lambda m: m.update(first_load_js=[]),
    "first-load-not-a-list": lambda m: m.update(first_load_js="assets/index-AbCd1234.js"),
    "listed-file-traversal": lambda m: m["lazy_js"].append("assets/../../spa.py"),
    "no-early": lambda m: m.pop("early"),
    "early-not-first-load": lambda m: m.update(first_load_js=[ENTRY]),
    "early-is-entry": lambda m: m.update(early=ENTRY),
    "early-missing-file": lambda m: m.update(
        early="assets/gone-AbCd1234.js", first_load_js=[ENTRY, "assets/gone-AbCd1234.js"]
    ),
    "no-routes": lambda m: m.pop("routes"),
    "routes-differ": lambda m: m.update(routes=["/spa-test"]),
    "extra-route": lambda m: m["routes"].append("/elsewhere"),
    "optional-route": lambda m: m.update(routes=["/spa-test", "/spa-test/:item?"]),
    "splat-route": lambda m: m.update(routes=["/spa-test", "/spa-test/*"]),
}


@pytest.mark.parametrize(
    "damage",
    [
        "no-manifest",
        "bad-json",
        "bad-id",
        "wrong-hash",
        "two-scripts",
        "no-index",
        "missing-entry",
        "missing-lazy",
        "missing-css",
        "entry-not-in-index",
        *DAMAGED_MANIFESTS,
    ],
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
        manifest.write_text(json.dumps(manifest_for(build='"><x')), encoding="utf-8")
    elif damage == "wrong-hash":
        data = {**manifest_for(), "theme_script_sha256": script_hash("other")}
        manifest.write_text(json.dumps(data), encoding="utf-8")
    elif damage in DAMAGED_MANIFESTS:
        data = manifest_for()
        DAMAGED_MANIFESTS[damage](data)
        manifest.write_text(json.dumps(data), encoding="utf-8")
    elif damage == "missing-entry":
        (dist / ENTRY).unlink()
    elif damage == "missing-lazy":
        (dist / "assets" / "unhashed.js").unlink()
    elif damage == "missing-css":
        (dist / "assets" / "index-Zz_9-xYw.css").unlink()
    elif damage == "entry-not-in-index":
        index.write_text(
            index.read_text(encoding="utf-8").replace("index-AbCd1234.js", "index-Other123.js"),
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
        # Its own page, not the "not built" one, and never cached.
        assert "files are damaged" in resp.text and "isn't built" not in resp.text
        assert "<script" not in resp.text
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-frame-options"] == "DENY"
        assert "x-act-ci-build" not in resp.headers
    assert build_id(app) is None
    with pytest.raises(spa.BuildError):
        spa.load_build(dist, PAGES)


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
        ("GET", "/admin/api/session/extra"),
        ("GET", "/admin/api/spa-test"),
        ("GET", "/ui-assets/nope.js"),
        ("GET", "/ui-assets/app/spa-test"),
        ("GET", "/ui-assets/spa-test"),
        ("GET", "/ui-assets/omakase/nope.css"),
        ("GET", "/healthz/x"),
        ("GET", "/login/x"),
        ("GET", "/logout"),
        ("GET", "/backup/download"),
        ("GET", "/backup/download/x"),
        ("POST", "/spa-test"),
        ("POST", "/totally-unknown"),
        ("PUT", "/runs"),
    ],
)
def test_unknown_urls_never_get_index(spa_client: TestClient, method: str, url: str) -> None:
    resp = spa_client.request(method, url, headers={"Accept": "text/html"})
    assert resp.status_code in (401, 404, 405), (url, resp.status_code)
    assert not is_index(resp), url


@pytest.mark.parametrize(
    "url", ["/totally-unknown", "/spa-test/a/b", "/runs/abc/def", "/repos/1/nope", "/a/b/c?x=1"]
)
def test_unknown_page_urls_get_the_apps_not_found_page(spa_client: TestClient, url: str) -> None:
    """A browser asking for an unknown URL gets index.html with a 404, so the app shows its
    "Page not found" page inside the shell, with the same headers as a page."""
    resp = spa_client.get(url, headers={"Accept": "text/html,application/xhtml+xml;q=0.9"})
    assert resp.status_code == 404, (url, resp.status_code)
    assert is_index(resp)
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-security-policy"] == content_security_policy(script_hash(THEME_SCRIPT))
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-act-ci-build"] == BUILD_ID
    head = spa_client.head(url, headers={"Accept": "text/html"})
    assert head.status_code == 404 and head.content == b""


def test_unknown_urls_stay_json_for_other_clients(spa_client: TestClient) -> None:
    for accept in (None, "application/json", "*/*"):
        headers = {"Accept": accept} if accept else {}
        resp = spa_client.get("/totally-unknown", headers=headers)
        assert resp.status_code == 404 and resp.json() == {"detail": "Not Found"}, accept


def test_unknown_page_urls_check_access_first(test_settings: Settings, dist: Path) -> None:
    # Signed out (password login on): the login page, returning to the URL afterwards.
    app = make_app(dataclasses.replace(test_settings, admin_password_env="pw-" + "x" * 30), dist)
    with TestClient(app) as c:
        resp = c.get("/totally-unknown?x=1", headers={"Accept": "text/html"}, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login?next=%2Ftotally-unknown%3Fx%3D1"
    # Refused without a password, and bearer tokens: the plain 404, never the app.
    app = make_app(test_settings, dist)
    with TestClient(app, client=("192.168.1.20", 5000)) as c:
        resp = c.get("/totally-unknown", headers={"Accept": "text/html"})
        assert resp.status_code == 404 and not is_index(resp)
    with TestClient(app) as c:
        resp = c.get(
            "/totally-unknown", headers={"Accept": "text/html", "Authorization": "Bearer act_x"}
        )
        assert resp.status_code == 404 and not is_index(resp)


def test_unknown_page_urls_with_a_damaged_build_are_a_plain_404(spa_client: TestClient) -> None:
    spa_client.app.state.spa.add_pages(["/not-in-the-app"])  # now the build doesn't match
    resp = spa_client.get("/totally-unknown", headers={"Accept": "text/html"})
    assert resp.status_code == 404 and not is_index(resp)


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


def test_page_url_does_not_swallow_downloads(client: TestClient) -> None:
    assert is_index(client.get("/runs/abc"))
    for accept in ("text/html", "*/*"):
        download = client.get("/runs/abc/artifacts/1", headers={"Accept": accept})
        assert download.status_code == 404 and not is_index(download)
        assert download.json()["detail"]
    backup = client.get("/backup/download", headers={"Accept": "text/html"})
    assert backup.status_code == 405 and not is_index(backup)


def test_install_spa_with_injected_patterns(test_settings: Settings, tmp_path: Path) -> None:
    app = create_app(test_settings)
    dist = write_build(tmp_path / "dist", routes=["/injected"])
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


# ---- The build is checked at startup and in the image ----


def test_a_damaged_build_is_logged_at_startup_without_stopping_act_ci(
    test_settings: Settings, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    dist = write_build(tmp_path / "dist")
    (dist / ENTRY).unlink()
    app = make_app(test_settings, dist)
    with caplog.at_level(logging.INFO, logger="act_ci.spa"):
        with TestClient(app) as c:
            # Logged during startup, before any page is visited.
            errors = [r for r in caplog.records if r.levelno == logging.ERROR]
            assert len(errors) == 1
            assert "damaged" in errors[0].getMessage()
            assert ENTRY in errors[0].getMessage()
            assert c.get("/healthz").json() == {"status": "ok"}
            assert c.get("/spa-test").status_code == 503
    # Logged once, not on every request.
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


def test_a_good_build_is_logged_at_startup(
    spa_app, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="act_ci.spa"):
        with TestClient(spa_app):
            pass
    assert any(BUILD_ID in r.getMessage() for r in caplog.records if r.levelno == logging.INFO)


def test_a_missing_build_is_a_warning_only_when_pages_need_it(
    test_settings: Settings, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(spa, "SPA_PAGE_PATTERNS", ())
    try:
        quiet = create_app(test_settings)
    finally:
        monkeypatch.undo()
    quiet.state.spa.dist_dir = tmp_path / "none"
    with caplog.at_level(logging.INFO, logger="act_ci.spa"):
        with TestClient(quiet):
            pass
    assert [r.levelno for r in caplog.records if "No web interface build" in r.getMessage()] == [
        logging.INFO
    ]
    caplog.clear()
    # The real app always has pages, so a missing build is a warning.
    noisy = create_app(test_settings)
    noisy.state.spa.dist_dir = tmp_path / "none"
    with caplog.at_level(logging.INFO, logger="act_ci.spa"):
        with TestClient(noisy):
            pass
    assert [r.levelno for r in caplog.records if "No web interface build" in r.getMessage()] == [
        logging.WARNING
    ]


def test_startup_survives_an_unexpected_error_reading_the_build(
    spa_app, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(spa, "_read_build", broken)
    with caplog.at_level(logging.INFO, logger="act_ci.spa"):
        with TestClient(spa_app) as c:
            assert c.get("/healthz").status_code == 200
            assert c.get("/spa-test").status_code == 503
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "damaged" in errors[0] and "disk on fire" in errors[0]


def test_check_packaged_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = spa_build.write_build(tmp_path / "dist")
    assert spa.check_packaged_build(dist) == BUILD_ID
    # Without an argument it checks the package's own folder, as the Docker image does.
    monkeypatch.setattr(spa, "APP_DIR", dist)
    assert spa.check_packaged_build() == BUILD_ID
    with pytest.raises(spa.BuildError, match="no web interface build"):
        spa.check_packaged_build(tmp_path / "none")
    (dist / ENTRY).unlink()
    with pytest.raises(spa.BuildError, match="missing"):
        spa.check_packaged_build(dist)


IMAGE_CHECK = "from act_ci.spa import check_packaged_build; check_packaged_build()"


def test_the_image_checks_its_build_when_built_and_in_the_level_3_smoke_test() -> None:
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    # After `pip install .`, so it checks the installed package, on every architecture.
    install = dockerfile.index("pip install --no-cache-dir .")
    check = dockerfile.index(IMAGE_CHECK)
    assert install < check
    smoke = (root / "scripts" / "level3_smoke_test.py").read_text(encoding="utf-8")
    assert IMAGE_CHECK in smoke


# ---- Page patterns never shadow other routes (checked against the real router) ----


@pytest.mark.parametrize(
    "pattern",
    [
        "/runs/{run_id}/artifacts/{file_id}",
        "/runs/{run_id}/{tab}/{file_id}",
    ],
)
def test_page_patterns_that_would_shadow_other_routes_are_refused(
    client: TestClient, pattern: str
) -> None:
    server = client.app.state.spa
    with pytest.raises(ValueError, match="would take GET requests from"):
        server.add_pages([pattern])
    assert pattern not in server.page_patterns
    assert validate_page_pattern(pattern) == pattern  # only the router check refuses it


def test_the_refusal_names_the_route(client: TestClient) -> None:
    with pytest.raises(ValueError) as info:
        client.app.state.spa.add_pages(["/runs/{run_id}/{tab}/{file_id}"])
    assert "/runs/{run_id}/artifacts/{file_id} (GET)" in str(info.value)


def test_no_server_rendered_page_is_left_but_login(client: TestClient) -> None:
    """ACT-50: every GET route answering HTML is an app page, except the login page."""
    pages = sorted(
        r.path
        for r in spa._flat_routes(client.app.router.routes)
        if spa._is_page(r.original)
    )
    assert pages == ["/login"]
    client.app.state.spa.add_pages(["/brand-new-page", "/brand-new-page/{item}"])
    client.app.state.spa.check_pages()


def test_routes_added_after_the_app_pages_are_checked_too(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The artifact download comes from ui_router, which is included after install_spa.
    monkeypatch.setattr(spa, "SPA_PAGE_PATTERNS", ("/runs/{run_id}/artifacts/{file_id}",))
    with pytest.raises(ValueError, match="would take GET requests from"):
        create_app(test_settings)
    monkeypatch.setattr(spa, "SPA_PAGE_PATTERNS", ("/runs/{run_id}",))
    assert create_app(test_settings).state.spa.page_patterns == ["/runs/{run_id}"]


@pytest.mark.parametrize("pattern", ["/a{page}", "/runs/x{run_id}", "/runs/{run_id:int}", "/runs/", "/a b"])
def test_page_pattern_parts_are_plain_text_or_one_parameter(pattern: str) -> None:
    with pytest.raises(ValueError):
        validate_page_pattern(pattern)


# ---- The app's routes and the server's page URLs can't drift apart ----


def test_check_routes() -> None:
    # Before the switch the server serves no page, so the app may have any routes.
    spa.check_routes([], ["/", "/runs/:runId"])
    # After it, the lists match exactly; parameter names don't matter.
    spa.check_routes(["/", "/runs/{run_id}"], ["/runs/:runId", "/"])
    with pytest.raises(spa.BuildError) as info:
        spa.check_routes(["/", "/runs/{run_id}", "/repos"], ["/", "/runs/:runId", "/tokens"])
    message = str(info.value)
    assert "served but not in the app: ['/repos']" in message
    assert "in the app but not served: ['/tokens']" in message
    with pytest.raises(spa.BuildError):
        spa.check_routes(["/runs"], ["/"])
    for bad in ("runs", "/runs/*", "/runs/:id?", "/runs//x", "*"):
        with pytest.raises(spa.BuildError):
            spa.check_routes([], [bad])


def test_the_real_page_list_is_checked_against_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = write_build(tmp_path / "dist", routes=["/", "/runs/:runId"])
    with pytest.raises(spa.BuildError, match="served but not in the app"):
        spa.load_build(dist)  # the real list has every page
    monkeypatch.setattr(spa, "SPA_PAGE_PATTERNS", ("/", "/runs/{run_id}"))
    assert spa.load_build(dist) is not None
    monkeypatch.setattr(spa, "SPA_PAGE_PATTERNS", ("/", "/runs/{run_id}", "/repos"))
    with pytest.raises(spa.BuildError, match="/repos"):
        spa.load_build(dist)
    with pytest.raises(spa.BuildError):
        spa.check_packaged_build(dist)


def test_adding_a_page_the_app_does_not_know_makes_the_build_damaged(spa_client: TestClient) -> None:
    assert spa_client.get("/spa-test").status_code == 200
    spa_client.app.state.spa.add_pages(["/not-in-the-app"])
    resp = spa_client.get("/spa-test")
    assert resp.status_code == 503 and "files are damaged" in resp.text


def test_dependabot_watches_every_dependency_kind() -> None:
    import yaml

    root = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((root / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    watched = {(u["package-ecosystem"], u["directory"]) for u in config["updates"]}
    # docker covers the Dockerfile's base images (the Node build stage and Python).
    assert watched == {("pip", "/"), ("npm", "/frontend"), ("docker", "/"), ("github-actions", "/")}


# ---- Any problem reading the build is a damaged build (503), never a 500 ----


def _set_index(dist: Path, old: str, new: str) -> None:
    index = dist / "index.html"
    index.write_text(index.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")


@pytest.mark.parametrize(
    "damage",
    ["deep-json", "not-utf8-manifest", "not-utf8-index", "unreadable-assets", "unreadable-manifest"],
)
def test_unreadable_or_strange_builds_are_damaged(tmp_path: Path, damage: str) -> None:
    dist = write_build(tmp_path / "dist")
    manifest = dist / "build-manifest.json"
    if damage == "deep-json":
        manifest.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    elif damage == "not-utf8-manifest":
        manifest.write_bytes(b'{"build_id": "\xff\xfe"}')
    elif damage == "not-utf8-index":
        (dist / "index.html").write_bytes(b"<html>\xff\xfe</html>")
    elif damage == "unreadable-assets":
        os.chmod(dist / "assets", 0o000)
    elif damage == "unreadable-manifest":
        os.chmod(manifest, 0o000)
    try:
        with pytest.raises(spa.BuildError):
            spa.load_build(dist, PAGES)
    finally:
        os.chmod(dist / "assets", 0o755)
        os.chmod(manifest, 0o644)


def test_an_unexpected_error_is_a_cached_503_not_a_500(
    spa_client: TestClient, dist: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(spa, "_read_build", broken)
    os.utime(dist / "build-manifest.json", ns=(5 * 10**8, 5 * 10**8))  # startup read it already
    for _ in range(3):
        resp = spa_client.get("/spa-test")
        assert resp.status_code == 503 and "files are damaged" in resp.text
    assert len(calls) == 1  # not retried on every request
    os.utime(dist / "build-manifest.json", ns=(10**9, 10**9))
    assert spa_client.get("/spa-test").status_code == 503
    assert len(calls) == 2  # retried once the files change


@pytest.mark.parametrize("damage", ["other-id", "no-meta", "two-metas"])
def test_index_build_id_must_match_the_manifest(tmp_path: Path, damage: str) -> None:
    dist = write_build(tmp_path / "dist")
    meta = f'<meta name="act-ci-build" content="{BUILD_ID}">'
    if damage == "other-id":
        _set_index(dist, meta, '<meta name="act-ci-build" content="feedfacefeedface">')
    elif damage == "no-meta":
        _set_index(dist, meta, "")
    else:
        _set_index(dist, meta, meta + meta)
    with pytest.raises(spa.BuildError, match="act-ci-build"):
        spa.load_build(dist, PAGES)


def test_a_listed_file_linked_from_outside_the_build_is_damaged(tmp_path: Path) -> None:
    dist = write_build(tmp_path / "dist")
    outside = tmp_path / "outside.js"
    outside.write_text("1;", encoding="utf-8")
    (dist / "assets" / "unhashed.js").unlink()
    (dist / "assets" / "unhashed.js").symlink_to(outside)
    with pytest.raises(spa.BuildError, match="outside"):
        spa.load_build(dist, PAGES)


def test_level_3_looks_for_the_startup_success_line_only() -> None:
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "level3_smoke_test.py"
    module_spec = importlib.util.spec_from_file_location("level3_smoke_test", path)
    assert module_spec is not None and module_spec.loader is not None
    level3 = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(level3)
    ok = "INFO act_ci.spa: Web interface build 0123456789abcdef0123 in /usr/lib/act_ci/static/app"
    assert level3.startup_build_ok(ok)
    for bad in (
        ok + "\nERROR act_ci.spa: Couldn't check the web interface build in /app/static/app",
        "ERROR act_ci.spa: Couldn't check the web interface build in /app/static/app",
        "ERROR act_ci.spa: The web interface build in /app is damaged, so its pages return 503: x",
        "INFO act_ci.spa: No web interface build in /usr/lib/act_ci/static/app; its pages return 503",
        "",
    ):
        assert not level3.startup_build_ok(bad), bad


def test_ci_checks_the_real_builds_routes_before_the_browser_tests() -> None:
    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github" / "workflows" / "frontend.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["browser"]["steps"]
    runs = [step.get("run", "") for step in steps]
    check = next(i for i, run in enumerate(runs) if "check_packaged_build(Path('frontend/dist'))" in run)
    tests = next(i for i, run in enumerate(runs) if "pytest -m browser" in run)
    download = next(i for i, step in enumerate(steps) if "download-artifact" in step.get("uses", ""))
    # On the downloaded build itself (the browser tests use a copy with test routes).
    assert download < check < tests


def test_dependabot_leaves_major_versions_and_python_minors_to_people() -> None:
    import yaml

    root = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((root / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    by_kind = {u["package-ecosystem"]: u for u in config["updates"]}
    for kind in ("docker", "npm"):
        assert {"dependency-name": "*", "update-types": ["version-update:semver-major"]} in by_kind[
            kind
        ]["ignore"], kind
    assert {"dependency-name": "python", "update-types": ["version-update:semver-minor"]} in by_kind[
        "docker"
    ]["ignore"]


def test_every_base_image_is_pinned_by_digest() -> None:
    root = Path(__file__).resolve().parents[1]
    froms = [
        line for line in (root / "Dockerfile").read_text(encoding="utf-8").splitlines()
        if line.startswith("FROM ")
    ]
    assert len(froms) == 2
    for line in froms:
        assert re.search(r"@sha256:[0-9a-f]{64}\b", line), line


def test_a_page_pattern_may_not_shadow_a_server_rendered_page_either(client: TestClient) -> None:
    """Before the switch a pattern could replace a Jinja page at the same URL. Now that only the
    login page is server-rendered, a pattern taking any route's GET is refused."""
    from fastapi.responses import HTMLResponse

    client.app.router.add_api_route(
        "/legacy-page", lambda: HTMLResponse("<p>old</p>"), methods=["GET"], response_class=HTMLResponse
    )
    with pytest.raises(ValueError, match=r"/legacy-page \(GET"):
        client.app.state.spa.add_pages(["/legacy-page"])
