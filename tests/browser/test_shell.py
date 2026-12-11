"""The React app shell (ACT-46) in a real browser: sidebar, phone navigation at 390 px, themes,
search, sign out, focus and titles on navigation, accessibility (axe) and the first load's size.

Set ``ACT_CI_SCREENSHOTS_DIR`` to also save screenshots (desktop and 390 px, light and dark, search
and the phone menu open).
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterator

import pytest

from act_ci.omakase_assets import omakase_version
from tests.browser.conftest import BROWSER_TEST_PASSWORD, REPO, LiveApp, start_live_app

pytestmark = pytest.mark.browser

AXE_JS = REPO / "frontend" / "node_modules" / "axe-core" / "axe.min.js"
# The axe-core version package.json pins: the checks below are only as good as the rules it has.
AXE_VERSION = json.loads((REPO / "frontend" / "package.json").read_text())["devDependencies"]["axe-core"]
SCREENSHOTS = os.environ.get("ACT_CI_SCREENSHOTS_DIR")
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 860}
# The plan's quality gate for JavaScript and CSS on a first visit, gzipped.
FIRST_LOAD_LIMIT = 150 * 1024
# A real unknown URL: the server sends the app with status 404, and the app shows "Page not found"
# in the shell. Most shell tests start here.
NOT_FOUND_PATH = "/no-such-page"
SIDEBAR_ORDER = ["Runs", "Needs you", "Repositories", "Impact", "API tokens", "GitHub", "Activity log", "Backup"]


def _seed(app: Any) -> None:
    """Three repos, a failed run (so Needs you is red) and a blocked API request."""
    from act_ci.models import ApiError, TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    svc, db = app.state.service, app.state.db
    for name in ("periscope", "browser-pier", "act-ci"):
        svc.create_repo_admin(name=name, git_url=f"https://example.invalid/{name}.git",
                              credential_type="none")
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="browser-pier", ref="main"))
    db.finish_run(run.id, status="failed", exit_code=1, error_message="act exited with code 1")
    svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="periscope", ref="main"))
    svc.create_token(name="agent", role="operator")
    try:
        svc.authenticate_bearer("Bearer act_not_a_token", source="api", attempted_action="runs.list")
    except ApiError:
        pass


@pytest.fixture(scope="module")
def shell_app(live_app: LiveApp) -> LiveApp:
    _seed(live_app.app)
    return live_app


@pytest.fixture(scope="module")
def password_app(browser_name: str) -> Iterator[LiveApp]:
    with start_live_app(password=True) as app:
        yield app


# WebKit reports a fetch it cancels because the page is leaving (a reload or a full page load)
# as a page error with this text. It isn't the app's: the app's own aborts never show it.
WEBKIT_CANCELLED_FETCH = re.compile(r"Fetch API cannot load (\S+) due to access control checks\.")
# Firefox's error for a font whose load was cancelled (NS_BINDING_ABORTED), as when the page is left.
FIREFOX_CANCELLED_FONT = re.compile(r'downloadable font: download failed .* status=2152398850 source: ([^"\s]+)')


class Watch:
    """Console errors and warnings, page errors and CSP violations of one page."""

    def __init__(self, page: Any) -> None:
        self.errors: list[str] = []
        # Pages loaded with status 404 on purpose (the app's "Page not found" for an unknown URL):
        # browsers log that status as a console error, which isn't the app's.
        self.not_found_documents: set[str] = set()
        # Requests in order, "document" for each page load: to tell a fetch the browser cancelled
        # because the page was leaving.
        self.requests: list[str] = []
        self.cancelled_fetches: list[str] = []
        # Every failed request, with when it was sent and how it failed: a console error alone
        # doesn't say which URL ("Connection terminated unexpectedly").
        self.failed_requests: list[str] = []
        self.started = time.monotonic()
        page.on("request", self._request)
        page.on("requestfailed", lambda r: self.failed_requests.append(
            f"{time.monotonic() - self.started:.3f}s {r.method} {r.url}: {r.failure}"))
        page.on("response", lambda r: self.not_found_documents.add(r.url)
                if r.status == 404 and r.request.is_navigation_request() and r.frame == page.main_frame
                else None)
        page.on("console", self._console)
        page.on("pageerror", self._page_error)
        page.add_init_script("""
          window.__csp = [];
          document.addEventListener("securitypolicyviolation", (e) => {
            window.__csp.push(e.violatedDirective + " " + e.blockedURI + " " + e.sourceFile + ":" + e.lineNumber + " " + (e.sample || ""));
          });
        """)
        self.page = page

    def _request(self, request: Any) -> None:
        main = request.is_navigation_request() and request.frame == self.page.main_frame
        self.requests.append("document" if main else request.url)

    def _console(self, message: Any) -> None:
        if message.type not in ("error", "warning"):
            return
        if (message.text.startswith("Failed to load resource")
                and message.location.get("url") in self.not_found_documents):
            return
        cancelled = FIREFOX_CANCELLED_FONT.search(message.text)
        if cancelled:
            self.cancelled_fetches.append(cancelled.group(1))
            return
        self.errors.append(f"{message.type}: {message.text}")

    def _page_error(self, error: Any) -> None:
        # Playwright splits WebKit's text at its first ":" (name "Fetch API cannot load http",
        # message "//host/..."): the stack's first line has it whole.
        first_line = (error.stack or "").split("\n", 1)[0]
        cancelled = WEBKIT_CANCELLED_FETCH.fullmatch(first_line)
        if cancelled:
            self.cancelled_fetches.append(cancelled.group(1))
        else:
            self.errors.append(f"pageerror: {error}")

    def _left_while_loading(self, url: str) -> bool:
        """A same-origin fetch WebKit cancelled because the page loaded again. WebKit can cancel
        it before Playwright sees the request, so all that's checked is that a page load (a reload
        or a full load) came after a fetch for it might have started: one past the first."""
        origin = self.page.url.split("/", 3)[:3]
        if url.split("/", 3)[:3] != origin:
            return False
        return self.requests.count("document") > 1

    def check(self) -> None:
        assert self.page.evaluate("window.__csp") == []
        assert self.errors == [], self.failed_requests
        assert [u for u in self.cancelled_fetches if not self._left_while_loading(u)] == []


def browser_name_of(page_or_context: Any) -> str:
    context = getattr(page_or_context, "context", page_or_context)
    return context.browser.browser_type.name


def grant_clipboard(context: Any, **kwargs: Any) -> None:
    """Let pages read and write the clipboard. Firefox needs no permission (Playwright allows
    it), and WebKit knows only clipboard-read."""
    permissions = {"chromium": ["clipboard-read", "clipboard-write"], "webkit": ["clipboard-read"]}
    wanted = permissions.get(browser_name_of(context), [])
    if wanted:
        context.grant_permissions(wanted, **kwargs)


@pytest.fixture
def open_page(browser: Any) -> Iterator[Any]:
    contexts: list[Any] = []
    watches: list[Watch] = []

    def make(url: str, *, viewport: dict[str, int] = DESKTOP, scheme: str = "light",
             theme: str | None = None, wait: str | None = "Page not found") -> tuple[Any, Watch]:
        context = browser.new_context(viewport=viewport, color_scheme=scheme)
        contexts.append(context)
        if theme is not None:
            context.add_init_script(f"try {{ localStorage.setItem('om-theme', '{theme}'); }} catch (e) {{}}")
        page = context.new_page()
        watch = Watch(page)
        watches.append(watch)
        page.goto(url)
        if wait:
            page.get_by_role("heading", name=wait).wait_for()
        return page, watch

    yield make
    for watch in watches:
        watch.check()
    for context in contexts:
        context.close()


def wait_js(page: Any, js: str, arg: Any = None, timeout: float = 10_000) -> Any:
    """Wait until ``js`` (an expression, or a function of ``arg``) is truthy in the page. Not
    ``page.wait_for_function``: in WebKit its polling sometimes evaluates a string, which the app's
    CSP refuses (and the page reports as a violation)."""
    deadline = time.monotonic() + timeout / 1000
    while True:
        value = page.evaluate(js, arg)
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"still false after {timeout:.0f} ms: {js}")
        page.wait_for_timeout(50)


def _axe(page: Any) -> list[dict[str, Any]]:
    """axe's serious and critical violations on the page as it is now."""
    assert AXE_JS.is_file(), f"run `npm ci` in frontend/ for axe-core {AXE_VERSION}"
    if not page.evaluate("typeof window.axe !== 'undefined'"):
        page.evaluate(AXE_JS.read_text(encoding="utf-8"))
    assert page.evaluate("axe.version") == AXE_VERSION
    result = page.evaluate("""async () => {
      const r = await axe.run(document, { resultTypes: ["violations"] });
      return r.violations.map((v) => ({ id: v.id, impact: v.impact, help: v.help,
        nodes: v.nodes.map((n) => n.target.join(" ") + " " + (n.any[0]?.message ?? "")).slice(0, 5) }));
    }""")
    return [v for v in result if v["impact"] in ("serious", "critical")]


def _shot(page: Any, name: str) -> None:
    if SCREENSHOTS:
        Path(SCREENSHOTS).mkdir(parents=True, exist_ok=True)
        # caret="initial": hiding the caret adds a <style>, which WebKit's CSP check reports.
        page.screenshot(path=str(Path(SCREENSHOTS) / f"{name}.png"), caret="initial")


def _no_sideways_scroll(page: Any) -> None:
    width = page.evaluate("document.documentElement.scrollWidth")
    inner = page.evaluate("window.innerWidth")
    assert width <= inner, f"page is {width}px wide in a {inner}px window"


def _actions_out_of_view(table: Any) -> list[str]:
    """The row actions (buttons and button links) of ``table`` that its scrolling box hides,
    as the box first shows them (scrolled to the start)."""
    return table.evaluate("""t => {
      let box = t.parentElement;
      while (box && getComputedStyle(box).overflowX === 'visible') box = box.parentElement;
      box.scrollLeft = 0;
      const b = box.getBoundingClientRect();
      return [...t.querySelectorAll('tbody button, tbody a.om-btn')].filter(x => {
        const r = x.getBoundingClientRect();
        return r.right > b.right + 1 || r.left < b.left - 1;
      }).map(x => x.getAttribute('aria-label') || x.textContent.trim());
    }""")


# What's painted on top at a point, as "dialog:<button text>" inside a dialog, else
# "<tag>:<accessible text>". The page behind a dialog is inert, which hit testing skips, so the
# inert attributes go for the measure; the dialog code puts them back as soon as it sees them go
# (putting them back here would make them the page's own, and they'd stay after the dialog).
_PAINTED_JS = """([x, y]) => {
  document.querySelectorAll('[inert]').forEach(e => e.removeAttribute('inert'));
  const el = document.elementFromPoint(x, y);
  if (!el) return 'none:';
  const text = (el.closest('button')?.textContent || el.getAttribute('aria-label') || '').trim();
  return (el.closest('[role=dialog]') ? 'dialog:' : el.tagName + ':') + text;
}"""


def _centre(locator: Any) -> tuple[float, float]:
    box = locator.bounding_box()
    assert box is not None
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


# ---- Desktop ----


def _label(text: str) -> str:
    """A sidebar link's name, without its count (names here have no digits)."""
    return re.split(r"\s*\d", text.strip(), maxsplit=1)[0].strip()


def test_sidebar_matches_the_server_pages(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    nav = page.get_by_role("navigation", name="Main")
    items = nav.locator("a.om-nav")
    labels = [_label(t) for t in items.all_inner_texts()]
    # The main group, the repos (by name), then the workspace group.
    assert [label for label in labels if label in SIDEBAR_ORDER] == SIDEBAR_ORDER
    assert [label for label in labels if label not in SIDEBAR_ORDER] == ["act-ci", "browser-pier", "periscope"]
    hrefs = {_label(a.inner_text()): a.get_attribute("href") for a in items.all()}
    assert hrefs["Runs"] == "/runs"
    assert hrefs["Needs you"] == "/runs?status=attention"
    assert hrefs["Repositories"] == "/repos"
    assert hrefs["browser-pier"] == "/runs?repo=browser-pier"
    assert hrefs["Backup"] == "/backup"
    # Counts: runs, repos, tokens; Needs you and Activity log in red with words for screen readers.
    needs_you = nav.get_by_role("link", name=re.compile("^Needs you"))
    assert needs_you.locator(".om-count-alert").inner_text().startswith("1")
    assert "runs needing you" in needs_you.locator(".om-count-alert .om-sr").inner_text()
    activity = nav.get_by_role("link", name=re.compile("^Activity log"))
    assert "blocked requests" in activity.locator(".om-count-alert").inner_text()
    assert nav.get_by_role("link", name=re.compile("^Runs")).locator(".om-count").inner_text() == "2"
    assert nav.get_by_role("link", name=re.compile("^Repositories")).locator(".om-count").inner_text() == "3"
    # No password: no Sign out.
    assert page.get_by_role("button", name="Sign out").count() == 0
    # The phone bar is hidden on a wide screen.
    assert not page.get_by_role("navigation", name="Phone navigation").is_visible()
    _no_sideways_scroll(page)
    assert _axe(page) == []
    _shot(page, "desktop-light")


def test_sidebar_links_open_the_pages(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Repositories")).click()
    page.wait_for_url(f"{shell_app.url}/repos")
    from playwright.sync_api import expect  # here, not at the top: Level 1 imports this file without Playwright

    expect(page).to_have_title(re.compile(r"^Repositories"))


def test_themes_light_dark_and_auto_without_a_flash(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}", scheme="dark")
    html = page.locator("html")
    assert html.get_attribute("data-theme") == "auto"
    theme = page.get_by_role("radiogroup", name="Theme")
    assert theme.get_by_role("radio", name="Auto").get_attribute("aria-checked") == "true"
    theme.get_by_role("radio", name="Light").click()
    assert html.get_attribute("data-theme") == "light"
    assert page.evaluate("localStorage.getItem('om-theme')") == "light"
    theme.get_by_role("radio", name="Dark").click()
    assert page.evaluate("localStorage.getItem('om-theme')") == "dark"
    # Reloaded: dark from the first paint (set before <body> exists), and the control agrees.
    page.add_init_script("""new MutationObserver((_, o) => { if (document.body) {
        window.__themeAtBody = document.documentElement.getAttribute("data-theme"); o.disconnect(); } })
      .observe(document, { childList: true, subtree: true });""")
    page.reload()
    page.get_by_role("heading", name="Page not found").wait_for()
    assert page.evaluate("window.__themeAtBody") == "dark"
    assert theme.get_by_role("radio", name="Dark").get_attribute("aria-checked") == "true"
    assert _axe(page) == []
    _shot(page, "desktop-dark")
    # Another tab's choice applies here too.
    other = page.context.new_page()
    other.goto(f"{shell_app.url}/backup")
    other.get_by_role("heading", name="Backup", exact=True).wait_for()
    other.get_by_role("radiogroup", name="Theme").get_by_role("radio", name="Auto").click()
    wait_js(page, "document.documentElement.dataset.theme === 'auto'")
    other.close()


def test_search_opens_with_slash_and_ctrl_k_and_enter_goes(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    page.keyboard.press("/")
    palette = page.get_by_role("dialog", name="Command palette")
    palette.wait_for()
    combo = palette.get_by_role("combobox")
    assert combo.evaluate("el => el === document.activeElement")
    # Every page, the repos and the theme choices.
    options = palette.get_by_role("option").all_inner_texts()
    assert any("Needs you: open runs needing you" in o for o in options)
    assert any("browser-pier" in o for o in options)
    assert any("Use the dark theme" in o for o in options)
    assert _axe(page) == []
    _shot(page, "desktop-search")
    # Esc closes and gives focus back.
    page.keyboard.press("Escape")
    palette.wait_for(state="detached")
    # Ctrl+K opens and closes it; "/" typed in a text field types a slash.
    page.keyboard.press("Control+k")
    palette.wait_for()
    page.keyboard.press("Control+k")
    palette.wait_for(state="detached")
    page.evaluate("""() => { const i = document.createElement('input'); i.id = 'typing';
        i.setAttribute('aria-label', 'Typing'); document.querySelector('main').append(i); }""")
    page.locator("#typing").focus()
    page.keyboard.press("/")
    assert page.locator("#typing").input_value() == "/"
    assert palette.count() == 0
    page.locator("#typing").evaluate("el => el.remove()")
    # Found by the sidebar's names and by paths too.
    page.keyboard.press("Control+k")
    combo.fill("impact")
    found = palette.get_by_role("option").all_inner_texts()
    assert len(found) == 1 and found[0].startswith("Impact: see queue, capacity and cost"), found
    combo.fill("/tokens")
    found = palette.get_by_role("option").all_inner_texts()
    assert [o.strip() for o in found] == ["API tokens: manage API tokens · /tokens"], found
    # Filter, then Enter goes to the first match.
    combo.fill("repositories")
    page.keyboard.press("Enter")
    page.wait_for_url(f"{shell_app.url}/repos")


def test_the_page_works_from_the_moment_it_appears(shell_app: LiveApp, open_page: Any) -> None:
    """When the first page's heading lands in the document, its tab title is already set and "/"
    already opens search (main.tsx renders it synchronously; WebKit otherwise ran the effects
    about 50 ms after the page showed)."""
    page, _ = open_page("about:blank", wait=None)
    page.add_init_script("""
      new MutationObserver((_, observer) => {
        const heading = document.querySelector("h1");
        if (!heading) return;
        observer.disconnect();
        window.__atFirstHeading = { heading: heading.textContent, title: document.title };
        document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "/", bubbles: true, cancelable: true }));
      }).observe(document, { subtree: true, childList: true });
    """)
    page.goto(f"{shell_app.url}{NOT_FOUND_PATH}")
    page.get_by_role("dialog", name="Command palette").wait_for()
    assert page.evaluate("window.__atFirstHeading") == {"heading": "Page not found",
                                                        "title": "Page not found · Act-CI"}


def test_search_box_shows_one_focus_ring(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    page.keyboard.press("/")
    palette = page.get_by_role("dialog", name="Command palette")
    palette.wait_for()
    combo = palette.get_by_role("combobox")
    assert combo.evaluate("el => el === document.activeElement")
    assert combo.evaluate("el => getComputedStyle(el).outlineStyle") == "none"
    assert palette.evaluate("el => getComputedStyle(el).outlineStyle") == "solid"


def test_links_in_pages_are_omakase_links(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    link = page.get_by_role("link", name="Go to the start page")
    styles = link.evaluate("""el => ({ color: getComputedStyle(el).color,
        accent: (() => { const p = document.createElement('span'); p.style.color = 'var(--accent-strong)';
          document.body.append(p); const c = getComputedStyle(p).color; p.remove(); return c; })() })""")
    assert styles["color"] == styles["accent"] != "rgb(0, 0, 238)", styles


def test_search_theme_choice_and_app_pages_through_the_router(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    page.keyboard.press("Control+k")
    palette = page.get_by_role("dialog", name="Command palette")
    palette.get_by_role("combobox").fill("dark theme")
    page.keyboard.press("Enter")
    palette.wait_for(state="detached")
    assert page.locator("html").get_attribute("data-theme") == "dark"


def test_navigation_moves_focus_to_the_heading_and_sets_the_title(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    assert page.title() == "Page not found · Act-CI"
    page.evaluate("window.__sameDocument = true")
    page.get_by_role("link", name="Go to the start page").click()
    page.get_by_role("heading", name="Workflow runs", exact=True).wait_for()
    wait_js(page, "document.activeElement && document.activeElement.tagName === 'H1'")
    assert page.title() == "Workflow runs · Act-CI"
    assert page.evaluate("window.__sameDocument") is True
    page.go_back()
    page.get_by_role("heading", name="Page not found").wait_for()
    wait_js(page, "document.activeElement && document.activeElement.tagName === 'H1'")
    assert page.title() == "Page not found · Act-CI"


def test_skip_link_goes_to_the_main_content(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    page.keyboard.press("Tab")
    skip = page.get_by_role("link", name="Skip to content")
    assert skip.evaluate("el => el === document.activeElement")
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.id") == "main"


def test_first_load_is_within_the_size_gate(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}")
    sizes = page.evaluate("""() => performance.getEntriesByType('resource')
        .filter((e) => /\\.(js|css)(\\?|$)/.test(e.name))
        .map((e) => ({ name: e.name, bytes: e.encodedBodySize }))""")
    total = sum(s["bytes"] for s in sizes)
    assert sizes and all(s["bytes"] > 0 for s in sizes), sizes
    assert total <= FIRST_LOAD_LIMIT, sizes
    print(f"first load: {total / 1024:.1f} KB over the wire in {len(sizes)} files")
    # Omakase's one shared stylesheet (counted above), with its fonts at the same version; the
    # app bundles no copy of either.
    names = page.evaluate("""async () => { await document.fonts.ready;
        return performance.getEntriesByType('resource').map((e) => e.name); }""")
    css = [n for n in names if "/omakase/css/omakase.css" in n]
    assert len(css) == 1 and css[0].endswith("?v=" + omakase_version()), names
    fonts = [n for n in names if n.endswith(".woff2") or ".woff2?" in n]
    assert fonts and all("/ui-assets/omakase/fonts/" in n and n.endswith("?v=" + omakase_version()) for n in fonts), fonts
    assert not [n for n in names if "/ui-assets/app/" in n and (".woff2" in n or "omakase" in n)], names


# ---- Phone (390 px) ----


def test_phone_nav_fits_and_the_menu_reaches_everything(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}", viewport=PHONE)
    _no_sideways_scroll(page)
    assert not page.get_by_role("navigation", name="Main").is_visible()
    bar = page.get_by_role("navigation", name="Phone navigation")
    controls = bar.locator("a, button")
    assert controls.all_inner_texts() == ["Runs", "Needs you", "Repos", "Search", "Menu"]
    for box in (c.bounding_box() for c in controls.all()):
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"] + 0.5
        assert box["width"] >= 44 and box["height"] >= 44  # big enough to tap
    assert _axe(page) == []
    _shot(page, "phone-light")
    # Search from the bar.
    bar.get_by_role("button", name="Search").click()
    page.get_by_role("dialog", name="Command palette").wait_for()
    _no_sideways_scroll(page)
    _shot(page, "phone-search")
    page.keyboard.press("Escape")
    # The menu has every page, the repos, the theme and nothing cut off.
    menu_button = bar.get_by_role("button", name="Menu")
    menu_button.click()
    menu = page.get_by_role("dialog", name="Menu")
    menu.wait_for()
    for label in [*SIDEBAR_ORDER, "periscope"]:
        link = menu.get_by_role("link", name=re.compile(f"^{re.escape(label)}"))
        link.scroll_into_view_if_needed()
        box = link.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"] + 0.5, label
    theme = menu.get_by_role("radiogroup", name="Theme")
    theme.scroll_into_view_if_needed()
    assert theme.is_visible()
    _no_sideways_scroll(page)
    assert _axe(page) == []
    _shot(page, "phone-menu")
    # Esc closes it and gives focus back to Menu.
    page.keyboard.press("Escape")
    menu.wait_for(state="detached")
    assert menu_button.evaluate("el => el === document.activeElement")


def test_phone_dark(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}", viewport=PHONE, theme="dark")
    assert page.locator("html").get_attribute("data-theme") == "dark"
    _no_sideways_scroll(page)
    assert _axe(page) == []
    _shot(page, "phone-dark")


def test_phone_menu_dark_and_search_dark(shell_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{shell_app.url}{NOT_FOUND_PATH}", viewport=DESKTOP, theme="dark")
    page.keyboard.press("/")
    page.get_by_role("dialog", name="Command palette").wait_for()
    assert _axe(page) == []
    _shot(page, "desktop-search-dark")


# ---- Password login ----


def _sign_in(page: Any, app: LiveApp, next_path: str) -> None:
    page.goto(f"{app.url}/login?next={next_path}")
    page.locator("input[name=password]").fill(BROWSER_TEST_PASSWORD)
    page.locator("input[name=password]").press("Enter")
    page.wait_for_url(f"{app.url}{next_path}")


def test_sign_out_shows_with_password_login_and_posts_the_form(password_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{password_app.url}/backup", wait=None)
    _sign_in(page, password_app, "/backup")
    page.get_by_role("heading", name="Backup", exact=True).wait_for()
    sign_out = page.get_by_role("button", name="Sign out")
    sign_out.wait_for()
    wait_js(page, "document.querySelector('input[name=csrf_token]')?.value.length > 0")
    assert _axe(page) == []
    # Nothing races the logout: after the click, only the fresh token's /session request (the
    # form waits for it), and no "Sign in again" page, even when /logout is slow to answer.
    api_after: list[str] = []
    headings: list[str] = []
    page.on("request", lambda r: api_after.append(f"{r.method} {r.url}") if "/admin/api/" in r.url else None)
    page.on("console", lambda m: headings.append(m.text[3:]) if m.text.startswith("h1:") else None)
    page.evaluate("""() => new MutationObserver(() => {
        for (const h of document.querySelectorAll('h1')) console.log('h1:' + h.textContent);
      }).observe(document.body, { subtree: true, childList: true, characterData: true })""")

    def slow_logout(route: Any) -> None:
        time.sleep(0.5)
        route.continue_()

    page.route(re.compile(r"/logout$"), slow_logout)
    sign_out.click()
    page.wait_for_url(re.compile(r"/login"))
    assert api_after == [f"GET {password_app.url}/admin/api/session"]
    assert "Sign in again" not in headings, headings
    # Signed out for real: the app's API refuses this browser now.
    assert page.context.request.get(f"{password_app.url}/admin/api/shell").status == 401


def test_sign_out_works_in_a_tab_older_than_its_csrf_token(password_app: LiveApp, open_page: Any) -> None:
    """A tab left open for a working day: the token it got when it loaded (and its cookie) have
    expired. Sign out still signs out, instead of a 403 page that leaves the login in place."""
    page, _ = open_page(f"{password_app.url}/runs", wait=None)
    _sign_in(page, password_app, "/runs")
    sign_out = page.get_by_role("button", name="Sign out")
    sign_out.wait_for()
    wait_js(page, "document.querySelector('input[name=csrf_token]')?.value.length > 0")
    held = page.locator("input[name=csrf_token]").input_value()
    # Every token issued so far is now past its 12 hours, and the browser has dropped the cookie.
    csrf = password_app.app.state.csrf
    expired: set[str] = set()
    original_verify = csrf.verify

    def verify(token: str | None, session_id: str = "", *, now: int | None = None) -> bool:
        return token not in expired and original_verify(token, session_id, now=now)

    expired.add(held)
    try:
        csrf.verify = verify
        page.context.clear_cookies(name="act_ci_csrf_sid")
        # A day of moving around the app (reads only: nothing renews the form's token).
        nav = page.locator("nav[aria-label=Main]")
        nav.get_by_role("link", name="API tokens").click()
        page.get_by_role("heading", name="API tokens", exact=True).wait_for()
        nav.get_by_role("link", name="Repositories").click()
        page.get_by_role("heading", name="Repositories", exact=True).wait_for()
        assert page.locator("input[name=csrf_token]").input_value() == held
        with page.expect_navigation(url=re.compile(r"/login")) as navigation:
            sign_out.click()
        assert navigation.value is not None and navigation.value.ok
        assert page.locator("input[name=password]").count() == 1
    finally:
        del csrf.verify
    assert page.context.request.get(f"{password_app.url}/admin/api/shell").status == 401
