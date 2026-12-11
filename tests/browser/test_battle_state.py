"""State and recovery in a real browser (ACT-51 battle test): what the app shows after an error
is fixed, offline, after resizing, after leaving a page mid-action, and when a form is wrong.

- Chromium's preloaded first-load reads answer only the first load: after access is refused (403)
  or the login ends (401) and then comes back, the page loads afresh.
- A page whose code can't load offline stays in the app with Try again, and loads by itself once
  the connection is back; only a new build reloads the page, and only once.
- The phone menu closes when the window grows past the phone layout.
- Search starts empty each time it opens.
- A token created while the user left the API tokens page is shown, once, in a dialog.
- A web page where JSON was expected (a proxy's) is explained in plain words.
- Forms check what's typed themselves (noValidate): problems sit under their fields, linked to
  them, and the first one takes the focus.

Each new state is checked for sideways scroll and that its buttons are on top and clickable.
"""

from __future__ import annotations

import re
import time
from typing import Any, Iterator

import pytest

from tests.browser.conftest import LiveApp
from tests.browser.test_shell import DESKTOP, PHONE, _centre, _no_sideways_scroll, wait_js

pytestmark = pytest.mark.browser

REFUSED = '{"detail":"Blocked by policy","code":"access_refused"}'
SIGNED_OUT = '{"detail":"Admin login required","code":"login_required"}'
WIDTHS = (360, 390, 768, 1024, 1280, 1440, 1920)


def _seed(app: Any) -> dict[str, Any]:
    from act_ci.models import TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    svc, db = app.state.service, app.state.db
    svc.create_repo_admin(name="periscope", git_url="https://example.invalid/periscope.git",
                          credential_type="none")
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="periscope", ref="main"))
    db.finish_run(run.id, status="failed", exit_code=1, error_message="act exited with code 1")
    svc.create_token(name="agent", role="operator")
    return {"run_id": run.id}


@pytest.fixture(scope="module")
def state_app(live_app: LiveApp) -> LiveApp:
    live_app.seeded = _seed(live_app.app)  # type: ignore[attr-defined]
    return live_app


@pytest.fixture
def new_page(browser: Any) -> Iterator[Any]:
    """Pages in their own contexts. Failed requests are the point of several tests, so the browser's
    console errors for them are allowed; an uncaught error or a CSP violation never is."""
    made: list[tuple[Any, Any, list[str]]] = []

    def make(viewport: dict[str, int] = DESKTOP, scheme: str = "light") -> Any:
        context = browser.new_context(viewport=viewport, color_scheme=scheme)
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("""
          window.__csp = [];
          document.addEventListener("securitypolicyviolation", (e) => window.__csp.push(e.violatedDirective + " " + e.blockedURI));
        """)
        made.append((context, page, errors))
        return page

    yield make
    for context, page, errors in made:
        if not page.is_closed() and page.url.startswith("http"):
            assert page.evaluate("window.__csp || []") == []
        assert [e for e in errors if "Fetch API cannot load" not in e] == []
        context.close()


def _on_top(page: Any, locator: Any) -> None:
    """The control is fully in the window and is what a click at its centre hits."""
    box = locator.bounding_box()
    assert box is not None
    width, height = page.evaluate("[innerWidth, innerHeight]")
    assert box["x"] >= 0 and box["y"] >= 0, box
    assert box["x"] + box["width"] <= width + 0.5 and box["y"] + box["height"] <= height + 0.5, (box, width, height)
    hit = page.evaluate("""([x, y]) => { const el = document.elementFromPoint(x, y); return el && (el.closest('button, a') || el).outerHTML.slice(0, 120); }""",
                        list(_centre(locator)))
    own = locator.evaluate("el => el.outerHTML.slice(0, 120)")
    assert hit == own, (hit, own)


def _check_layout(page: Any, *controls: Any) -> None:
    """At every width: no sideways scroll, and each control fully visible and on top."""
    for width in WIDTHS:
        page.set_viewport_size({"width": width, "height": 800})
        page.wait_for_timeout(50)
        _no_sideways_scroll(page)
        for control in controls:
            control.scroll_into_view_if_needed()
            _on_top(page, control)


# ---- Chromium's preloaded reads: the first load only ----


@pytest.mark.parametrize(("status", "body"), [(403, REFUSED), (401, SIGNED_OUT)], ids=["refused", "signed-out"])
def test_run_details_load_afresh_once_the_error_is_fixed(state_app: LiveApp, new_page: Any, status: int, body: str) -> None:
    run_id = state_app.seeded["run_id"]  # type: ignore[attr-defined]
    page = new_page()

    def refuse(route: Any) -> None:
        route.fulfill(status=status, content_type="application/json", body=body, headers={"cache-control": "no-store"})

    page.route("**/admin/api/**", refuse)
    page.goto(f"{state_app.url}/runs/{run_id}")
    page.get_by_role("heading", name="Act-CI refused this connection" if status == 403 else "Sign in again").wait_for()
    page.wait_for_timeout(300)  # the first load is over: its preloads unused
    page.unroute("**/admin/api/**", refuse)
    page.get_by_role("button", name="Try again").click()
    page.get_by_role("heading", name=re.compile("periscope")).wait_for()
    # Its report and actions load after that, from the server: no old 403 or 401 brings the error back.
    page.wait_for_timeout(1500)
    text = page.locator("body").inner_text()
    assert "refused this connection" not in text
    assert "login has ended" not in text
    assert page.get_by_role("button", name=re.compile("Re-run")).count() > 0


# ---- A page's code that can't load ----


def test_offline_a_page_that_never_loaded_stays_in_the_app_and_loads_once_back(state_app: LiveApp, new_page: Any) -> None:
    page = new_page()
    loads: list[str] = []
    page.on("load", lambda _: loads.append(page.url))
    page.goto(f"{state_app.url}/repos")
    page.get_by_role("heading", name="Repositories", exact=True).wait_for()
    page.context.set_offline(True)
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^API tokens")).click()
    page.get_by_role("heading", name="Can't load this page").wait_for()
    assert "You're offline" in page.get_by_role("alert").inner_text()
    assert page.url == f"{state_app.url}/tokens"
    assert page.title() == "Can't load this page · Act-CI"
    # The app is still there: its sidebar, and no reload.
    assert page.get_by_role("navigation", name="Main").is_visible()
    assert len(loads) == 1
    retry = page.get_by_role("button", name="Try again")
    _check_layout(page, retry)
    page.set_viewport_size(DESKTOP)
    retry.click()  # still offline: the same message
    page.wait_for_timeout(500)
    page.get_by_role("heading", name="Can't load this page").wait_for()
    assert "You're offline" in page.get_by_role("alert").inner_text()
    page.context.set_offline(False)
    page.get_by_role("heading", name="API tokens", exact=True).wait_for()
    assert len(loads) == 1
    assert page.evaluate("sessionStorage.getItem('act-ci:chunk-reload')") is None


def test_a_new_build_reloads_once_for_a_missing_file_and_never_loops(state_app: LiveApp, new_page: Any) -> None:
    page = new_page()
    loads: list[str] = []
    page.on("load", lambda _: loads.append(page.url))
    # An upgrade: the old Tokens file is gone, and the server has another build.
    page.route(re.compile(r".*/assets/Tokens-[^/]+\.js$"), lambda route: route.fulfill(status=404, body=""))

    def other_build(route: Any) -> None:
        if route.request.method == "HEAD":
            route.fulfill(status=200, body="", headers={"X-Act-CI-Build": "a-newer-build"})
        else:
            route.continue_()

    page.route(f"{state_app.url}/", other_build)
    page.goto(f"{state_app.url}/repos")
    page.get_by_role("heading", name="Repositories", exact=True).wait_for()
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^API tokens")).click()
    # One reload for the new build; the file is still missing after it, so it says so and stops.
    page.get_by_text("Act-CI may have been updated").wait_for(timeout=15_000)
    page.wait_for_timeout(500)
    assert len(loads) == 2, loads


# ---- Phone menu ----


def test_the_phone_menu_closes_when_the_window_grows(state_app: LiveApp, new_page: Any) -> None:
    page = new_page(viewport=PHONE)
    page.goto(f"{state_app.url}/repos")
    page.get_by_role("heading", name="Repositories", exact=True).wait_for()
    page.get_by_role("button", name="Menu").click()
    sheet = page.get_by_role("dialog", name="Menu")
    sheet.wait_for()
    page.set_viewport_size({"width": 1280, "height": 800})
    sheet.wait_for(state="detached")
    assert page.evaluate("document.querySelector('main').closest('[inert]') === null")
    # The sidebar works at once: nothing covers it.
    link = page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Activity log"))
    _on_top(page, link)
    link.click(timeout=3000)
    page.get_by_role("heading", name="Activity log", exact=True).wait_for()


# ---- Search ----


def test_search_starts_empty_each_time_it_opens(state_app: LiveApp, new_page: Any) -> None:
    page = new_page()
    page.goto(f"{state_app.url}/repos")
    page.get_by_role("heading", name="Repositories", exact=True).wait_for()
    box = page.get_by_role("combobox", name="Command")
    results = page.get_by_role("listbox", name="Results")
    page.keyboard.press("/")
    every = results.get_by_role("option").count()
    assert every > 5
    box.fill("tokens")
    filtered = results.get_by_role("option").count()
    assert 0 < filtered < every
    page.keyboard.press("Escape")
    box.wait_for(state="detached")
    page.keyboard.press("/")
    assert box.input_value() == ""
    assert results.get_by_role("option").count() == every
    box.fill("tokens")
    page.keyboard.press("Enter")
    page.get_by_role("heading", name="API tokens", exact=True).wait_for()
    page.keyboard.press("Control+K")
    assert box.input_value() == ""
    assert results.get_by_role("option").count() == every


# ---- A token created after leaving its page ----


def test_a_token_created_after_leaving_shows_its_value_once_in_a_dialog(state_app: LiveApp, new_page: Any) -> None:
    page = new_page()
    held: list[Any] = []
    page.route("**/admin/api/tokens", lambda route: held.append(route) if route.request.method == "POST" else route.continue_())
    page.goto(f"{state_app.url}/tokens")
    page.get_by_role("heading", name="API tokens", exact=True).wait_for()
    page.get_by_label("Token name").fill("left-mid-create")
    page.get_by_role("button", name="Create token").click()
    deadline = time.monotonic() + 5
    while not held and time.monotonic() < deadline:
        page.wait_for_timeout(20)
    assert held, "the create request wasn't sent"
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Activity log")).click()
    page.get_by_role("heading", name="Activity log", exact=True).wait_for()
    held[0].continue_()
    dialog = page.get_by_role("dialog", name="Token left-mid-create created")
    dialog.wait_for()
    value = dialog.locator("code").inner_text()
    assert value.startswith("actci_")
    # The dialog says it: no toast on this page.
    page.wait_for_timeout(300)
    assert not [t for t in page.locator(".om-toast").all_inner_texts() if "created" in t]
    assert value not in page.evaluate("JSON.stringify({...localStorage}) + JSON.stringify({...sessionStorage})")
    done = dialog.get_by_role("button", name="Done")
    _check_layout(page, done, dialog.get_by_role("button", name="Copy token"))
    done.click()
    dialog.wait_for(state="detached")
    assert value not in page.content()
    page.get_by_role("heading", name="Activity log", exact=True).wait_for()


# ---- A web page instead of data ----


def test_a_web_page_where_data_was_expected_is_explained_in_plain_words(state_app: LiveApp, new_page: Any) -> None:
    page = new_page()
    page.route("**/admin/api/tokens", lambda route: route.fulfill(
        status=200, content_type="text/html", body="<html><body>Proxy Login</body></html>"))
    page.goto(f"{state_app.url}/tokens")
    alert = page.get_by_role("alert").filter(has_text="web page")
    alert.wait_for(timeout=15_000)
    text = alert.inner_text()
    assert "JSON" not in text and "Unexpected token" not in text and "SyntaxError" not in text
    _check_layout(page, alert.get_by_role("button", name="Try again"))


# ---- Forms ----


def _problem_of(field: Any) -> tuple[str, Any]:
    """The field's problem text (its first aria-describedby target), and that element."""
    assert field.get_attribute("aria-invalid") == "true"
    first = (field.get_attribute("aria-describedby") or "").split()[0]
    note = field.page.locator(f"[id='{first}']")
    return note.inner_text(), note


def test_repository_form_problems_sit_under_their_fields(state_app: LiveApp, new_page: Any) -> None:
    page = new_page()
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    page.goto(f"{state_app.url}/repos")
    page.get_by_role("heading", name="Repositories", exact=True).wait_for()
    form = page.locator("form").filter(has=page.get_by_role("button", name="Save repository"))
    assert form.evaluate("f => f.noValidate")
    name = page.get_by_label("Repository name")
    name.fill("r" * 130)
    page.get_by_label("Git clone URL").fill("https://example.invalid/r.git")
    page.get_by_role("button", name="Save repository").click()
    text, note = _problem_of(name)
    assert text == "Repository names are at most 128 characters; this one has 130."
    assert "Invalid request" not in page.locator("body").inner_text()
    assert not re.search(r"\^\[|\]\{0,127\}", page.locator("body").inner_text())
    # Right under the field, and the field has the focus.
    field_box, note_box = name.bounding_box(), note.bounding_box()
    assert 0 <= note_box["y"] - (field_box["y"] + field_box["height"]) < 40, (field_box, note_box)
    assert page.evaluate("document.activeElement.id") == name.get_attribute("id")
    assert posts == []
    _check_layout(page, name)
    page.set_viewport_size(DESKTOP)

    # Typing clears it; the server's answer about a field goes under that field too.
    name.fill("periscope")
    assert name.get_attribute("aria-invalid") is None
    page.get_by_role("button", name="Save repository").click()
    page.get_by_text("Repository 'periscope' already exists").wait_for()
    text, _ = _problem_of(name)
    assert text == "Repository 'periscope' already exists"
    wait_js(page, "document.activeElement && document.activeElement.getAttribute('aria-invalid') === 'true'")


def test_token_forms_show_the_apps_own_messages(state_app: LiveApp, new_page: Any) -> None:
    page = new_page()
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method in ("POST", "PUT") else None)
    page.goto(f"{state_app.url}/tokens")
    page.get_by_role("heading", name="API tokens", exact=True).wait_for()
    assert page.evaluate("[...document.forms].every(f => f.noValidate)")
    page.get_by_label("Token name").fill("ok-name")
    priority = page.get_by_label("Queue priority", exact=True)
    priority.fill("99")
    page.get_by_role("button", name="Create token").click()
    text, _ = _problem_of(priority)
    assert text == "Queue priority must be a whole number from -10 to 10."
    assert page.evaluate("document.activeElement.id") == "tok-priority"
    # An operator's row: its own form, its problem under the row.
    row_max = page.get_by_label("Max active runs for agent")
    row_max.fill("0")
    page.get_by_role("button", name="Save queue limits for agent").click()
    text, note = _problem_of(row_max)
    assert text.startswith("Max active runs must be a whole number from 1 to")
    assert note.is_visible()
    assert posts == []
    _check_layout(page, page.get_by_role("button", name="Create token"))


def _until(page: Any, cond: Any, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not cond() and time.monotonic() < deadline:
        page.wait_for_timeout(20)
    assert cond()


def test_a_token_answered_while_the_next_page_is_still_loading_is_shown(state_app: LiveApp, new_page: Any) -> None:
    """The answer comes while React Router still loads the next page's code (Tokens is still
    mounted): the value shows in the dialog once that page is up, never only in a card that's gone."""
    page = new_page()
    held_post: list[Any] = []
    held_chunk: list[Any] = []
    page.route("**/admin/api/tokens", lambda r: held_post.append(r) if r.request.method == "POST" else r.continue_())
    page.goto(f"{state_app.url}/tokens")
    page.get_by_role("heading", name="API tokens", exact=True).wait_for()
    page.route(re.compile(r".*/assets/Activity-[^/]+\.js$"), lambda r: held_chunk.append(r))
    page.get_by_label("Token name").fill("mid-transition")
    page.get_by_role("button", name="Create token").click()
    _until(page, lambda: bool(held_post))
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Activity log")).click()
    _until(page, lambda: bool(held_chunk))
    held_post[0].continue_()
    # Shown at once, whatever the router is doing: the page's code is still on its way.
    dialog = page.get_by_role("dialog", name="Token mid-transition created")
    dialog.wait_for()
    for r in held_chunk:
        r.continue_()
    page.get_by_role("heading", name="Activity log", exact=True).wait_for()
    assert dialog.is_visible()
    assert dialog.locator("code").inner_text().startswith("actci_")
    assert not [t for t in page.locator(".om-toast").all_inner_texts() if "created" in t]
    dialog.get_by_role("button", name="Done").click()
    dialog.wait_for(state="detached")


def test_two_late_tokens_are_both_shown_one_after_the_other(state_app: LiveApp, new_page: Any) -> None:
    page = new_page()
    held: list[Any] = []
    page.route("**/admin/api/tokens", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    page.goto(f"{state_app.url}/tokens")
    nav = page.get_by_role("navigation", name="Main")
    for i, name in enumerate(("first-late", "second-late")):
        page.get_by_role("heading", name="API tokens", exact=True).wait_for()
        page.get_by_label("Token name").fill(name)
        page.get_by_role("button", name="Create token").click()
        _until(page, lambda: len(held) == i + 1)
        nav.get_by_role("link", name=re.compile("^Activity log")).click()
        page.get_by_role("heading", name="Activity log", exact=True).wait_for()
        if i == 0:
            nav.get_by_role("link", name=re.compile("^API tokens")).click()
    held[0].continue_()
    first = page.get_by_role("dialog", name="Token first-late created")
    first.wait_for()
    first_value = first.locator("code").inner_text()
    held[1].continue_()
    page.wait_for_timeout(500)
    # The first stays until Done; then the second.
    assert first.is_visible() and first.locator("code").inner_text() == first_value
    assert page.get_by_role("dialog").count() == 1
    first.get_by_role("button", name="Done").click()
    second = page.get_by_role("dialog", name="Token second-late created")
    second.wait_for()
    assert second.locator("code").inner_text().startswith("actci_")
    assert second.locator("code").inner_text() != first_value
    second.get_by_role("button", name="Done").click()
    second.wait_for(state="detached")


def test_unreachable_while_online_loads_by_itself_once_act_ci_answers(state_app: LiveApp, new_page: Any) -> None:
    """The browser stays online; Act-CI doesn't answer for a moment (a restart, a proxy blip)."""
    page = new_page()
    page.goto(f"{state_app.url}/repos")
    page.get_by_role("heading", name="Repositories", exact=True).wait_for()
    chunk = re.compile(r".*/assets/Tokens-[^/]+\.js$")
    root = f"{state_app.url}/"
    page.route(chunk, lambda r: r.abort("connectionrefused"))
    page.route(root, lambda r: r.abort("connectionrefused") if r.request.method == "HEAD" else r.continue_())
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^API tokens")).click()
    page.get_by_role("heading", name="Can't load this page").wait_for()
    page.unroute(chunk)
    page.unroute(root)
    # It said it would load by itself: it does, without a click.
    page.get_by_role("heading", name="API tokens", exact=True).wait_for(timeout=15_000)
