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

pytestmark = pytest.mark.browser

PAGES = ["/spa-smoke", "/spa-smoke/{item}"]

# omakase.css still @imports Google Fonts, which the CSP blocks. ACT-42 removes the @import
# (self-hosted fonts); delete this allowance then.
KNOWN_UNTIL_ACT_42 = "fonts.googleapis.com"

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


def _serve_pages(live_app: Any, patterns: list[str]) -> None:
    spa = live_app.app.state.spa
    spa.add_pages([p for p in patterns if p not in spa.page_patterns])


def _ours(messages: list[str]) -> list[str]:
    return [m for m in messages if KNOWN_UNTIL_ACT_42 not in m]


def test_app_loads_under_csp_with_theme_lazy_pages_and_cached_gzipped_files(
    live_app: Any, browser: Any
) -> None:
    _serve_pages(live_app, PAGES)
    context = browser.new_context()
    context.add_init_script(INIT_SCRIPT)
    page = context.new_page()
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    responses: dict[str, Any] = {}
    page.on("response", lambda r: responses.setdefault(r.url, r))
    requested: list[str] = []
    page.on("request", lambda r: requested.append(r.url))

    # A deep link loads index.html, then the not-found page lazily.
    first = page.goto(f"{live_app.url}/spa-smoke/deep")
    assert first is not None and first.status == 200
    headers = first.all_headers()
    assert "sha256-" in headers["content-security-policy"]
    assert headers["cache-control"] == "no-cache"
    page.get_by_role("heading", name="Page not found").wait_for()
    assert page.title() == "Page not found · Act-CI"

    # The theme script ran (so its CSP hash is right) before the body existed.
    assert page.evaluate("window.__themeAtBody") == "dark"
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"

    # Hovering a link loads the page's code before the click (the prefetch helper).
    page.evaluate("window.__sameDocument = true")
    home_chunk = re.compile(r"/ui-assets/app/assets/Home-[\w-]{8}\.js$")
    assert not any(home_chunk.search(u) for u in requested)
    link = page.get_by_role("link", name="Go to the start page")
    with page.expect_request(lambda r: bool(home_chunk.search(r.url))):
        link.hover()
    link.click()
    page.get_by_role("heading", name="Act-CI").wait_for()
    assert page.url == f"{live_app.url}/"
    assert page.evaluate("window.__sameDocument") is True, "navigation reloaded the page"

    # Back returns to the deep link without a reload, and refresh loads it again.
    page.go_back()
    page.get_by_role("heading", name="Page not found").wait_for()
    assert page.url == f"{live_app.url}/spa-smoke/deep"
    assert page.evaluate("window.__sameDocument") is True
    page.reload()
    page.get_by_role("heading", name="Page not found").wait_for()

    # Hashed files: cached for a year and sent gzipped.
    assets = {u: r for u, r in responses.items() if "/ui-assets/app/assets/" in u}
    assert any(home_chunk.search(u) for u in assets)
    vendor = [r for u, r in assets.items() if re.search(r"/vendor-[\w-]{8}\.js$", u)]
    assert vendor, sorted(assets)
    for url, response in assets.items():
        h = response.all_headers()
        assert response.status == 200, url
        assert h["cache-control"] == HASHED_CACHE_CONTROL, url
        assert h.get("content-encoding") == "gzip", url
        assert h["vary"] == "Accept-Encoding", url
        assert h["content-type"].startswith(("text/javascript", "text/css")), url

    # Nothing of ours was blocked, and the console is clean.
    assert _ours(page.evaluate("window.__csp")) == []
    assert _ours(errors) == []
    context.close()


def test_theme_follows_the_saved_setting_and_defaults_to_auto(live_app: Any, browser: Any) -> None:
    _serve_pages(live_app, ["/spa-theme"])
    context = browser.new_context(color_scheme="dark")
    page = context.new_page()
    page.goto(f"{live_app.url}/spa-theme")
    page.get_by_role("heading", name="Page not found").wait_for()
    assert page.evaluate("document.documentElement.dataset.theme") == "auto"
    page.evaluate("localStorage.setItem('om-theme', 'light')")
    page.reload()
    page.get_by_role("heading", name="Page not found").wait_for()
    assert page.evaluate("document.documentElement.dataset.theme") == "light"
    context.close()
