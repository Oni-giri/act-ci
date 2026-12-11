"""First-load preload hints in index.html and the in-memory built files (ACT-51).

The fake build from test_spa.py, with a preload map like the real one's.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import spa
from tests.test_spa import BUILD_ID, CSS, JS, PAGES, make_app, write_build

PRELOAD = {
    "/spa-test": {
        "js": ["assets/unhashed.js"],
        "css": ["assets/index-Zz_9-xYw.css"],
        "data": ["/things?limit=5"],
        "layout_data": ["/session", "/shell"],
    },
    "/spa-test/:item": {
        "js": [],
        "css": [],
        "data": ["/things/:item", "/things/:item/more"],
        "layout_data": ["/session"],
    },
}
PARAM_PATTERNS = {"item": "[a-z0-9 _-]{1,20}"}
# The fake build lists the app's real routes too (tests/spa_build.py), so the server serves both.
ALL_PAGES = [*spa.SPA_PAGE_PATTERNS, *PAGES]
# Data hints go to Chromium-based browsers only (spa.reuses_fetch_preloads).
CHROME_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
FETCH_ETAG = f'"{BUILD_ID}-fetch"'


def write_preload_build(dist: Path, preload: dict | None = None, patterns: dict | None = None) -> Path:
    write_build(dist)
    manifest_path = dist / "build-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["preload"] = PRELOAD if preload is None else preload
    manifest["param_patterns"] = PARAM_PATTERNS if patterns is None else patterns
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return dist


@pytest.fixture
def client(test_settings, tmp_path: Path):
    app = make_app(test_settings, write_preload_build(tmp_path / "dist"))
    with TestClient(app, headers={"User-Agent": CHROME_UA}) as c:
        yield c


def hints(resp) -> list[tuple[str, str]]:
    return re.findall(r'<link rel="(modulepreload|stylesheet|preload)"[^>]* href="([^"]+)">', resp.text)


def head_end(resp) -> str:
    """What comes after the entry script: the hints, then </head>."""
    return resp.text.split("index-AbCd1234.js\"></script>", 1)[1]


def test_static_page_hints(client: TestClient) -> None:
    resp = client.get("/spa-test")
    assert hints(resp) == [
        ("modulepreload", "/ui-assets/app/assets/unhashed.js"),
        ("stylesheet", "/ui-assets/app/assets/index-Zz_9-xYw.css"),
        ("preload", "/admin/api/session"),
        ("preload", "/admin/api/shell"),
        ("preload", "/admin/api/things?limit=5"),
    ]
    # At the end of <head>, after the entry: code first, data last. Fetch preloads say
    # crossorigin (credentials "same-origin"), as the app's fetch() does, or they aren't reused.
    assert head_end(resp).endswith("</head><body><div id=\"root\"></div></body></html>")
    assert head_end(resp).count('rel="preload" as="fetch" crossorigin href=') == 3
    assert resp.headers["etag"] == FETCH_ETAG
    assert resp.headers["vary"] == "User-Agent"


def test_a_query_string_drops_the_pages_own_reads_only(client: TestClient) -> None:
    resp = client.get("/spa-test?limit=50")
    assert ("preload", "/admin/api/things?limit=5") not in hints(resp)
    assert ("preload", "/admin/api/session") in hints(resp)
    assert ("modulepreload", "/ui-assets/app/assets/unhashed.js") in hints(resp)


def test_parameters_are_filled_in_as_encodeURIComponent_does(client: TestClient) -> None:
    resp = client.get("/spa-test/a%20b")
    assert hints(resp) == [
        ("preload", "/admin/api/session"),
        ("preload", "/admin/api/things/a%20b"),
        ("preload", "/admin/api/things/a%20b/more"),
    ]


@pytest.mark.parametrize("value", ["UPPER", "x" * 21, "%3Cscript%3E", "a%22b", "a%00"])
def test_values_the_app_may_not_load_get_no_data_preload(client: TestClient, value: str) -> None:
    resp = client.get(f"/spa-test/{value}")
    assert resp.status_code == 200
    assert hints(resp) == [("preload", "/admin/api/session")]
    assert "<script>" not in head_end(resp) and "%3Cscript" not in head_end(resp)


def test_pages_without_a_preload_entry_get_plain_index(test_settings, tmp_path: Path) -> None:
    preload = {k: v for k, v in PRELOAD.items() if k == "/spa-test"}
    app = make_app(test_settings, write_preload_build(tmp_path / "dist", preload))
    with TestClient(app, headers={"User-Agent": CHROME_UA}) as c:
        resp = c.get("/spa-test/abc")
        assert hints(resp) == []
        assert head_end(resp) == "</head><body><div id=\"root\"></div></body></html>"


# ---- The manifest's preload map is checked when the build is read ----


@pytest.mark.parametrize(
    "preload,patterns,message",
    [
        ({"/nope": PRELOAD["/spa-test"]}, PARAM_PATTERNS, "doesn't have"),
        ({"/spa-test": {**PRELOAD["/spa-test"], "js": ["assets/other.js"]}}, PARAM_PATTERNS, "isn't one of its files"),
        ({"/spa-test": {**PRELOAD["/spa-test"], "css": ["assets/x.css"]}}, PARAM_PATTERNS, "isn't one of its files"),
        ({"/spa-test": {**PRELOAD["/spa-test"], "data": ["//evil.example/x"]}}, PARAM_PATTERNS, "bad /admin/api read"),
        ({"/spa-test": {**PRELOAD["/spa-test"], "data": ["/a/../b"]}}, PARAM_PATTERNS, "bad /admin/api read"),
        ({"/spa-test": {**PRELOAD["/spa-test"], "data": ['/a"><script>']}}, PARAM_PATTERNS, "bad /admin/api read"),
        ({"/spa-test": {**PRELOAD["/spa-test"], "data": ["/a/:item"]}}, PARAM_PATTERNS, "unknown :item"),
        ({"/spa-test/:item": PRELOAD["/spa-test/:item"]}, {}, "unknown :item"),
        ({"/spa-test": {**PRELOAD["/spa-test"], "data": "/x"}}, PARAM_PATTERNS, "valid data list"),
        ({"/spa-test": []}, PARAM_PATTERNS, "isn't an object"),
        (None, {"bad name": "x"}, "bad parameter pattern"),
        (None, {"item": "("}, "isn't valid"),
    ],
)
def test_a_bad_preload_map_makes_the_build_damaged(
    tmp_path: Path, preload, patterns, message: str
) -> None:
    dist = write_preload_build(tmp_path / "dist", preload, patterns)
    with pytest.raises(spa.BuildError, match=message):
        spa.load_build(dist, ALL_PAGES)


@pytest.mark.parametrize("key", ["preload", "param_patterns"])
def test_a_manifest_without_the_preload_fields_is_damaged(tmp_path: Path, key: str) -> None:
    dist = write_preload_build(tmp_path / "dist")
    manifest_path = dist / "build-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest[key]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(spa.BuildError):
        spa.load_build(dist, ALL_PAGES)


def test_the_entry_must_load_in_head(tmp_path: Path) -> None:
    dist = write_preload_build(tmp_path / "dist")
    index = dist / "index.html"
    html = index.read_text(encoding="utf-8")
    script = '<script type="module" crossorigin src="/ui-assets/app/assets/index-AbCd1234.js"></script>'
    index.write_text(html.replace(script, "").replace("</body>", script + "</body>"), encoding="utf-8")
    with pytest.raises(spa.BuildError, match="<head>"):
        spa.load_build(dist, ALL_PAGES)


# ---- Preload providers: reads that depend on the data ----


def provider_app(test_settings, tmp_path: Path, provider):
    app = make_app(test_settings, write_preload_build(tmp_path / "dist"))
    app.state.spa.add_preload_provider("/spa-test/:item", provider)
    return app


def test_a_provider_adds_reads_and_its_own_etag(test_settings, tmp_path: Path) -> None:
    seen = []

    def provider(request, params):
        seen.append(dict(params))
        return [f"/things/{params['item']}/report"] if params["item"] != "none" else []

    with TestClient(provider_app(test_settings, tmp_path, provider), headers={"User-Agent": CHROME_UA}) as c:
        resp = c.get("/spa-test/abc")
        assert hints(resp)[-1] == ("preload", "/admin/api/things/abc/report")
        etag = resp.headers["etag"]
        assert re.fullmatch(rf'"{BUILD_ID}-fetch-[0-9a-f]{{16}}"', etag)
        # The ETag follows the hints: the page's usual one no longer matches, this one does.
        assert c.get("/spa-test/abc", headers={"If-None-Match": FETCH_ETAG}).status_code == 200
        assert c.get("/spa-test/abc", headers={"If-None-Match": etag}).status_code == 304
        # No extra reads: the same ETag as every other page.
        assert c.get("/spa-test/none").headers["etag"] == FETCH_ETAG
        # Not for other pages, and not with a query string (the provider isn't even asked).
        seen.clear()
        c.get("/spa-test")
        c.get("/spa-test/abc?view=raw")
        assert seen == []


def test_a_failing_provider_only_loses_its_hints(test_settings, tmp_path: Path, caplog) -> None:
    def provider(request, params):
        raise RuntimeError("database is locked")

    app = provider_app(test_settings, tmp_path, provider)
    with TestClient(app, headers={"User-Agent": CHROME_UA}) as c, caplog.at_level(logging.ERROR):
        resp = c.get("/spa-test/abc")
        assert resp.status_code == 200
        assert hints(resp) == [
            ("preload", "/admin/api/session"),
            ("preload", "/admin/api/things/abc"),
            ("preload", "/admin/api/things/abc/more"),
        ]
        assert resp.headers["etag"] == FETCH_ETAG
    assert "Preload hints for /spa-test/:item failed" in caplog.text


@pytest.mark.parametrize(
    "bad", ['/x"><script>alert(1)</script>', "//evil.example/x", "x", "/a b", "/a\nb", "/../x", "/a/%2E%2e/x"]
)
def test_a_provider_returning_something_odd_is_ignored(test_settings, tmp_path: Path, caplog, bad: str) -> None:
    app = provider_app(test_settings, tmp_path, lambda r, p: ["/ok", bad])
    with TestClient(app, headers={"User-Agent": CHROME_UA}) as c:
        resp = c.get("/spa-test/abc")
        assert ("preload", "/admin/api/ok") not in hints(resp)
        assert "<script>alert" not in resp.text
    assert "aren't /admin/api paths" in caplog.text


# ---- Data hints for Chromium only: Firefox and WebKit would read everything twice ----

FIREFOX_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"
SAFARI_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.1 Safari/605.1.15"
)
IOS_CHROME_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "CriOS/131.0.6778.73 Mobile/15E148 Safari/604.1"
)
IOS_FIREFOX_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "FxiOS/133.0 Mobile/15E148 Safari/605.1.15"
)
EDGE_UA = CHROME_UA + " Edg/131.0.0.0"
HEADLESS_CHROME_UA = CHROME_UA.replace("Chrome/", "HeadlessChrome/")


@pytest.mark.parametrize(
    "ua,reuses",
    [
        (CHROME_UA, True),
        (EDGE_UA, True),
        (HEADLESS_CHROME_UA, True),
        (FIREFOX_UA, False),
        (SAFARI_UA, False),
        (IOS_CHROME_UA, False),
        (IOS_FIREFOX_UA, False),
        ("", False),
        (None, False),
        ("curl/8.5.0", False),
    ],
)
def test_only_chromium_reuses_fetch_preloads(ua, reuses: bool) -> None:
    assert spa.reuses_fetch_preloads(ua) is reuses


def early_script(resp) -> list[tuple[str, str]]:
    """The early scripts in index.html: (src, data-act-ci-reads)."""
    return re.findall(r'<script src="([^"]+)" data-act-ci-reads="([^"]*)"></script>', resp.text)


@pytest.mark.parametrize("ua", [FIREFOX_UA, SAFARI_UA, IOS_CHROME_UA, None])
def test_other_browsers_get_the_early_script_instead(test_settings, tmp_path: Path, ua) -> None:
    calls = []

    def provider(request, params):
        calls.append(dict(params))
        return ["/things/abc/report"]

    headers = {} if ua is None else {"User-Agent": ua}
    with TestClient(provider_app(test_settings, tmp_path, provider), headers=headers) as c:
        resp = c.get("/spa-test")
        # The code and CSS hints as for Chromium, and no fetch preloads.
        assert hints(resp) == [
            ("modulepreload", "/ui-assets/app/assets/unhashed.js"),
            ("stylesheet", "/ui-assets/app/assets/index-Zz_9-xYw.css"),
        ]
        assert 'as="fetch"' not in resp.text
        # The same reads, for early.ts to start: a classic script ahead of the entry (and of any
        # stylesheet), so it runs while the app's code loads.
        assert early_script(resp) == [
            ("/ui-assets/app/assets/early-Ee12Rr34.js", "/admin/api/session /admin/api/shell /admin/api/things?limit=5")
        ]
        assert resp.text.index("early-Ee12Rr34.js") < resp.text.index("index-AbCd1234.js")
        assert resp.headers["etag"] == f'"{BUILD_ID}-early"'
        assert resp.headers["vary"] == "User-Agent"
        # The provider's reads too.
        resp = c.get("/spa-test/abc")
        assert early_script(resp) == [(
            "/ui-assets/app/assets/early-Ee12Rr34.js",
            "/admin/api/session /admin/api/things/abc /admin/api/things/abc/more /admin/api/things/abc/report",
        )]
        assert hints(resp) == [] and calls == [{"item": "abc"}]
        assert re.fullmatch(rf'"{BUILD_ID}-early-[0-9a-f]{{16}}"', resp.headers["etag"])
        # A query string: the layout's reads only.
        resp = c.get("/spa-test?limit=50")
        assert early_script(resp)[0][1] == "/admin/api/session /admin/api/shell"


def test_the_early_script_goes_before_the_first_stylesheet(test_settings, tmp_path: Path) -> None:
    """A parser-blocking script after a stylesheet would wait for it."""
    dist = write_preload_build(tmp_path / "dist")
    index = dist / "index.html"
    html = index.read_text(encoding="utf-8")
    sheet = '<link rel="stylesheet" href="/ui-assets/omakase/css/omakase.css?v=0.3.0">'
    index.write_text(html.replace('<script type="module"', sheet + '<script type="module"'), encoding="utf-8")
    with TestClient(make_app(test_settings, dist), headers={"User-Agent": FIREFOX_UA}) as c:
        text = c.get("/spa-test").text
    assert text.index("early-Ee12Rr34.js") < text.index("omakase.css") < text.index("index-AbCd1234.js")
    # The theme script still runs first.
    assert text.index("</script>") < text.index("early-Ee12Rr34.js")


def test_the_early_script_never_goes_into_a_comment(test_settings, tmp_path: Path) -> None:
    dist = write_preload_build(tmp_path / "dist")
    index = dist / "index.html"
    html = index.read_text(encoding="utf-8")
    comment = '<!-- <link rel="stylesheet" href="x.css"> </head> -->'
    index.write_text(html.replace("<script>", comment + "<script>", 1), encoding="utf-8")
    with TestClient(make_app(test_settings, dist), headers={"User-Agent": FIREFOX_UA}) as c:
        text = c.get("/spa-test").text
    assert comment in text
    assert text.index("-->") < text.index("early-Ee12Rr34.js") < text.index("index-AbCd1234.js")
    assert text.index("unhashed.js") > text.index("index-AbCd1234.js")


def test_no_reads_no_early_script(test_settings, tmp_path: Path) -> None:
    preload = {
        "/spa-test": {**PRELOAD["/spa-test"], "data": [], "layout_data": []},
        "/spa-test/:item": PRELOAD["/spa-test/:item"],
    }
    app = make_app(test_settings, write_preload_build(tmp_path / "dist", preload))
    with TestClient(app, headers={"User-Agent": FIREFOX_UA}) as c:
        resp = c.get("/spa-test")
        assert early_script(resp) == [] and "early-" not in resp.text
        assert hints(resp)[0] == ("modulepreload", "/ui-assets/app/assets/unhashed.js")


def test_the_early_scripts_reads_are_escaped(test_settings, tmp_path: Path) -> None:
    app = provider_app(test_settings, tmp_path, lambda r, p: ["/things/abc?a=1&b='2'"])
    with TestClient(app, headers={"User-Agent": FIREFOX_UA}) as c:
        resp = c.get("/spa-test/abc")
    assert "/admin/api/things/abc?a=1&amp;b=&#x27;2&#x27;" in resp.text


def test_each_variant_has_its_own_etag(test_settings, tmp_path: Path) -> None:
    """A cached copy of one variant never revalidates as the other (a browser whose User-Agent
    changed, or a shared cache): Chromium's hints must not reach Firefox, nor the reverse."""
    with TestClient(provider_app(test_settings, tmp_path, lambda r, p: ["/things/abc/report"])) as c:
        chrome = c.get("/spa-test/abc", headers={"User-Agent": CHROME_UA})
        firefox = c.get("/spa-test/abc", headers={"User-Agent": FIREFOX_UA})
        assert chrome.text != firefox.text
        assert chrome.headers["etag"] != firefox.headers["etag"]
        for ua, own, other in (
            (CHROME_UA, chrome.headers["etag"], firefox.headers["etag"]),
            (FIREFOX_UA, firefox.headers["etag"], chrome.headers["etag"]),
        ):
            revalidated = c.get("/spa-test/abc", headers={"User-Agent": ua, "If-None-Match": own})
            assert revalidated.status_code == 304
            assert revalidated.headers["vary"] == "User-Agent"
            assert c.get("/spa-test/abc", headers={"User-Agent": ua, "If-None-Match": other}).status_code == 200
        # The same for a page without provider reads.
        chrome, firefox = (c.get("/spa-test", headers={"User-Agent": ua}) for ua in (CHROME_UA, FIREFOX_UA))
        assert chrome.headers["etag"] == FETCH_ETAG and firefox.headers["etag"] == f'"{BUILD_ID}-early"'


# ---- Built files kept in memory ----


def test_hashed_files_are_served_from_memory_until_they_change(test_settings, tmp_path: Path) -> None:
    dist = write_preload_build(tmp_path / "dist")
    app = make_app(test_settings, dist)
    js = dist / "assets" / "index-AbCd1234.js"
    gz = dist / "assets" / "index-AbCd1234.js.gz"
    with TestClient(app) as c:
        url = "/ui-assets/app/assets/index-AbCd1234.js"
        first = c.get(url, headers={"Accept-Encoding": "gzip"})
        assert first.content == JS and first.headers["content-encoding"] == "gzip"
        assert c.get(url, headers={"Accept-Encoding": "identity"}).content == JS
        assert set(app.state.spa._assets) == {js.resolve(), gz.resolve()}

        # Changed in place (a rebuild with the same name): the new bytes, not the kept ones.
        new = b"console.log('new');\n" * 300
        js.write_bytes(new)
        gz.write_bytes(gzip.compress(new))
        os.utime(js, ns=(10**9, 10**9))
        os.utime(gz, ns=(10**9, 10**9))
        assert c.get(url, headers={"Accept-Encoding": "gzip"}).content == new
        assert c.get(url, headers={"Accept-Encoding": "identity"}).content == new

        # Deleted: 404, even though it was kept.
        js.unlink()
        assert c.get(url, headers={"Accept-Encoding": "identity"}).status_code == 404
        assert c.get(url, headers={"Accept-Encoding": "gzip"}).status_code == 404


def test_unhashed_and_large_files_are_not_kept(test_settings, tmp_path: Path, monkeypatch) -> None:
    dist = write_preload_build(tmp_path / "dist")
    app = make_app(test_settings, dist)
    with TestClient(app) as c:
        assert c.get("/ui-assets/app/assets/unhashed.js").status_code == 200
        assert app.state.spa._assets == {}
        monkeypatch.setattr(spa, "ASSET_CACHE_FILE_MAX", len(CSS) - 1)
        resp = c.get("/ui-assets/app/assets/index-Zz_9-xYw.css", headers={"Accept-Encoding": "identity"})
        assert resp.content == CSS
        assert app.state.spa._assets == {}


def test_the_kept_files_have_a_size_limit(test_settings, tmp_path: Path, monkeypatch) -> None:
    dist = write_preload_build(tmp_path / "dist")
    app = make_app(test_settings, dist)
    monkeypatch.setattr(spa, "ASSET_CACHE_MAX", len(JS) + len(CSS) - 1)
    with TestClient(app) as c:
        for name in ("index-AbCd1234.js", "index-Zz_9-xYw.css", "index-AbCd1234.js"):
            c.get(f"/ui-assets/app/assets/{name}", headers={"Accept-Encoding": "identity"})
            assert app.state.spa._asset_total <= spa.ASSET_CACHE_MAX
            assert app.state.spa._asset_total == sum(len(b) for _, b in app.state.spa._assets.values())


def test_the_provider_runs_off_the_event_loop(test_settings, tmp_path: Path) -> None:
    """It reads the database, which may wait on a lock: never on the event loop's thread."""
    import threading

    threads = []

    def provider(request, params):
        threads.append(threading.get_ident())
        return []

    with TestClient(provider_app(test_settings, tmp_path, provider), headers={"User-Agent": CHROME_UA}) as c:
        loop_thread = c.portal.call(threading.get_ident)
        assert c.get("/spa-test/abc").status_code == 200
    assert threads and threads[0] != loop_thread
