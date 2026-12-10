"""Smoke test for the React app foundation (ACT-45), in a real browser.

Checks the things unit tests can't: the CSP lets the app run (and blocks nothing of ours), the
theme is set before the first paint, a lazily loaded page loads on hover and click, Back and
refresh work, hashed files are cached and gzipped, and the console stays clean.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from act_ci.spa import HASHED_CACHE_CONTROL
from tests.browser.test_shell import Watch

pytestmark = pytest.mark.browser

INIT_SCRIPT = """
(() => {
  try { localStorage.setItem("om-theme", "dark"); } catch (e) {}
  window.__csp = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__csp.push(e.violatedDirective + " " + e.blockedURI);
  });
  new MutationObserver((_, observer) => {
    if (document.body) {
      window.__themeAtBody = document.documentElement.getAttribute("data-theme");
      observer.disconnect();
    }
  }).observe(document, { childList: true, subtree: true });
})();
"""


def test_app_loads_under_csp_with_theme_lazy_pages_and_cached_gzipped_files(
    live_app: Any, browser: Any
) -> None:
    context = browser.new_context()
    context.add_init_script(INIT_SCRIPT)
    page = context.new_page()
    watch = Watch(page)  # the not-found page's own 404 status isn't counted as an error
    responses: dict[str, Any] = {}
    page.on("response", lambda r: responses.setdefault(r.url, r))
    requested: list[str] = []
    page.on("request", lambda r: requested.append(r.url))

    # An unknown deep link loads index.html with status 404, then the not-found page lazily,
    # inside the shell.
    first = page.goto(f"{live_app.url}/no-such-page/deep")
    assert first is not None and first.status == 404
    headers = first.all_headers()
    assert "sha256-" in headers["content-security-policy"]
    assert headers["cache-control"] == "no-store"  # a real page's is no-cache (test_page_urls)
    page.get_by_role("heading", name="Page not found").wait_for()
    assert page.title() == "Page not found · Act-CI"
    assert page.get_by_role("navigation", name="Main").is_visible()

    # The theme script ran (so its CSP hash is right) before the body existed.
    assert page.evaluate("window.__themeAtBody") == "dark"
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"

    # Hovering a link loads the page's code before the click (the prefetch helper).
    page.evaluate("window.__sameDocument = true")
    home_chunk = re.compile(r"/ui-assets/app/assets/RunsPage-[\w-]{8}\.js$")
    assert not any(home_chunk.search(u) for u in requested)
    link = page.get_by_role("link", name="Go to the start page")
    with page.expect_request(lambda r: bool(home_chunk.search(r.url))):
        link.hover()
    link.click()
    page.get_by_role("heading", name="Workflow runs").wait_for()
    assert page.url == f"{live_app.url}/"
    assert page.evaluate("window.__sameDocument") is True, "navigation reloaded the page"

    # Back returns to the deep link without a reload, and refresh loads it again.
    page.go_back()
    page.get_by_role("heading", name="Page not found").wait_for()
    assert page.url == f"{live_app.url}/no-such-page/deep"
    assert page.evaluate("window.__sameDocument") is True
    page.reload()
    page.get_by_role("heading", name="Page not found").wait_for()

    # Hashed files: cached for a year and sent gzipped.
    assets = {u: r for u, r in responses.items() if "/ui-assets/app/assets/" in u}
    assert any(home_chunk.search(u) for u in assets)
    # The first load's library chunks (vite.config.ts, ACT-51).
    for chunk in ("react", "libs"):
        assert any(re.search(rf"/{chunk}-[\w-]{{8}}\.js$", u) for u in assets), (chunk, sorted(assets))
    for url, response in assets.items():
        h = response.all_headers()
        assert response.status == 200, url
        assert h["cache-control"] == HASHED_CACHE_CONTROL, url
        if url.endswith(".woff2"):
            # Omakase's fonts (bundled with its CSS) are compressed already.
            assert h["content-type"] == "font/woff2", url
            continue
        assert h.get("content-encoding") == "gzip", url
        assert h["vary"] == "Accept-Encoding", url
        assert h["content-type"].startswith(("text/javascript", "text/css")), url
    assert any(u.endswith(".css") for u in assets), sorted(assets)

    # Nothing was blocked (no outside requests), and the console is clean.
    assert page.evaluate("window.__csp") == []
    watch.check()
    context.close()


def test_theme_follows_the_saved_setting_and_defaults_to_auto(live_app: Any, browser: Any) -> None:
    context = browser.new_context(color_scheme="dark")
    page = context.new_page()
    page.goto(f"{live_app.url}/backup")
    page.get_by_role("heading", name="Backup", exact=True).wait_for()
    assert page.evaluate("document.documentElement.dataset.theme") == "auto"
    page.evaluate("localStorage.setItem('om-theme', 'light')")
    page.reload()
    page.get_by_role("heading", name="Backup", exact=True).wait_for()
    assert page.evaluate("document.documentElement.dataset.theme") == "light"
    context.close()
