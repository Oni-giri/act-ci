"""ACT-49's pages in a real browser: API tokens, Activity log, Backup, GitHub and Impact.

Each page: its checklist (see FRONTEND_PLAN.md), axe in light and dark, no console errors, and
no sideways page scroll at 390 px (tables scroll inside their own box). Secrets: a new API token
is shown once and is in no browser storage or later response, and is gone after leaving the page;
GitHub tokens and the webhook secret are never sent back, only "saved".

Set ``ACT_CI_SCREENSHOTS_DIR`` to save screenshots of each page (desktop and 390 px, light and
dark).
"""

from __future__ import annotations

import re
import time
from typing import Any

import pytest

from act_ci import github_store as store
from tests.browser.conftest import LiveApp
from tests.browser.test_shell import DESKTOP, PHONE, _PAINTED_JS, _actions_out_of_view, _centre, _axe, grant_clipboard, _no_sideways_scroll, _shot, open_page, wait_js  # noqa: F401

pytestmark = pytest.mark.browser

LONG_NAME = "a-really-long-token-name-for-a-laptop-agent-that-never-ends"
FORK_SHA = "f" * 40
READ_TOKEN = "github_pat_BROWSERreadSECRET0123456789"
STATUS_TOKEN = "github_pat_BROWSERstatusSECRET0123456789"
WEBHOOK_SECRET = "browser-webhook-SECRET-0123456789"

PAGES = {
    "tokens": ("/tokens", "API tokens"),
    "activity": ("/activity", "Activity log"),
    "backup": ("/backup", "Backup"),
    "github": ("/github", "GitHub"),
    "impact": ("/impact", "Impact"),
}


def _seed(app: Any) -> dict[str, Any]:
    from act_ci.models import ApiError, TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    svc, db = app.state.service, app.state.db
    repo = svc.create_repo_admin(
        name="periscope-with-a-very-long-repository-name",
        git_url="https://github.com/example-organisation/periscope-with-a-very-long-repository-name.git",
        credential_type="none",
    )
    svc.create_repo_admin(name="gitlab-repo", git_url="https://gitlab.example/a/b.git",
                          credential_type="none")
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo["name"], ref="main"))
    db.finish_run(run.id, status="passed", exit_code=0)
    meta, _ = svc.create_token(name=LONG_NAME, role="operator")
    svc.set_token_queue_limits_admin(meta["id"], max_active_runs=3, queue_priority=2)
    viewer, _ = svc.create_token(name="reader", role="viewer")
    svc.revoke_token(viewer["id"])
    for i in range(30):
        db.append_audit(source="api" if i % 3 else "mcp", token_id=None, token_name=LONG_NAME,
                        role="operator", action="runs.trigger", repo_name=repo["name"],
                        run_id=run.id if i % 2 else None, result="ok")
    db.append_audit(source="api", token_id=None, token_name="unknown", role=None,
                    action="runs.list", result="error:500")
    try:
        svc.authenticate_bearer("Bearer act_not_a_token", source="api", attempted_action="runs.list")
    except ApiError:
        pass
    store.add_pr_commit(db, repo_id=repo["id"], pr_number=42, head_sha=FORK_SHA,
                        head_ref="feature/<b>bold</b>", base_ref="main",
                        head_repo="stranger/periscope-with-a-very-long-repository-name",
                        is_fork=True, state="awaiting_approval", source="poll")
    store.add_pr_commit(db, repo_id=repo["id"], pr_number=41, head_sha="e" * 40, head_ref="fix",
                        base_ref="main", head_repo="example-organisation/periscope", is_fork=False,
                        state="started", source="poll", run_id=run.id)
    return {"repo": repo, "run_id": run.id, "token_id": meta["id"]}


@pytest.fixture(scope="module")
def admin_app(live_app: LiveApp) -> LiveApp:
    live_app.seeded = _seed(live_app.app)  # type: ignore[attr-defined]
    return live_app


def _open(open_page: Any, url: str, title: str, **kwargs: Any) -> tuple[Any, Any]:
    """open_page, waiting for this page's own heading (exact: other headings contain the title)."""
    page, watch = open_page(url, wait=None, **kwargs)
    page.get_by_role("heading", name=title, exact=True, level=1).wait_for()
    return page, watch


def _expected_422(watch: Any) -> None:
    """The browser logs a refused request (422) to the console; these tests ask for one."""
    watch.errors[:] = [e for e in watch.errors if "status of 422" not in e]


def _api_bodies(page: Any) -> list[str]:
    """Every /admin/api response body the page gets from now on."""
    bodies: list[str] = []

    def keep(response: Any) -> None:
        if "/admin/api/" in response.url:
            try:
                bodies.append(response.text())
            except Exception:  # noqa: BLE001 - a body that went away (navigation) isn't kept anywhere
                pass

    page.on("response", keep)
    return bodies


def _stored(page: Any) -> str:
    """Everything the page could have put in browser storage or history."""
    return page.evaluate("""async () => {
      const dbs = indexedDB.databases ? (await indexedDB.databases()).map((d) => d.name) : [];
      return JSON.stringify([{ ...localStorage }, { ...sessionStorage }, history.state, dbs,
                             document.cookie, await caches.keys().catch(() => [])]);
    }""")


# ---- Every page: axe light and dark, desktop and 390 px ----


@pytest.mark.parametrize("name", list(PAGES))
@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", ["desktop", "phone"])
def test_page_is_accessible_and_fits(admin_app: LiveApp, open_page: Any, name: str, scheme: str,
                                     width: str) -> None:
    path, title = PAGES[name]
    viewport = DESKTOP if width == "desktop" else PHONE
    page, watch = _open(open_page, f"{admin_app.url}{path}", title, viewport=viewport, scheme=scheme)
    page.locator(".om-card").first.wait_for()
    page.wait_for_load_state("networkidle")
    assert page.title() == f"{title} · Act-CI"
    _no_sideways_scroll(page)
    assert _axe(page) == []
    if name == "activity":
        page.get_by_role("radio", name="Event feed").click()
        page.locator(".act-adm-feed").wait_for()
        _no_sideways_scroll(page)
        assert _axe(page) == []
    page.evaluate("window.scrollTo(0, 0)")
    _shot(page, f"{name}-{width}-{scheme}")


def test_sidebar_links_open_the_pages_in_the_app_with_prefetch(admin_app: LiveApp,
                                                                open_page: Any) -> None:
    page, watch = _open(open_page, f"{admin_app.url}/activity", "Activity log")
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url) if "/admin/api/" in r.url else None)
    nav = page.get_by_role("navigation", name="Main")
    link = nav.get_by_role("link", name=re.compile("^API tokens"))
    link.hover()
    wait_js(page, "() => true")
    deadline = time.monotonic() + 5
    while not any(u.endswith("/admin/api/tokens") for u in requests) and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    assert any(u.endswith("/admin/api/tokens") for u in requests), requests
    page.evaluate("window.__sameDocument = true")
    link.click()
    page.get_by_role("heading", name="API tokens").wait_for()
    assert page.evaluate("window.__sameDocument") is True  # no full page load
    assert page.evaluate("document.activeElement.tagName") == "H1"
    for label, title in (("GitHub", "GitHub"), ("Backup", "Backup"), ("Impact", "Impact")):
        nav.get_by_role("link", name=re.compile(f"^{label}")).click()
        page.get_by_role("heading", name=title, exact=True).wait_for()
    assert page.evaluate("window.__sameDocument") is True


# ---- API tokens ----


def test_a_new_token_is_shown_once_copied_and_gone_after_leaving(admin_app: LiveApp, browser: Any,
                                                                 open_page: Any) -> None:
    page, watch = _open(open_page, f"{admin_app.url}/tokens", "API tokens")
    grant_clipboard(page.context, origin=admin_app.url)
    page.get_by_role("row", name=re.compile(LONG_NAME)).wait_for()
    bodies = _api_bodies(page)
    page.get_by_label("Token name").fill("browser-agent")
    page.get_by_role("radio", name="Viewer").check()
    page.get_by_label("Max active runs").first.fill("4")
    page.get_by_label("Queue priority").first.fill("-1")
    page.get_by_role("button", name="Create token").click()
    value_el = page.locator("#new-token-value")
    value_el.wait_for()
    value = value_el.inner_text().strip()
    assert value.startswith("actci_") and len(value) > 30
    assert page.evaluate("document.activeElement.id") == "new-token-title"
    assert page.get_by_label("Token name").input_value() == ""
    # It works as a bearer token, with the limits chosen.
    principal = admin_app.app.state.service.authenticate_bearer(
        f"Bearer {value}", source="api", attempted_action="runs.list")
    assert principal.token_name == "browser-agent" and principal.role == "viewer"
    limits = admin_app.app.state.db.list_token_queue_limits()[principal.token_id]
    assert limits == {"max_active_runs": 4, "queue_priority": -1}

    page.get_by_role("button", name="Copy token").click()
    page.get_by_role("button", name="Copied").wait_for()
    assert page.evaluate("navigator.clipboard.readText()") == value

    # The list was refreshed from the server, without the value.
    page.get_by_role("row", name=re.compile("browser-agent")).wait_for()
    page.wait_for_load_state("networkidle")
    assert len(bodies) >= 2
    assert sum(value in b for b in bodies) == 1  # only the POST's answer
    assert value not in _stored(page)

    # Leave the page (in the app) and come back: it's gone, and no later response has it.
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Activity log")).click()
    page.get_by_role("heading", name="Activity log").wait_for()
    page.go_back()
    page.get_by_role("heading", name="API tokens").wait_for()
    page.get_by_role("row", name=re.compile("browser-agent")).wait_for()
    page.wait_for_load_state("networkidle")
    assert value not in page.content()
    assert sum(value in b for b in bodies) == 1
    assert value not in _stored(page)
    page.reload()
    page.get_by_role("row", name=re.compile("browser-agent")).wait_for()
    assert value not in page.content()


def test_token_columns_queue_limits_and_hold_to_revoke(admin_app: LiveApp, open_page: Any) -> None:
    page, watch = _open(open_page, f"{admin_app.url}/tokens", "API tokens")
    page.locator("table thead th").first.wait_for()  # the heading shows before the tokens load
    headers = page.locator("table thead th").all_inner_texts()
    assert [h.strip() for h in headers] == ["Token", "Role", "Status", "Queue limits", "Last used", "Action"]
    row = page.get_by_role("row", name=re.compile(LONG_NAME))
    assert "Active" in row.inner_text() and "Never" in row.inner_text()
    revoked = page.get_by_role("row", name=re.compile("reader"))
    assert "Revoked" in revoked.inner_text() and revoked.locator("form").count() == 0
    # Queue limits: shown and edited for active operator tokens.
    max_runs = row.get_by_label(f"Max active runs for {LONG_NAME}")
    assert max_runs.input_value() == "3"
    max_runs.fill("7")
    row.get_by_label(f"Queue priority for {LONG_NAME}").fill("-3")
    row.get_by_role("button", name=f"Save queue limits for {LONG_NAME}").click()
    page.get_by_text(f"Queue settings saved for {LONG_NAME}").wait_for()
    token_id = admin_app.seeded["token_id"]  # type: ignore[attr-defined]
    assert admin_app.app.state.db.list_token_queue_limits()[token_id] == {
        "max_active_runs": 7, "queue_priority": -3}
    # A bad value: the app's own message under the row, linked to the field (noValidate, nothing
    # sent), and the typed value stays.
    max_runs.fill("1001")
    # The toast sits above the page (bottom right, as it should): let it go first.
    page.mouse.move(0, 0)
    page.get_by_text(f"Queue settings saved for {LONG_NAME}").wait_for(state="detached", timeout=10_000)
    row.get_by_role("button", name=f"Save queue limits for {LONG_NAME}").click()
    problem = page.get_by_text("Max active runs must be a whole number from 1 to 1000, or blank for no limit.")
    problem.wait_for()
    assert max_runs.get_attribute("aria-invalid") == "true"
    assert problem.get_attribute("id") in (max_runs.get_attribute("aria-describedby") or "").split()
    assert max_runs.input_value() == "1001"

    # Hold to revoke, by keyboard: a short press only asks (focus on Cancel); Esc gives the focus back.
    hold = row.get_by_role("button", name=re.compile("Hold to revoke"))
    hold.focus()
    page.keyboard.down(" ")
    page.wait_for_timeout(300)
    page.keyboard.up(" ")
    question = page.get_by_role("dialog", name=f"Revoke token {LONG_NAME}?")
    question.wait_for()
    wait_js(page, "document.activeElement && document.activeElement.textContent === 'Cancel'")
    page.keyboard.press("Escape")
    question.wait_for(state="detached")
    wait_js(page, "document.activeElement && document.activeElement.classList.contains('om-hold')")
    assert "Active" in row.inner_text()
    # A click asks too (a screen reader's "activate" is a click); Cancel does nothing.
    hold.click()
    question.wait_for()
    question.get_by_role("button", name="Cancel").click()
    question.wait_for(state="detached")
    assert "Active" in row.inner_text()
    # A finished hold asks nothing.
    hold.focus()
    page.keyboard.down(" ")
    page.wait_for_timeout(1600)
    page.keyboard.up(" ")
    page.get_by_text(f"Token {LONG_NAME} revoked").wait_for()
    assert question.count() == 0
    assert "Revoked" in row.inner_text()
    assert next(t for t in admin_app.app.state.db.list_tokens() if t["id"] == token_id)["revoked_at"]


def test_hold_to_revoke_asks_on_a_click_and_a_mouse_hold_does_not(admin_app: LiveApp, open_page: Any) -> None:
    """A plain click (or a screen reader's activate) on a hold button asks in a dialog whose focus
    starts on Cancel; confirming runs the action. A finished mouse hold runs it without asking."""
    svc = admin_app.app.state.service
    svc.create_token(name="click-op", role="operator")
    svc.create_token(name="mouse-op", role="operator")
    page, watch = _open(open_page, f"{admin_app.url}/tokens", "API tokens")
    row = page.get_by_role("row", name=re.compile("click-op"))
    hold = row.get_by_role("button", name="click-op: Hold to revoke", exact=True)
    hold.evaluate("el => el.click()")  # as assistive technology does: no pointer, detail 0
    question = page.get_by_role("dialog", name="Revoke token click-op?")
    question.wait_for()
    assert "It stops working at once" in question.inner_text()
    # Above the table: its Revoke button is what shows there, and no row's action button shows
    # above the backdrop.
    assert page.evaluate(_PAINTED_JS, list(_centre(question.get_by_role("button", name="Revoke")))) == "dialog:Revoke"
    for other in page.locator("td.act-c-act button.om-hold").all():
        assert not page.evaluate(_PAINTED_JS, list(_centre(other))).startswith("BUTTON:")
    assert question.locator(".act-hold-q").evaluate("el => el.scrollWidth <= el.clientWidth")
    wait_js(page, "document.activeElement && document.activeElement.textContent === 'Cancel'")
    assert _axe(page) == []
    question.get_by_role("button", name="Revoke").click()
    page.get_by_text("Token click-op revoked").wait_for()
    assert question.count() == 0
    assert "Revoked" in row.inner_text()

    mouse_row = page.get_by_role("row", name=re.compile("mouse-op"))
    mouse_hold = mouse_row.get_by_role("button", name="mouse-op: Hold to revoke", exact=True)
    # The toast sits above the page (bottom right, as it should): let it go first.
    page.mouse.move(0, 0)
    page.get_by_text("Token click-op revoked").wait_for(state="detached", timeout=10_000)
    mouse_hold.scroll_into_view_if_needed()
    box = mouse_hold.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.get_by_text("Token mouse-op revoked").wait_for()
    page.mouse.up()
    page.wait_for_timeout(300)
    assert page.get_by_role("dialog").count() == 0
    assert "Revoked" in mouse_row.inner_text()


@pytest.mark.parametrize("width", [1280, 1440])
def test_token_and_fork_commit_actions_are_in_view_at_desktop_widths(admin_app: LiveApp, open_page: Any,
                                                                     width: int) -> None:
    """Hold to revoke and Approve and run show without scrolling the table sideways."""
    viewport = {"width": width, "height": 900}
    page, _ = _open(open_page, f"{admin_app.url}/tokens", "API tokens", viewport=viewport)
    tokens = page.get_by_role("region", name="Issued tokens table").locator("table")
    tokens.get_by_role("button", name=re.compile("Hold to revoke")).first.wait_for()
    assert _actions_out_of_view(tokens) == []
    page, _ = _open(open_page, f"{admin_app.url}/github", "GitHub", viewport=viewport)
    waiting = page.get_by_role("region", name="Waiting commits table").locator("table")
    waiting.get_by_role("button", name="Approve and run").first.wait_for()
    assert _actions_out_of_view(waiting) == []
    _no_sideways_scroll(page)


def test_tokens_table_is_cards_at_390px(admin_app: LiveApp, open_page: Any) -> None:
    """On a phone each token is a card: nothing to scroll sideways, its action in view."""
    page, watch = _open(open_page, f"{admin_app.url}/tokens", "API tokens", viewport=PHONE)
    box = page.get_by_role("region", name="Issued tokens table")
    box.wait_for()
    assert box.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert box.locator("tbody tr").first.evaluate("tr => getComputedStyle(tr).display") == "block"
    assert _actions_out_of_view(box.locator("table")) == []
    _no_sideways_scroll(page)


# ---- Activity ----


def test_activity_totals_views_links_and_paging(admin_app: LiveApp, open_page: Any) -> None:
    page, watch = _open(open_page, f"{admin_app.url}/activity?limit=10", "Activity log")
    total = admin_app.app.state.db.count_audit_logs()
    page.get_by_text("Recorded events").wait_for()
    assert page.locator(".om-stat").first.locator(".om-stat-v").inner_text() == str(total)
    rows = page.locator("table tbody tr")
    assert rows.count() == 10
    # Outcomes: allowed, blocked and other.
    first = page.locator("table tbody tr").first
    assert first.locator(".om-st-ret").count() == 1  # the newest is the blocked bearer attempt
    assert page.locator("table .om-st-review").count() == 1  # error:500
    assert page.locator("table .om-st-ok").count() == 8
    # Run links are real links to the run.
    run_id = admin_app.seeded["run_id"]  # type: ignore[attr-defined]
    link = page.locator(f"table a[href='/runs/{run_id}']").first
    assert link.inner_text() == run_id
    # Paging keeps limit and offset in the address.
    page.get_by_role("link", name="Older").click()
    page.wait_for_url(re.compile(r"/activity\?limit=10&offset=10$"))
    page.get_by_text(f"Showing 11–20 of {total}").wait_for()
    page.get_by_role("radio", name="Event feed").click()
    page.wait_for_url(re.compile(r"view=feed"))
    page.locator(".act-adm-feed li").first.wait_for()
    assert page.locator(".act-adm-feed li").count() == 10
    page.reload()
    page.locator(".act-adm-feed").wait_for()
    assert page.get_by_role("radio", name="Event feed").get_attribute("aria-checked") == "true"
    page.go_back()
    page.wait_for_url(re.compile(r"offset=0|limit=10$"))
    page.get_by_text(f"Showing 1–10 of {total}").wait_for()


# ---- Backup ----


def test_backup_page_and_download_form(admin_app: LiveApp, open_page: Any) -> None:
    page, watch = _open(open_page, f"{admin_app.url}/backup", "Backup")
    settings = admin_app.app.state.settings
    page.get_by_text("The backup doesn't include the master key.").wait_for()
    assert "the ACT_CI_MASTER_KEY setting" in page.content()
    key_id = admin_app.app.state.secret_box.key_fingerprint()[:16]
    page.get_by_text(key_id).wait_for()
    assert str(settings.data_dir) in page.content()
    form = page.locator("form[action='/backup/download']")
    assert form.get_attribute("method") == "post"
    wait_js(page,
        "document.querySelector(\"form[action='/backup/download'] input[name=csrf_token]\")?.value.length > 0")
    button = page.get_by_role("button", name="Download backup")
    with page.expect_download() as download:
        button.click()
        page.get_by_role("button", name="A backup is being made…").wait_for()
    assert re.match(r"act-ci-backup-.*\.tar\.gz$", download.value.suggested_filename)
    page.get_by_role("button", name="Download backup").wait_for(timeout=10_000)

    # Another backup being made: the button waits, then comes back.
    gate = admin_app.app.state.backup_gate
    lease = gate.try_start()
    try:
        page.reload()
        page.get_by_role("button", name="A backup is being made…").wait_for()
        assert page.get_by_role("button", name="A backup is being made…").is_disabled()
    finally:
        gate.finish(lease)
    page.get_by_role("button", name="Download backup").wait_for(timeout=10_000)


def test_backup_busy_message_comes_back_from_the_server(admin_app: LiveApp, open_page: Any) -> None:
    gate = admin_app.app.state.backup_gate
    page, watch = _open(open_page, f"{admin_app.url}/backup", "Backup")
    wait_js(page,
        "document.querySelector(\"form[action='/backup/download'] input[name=csrf_token]\")?.value.length > 0")
    lease = gate.try_start()
    try:
        page.get_by_role("button", name="Download backup").click()
        page.wait_for_url(re.compile(r"/backup\?flash="))
        page.get_by_role("alert").filter(has_text="A backup is already being made").wait_for()
    finally:
        gate.finish(lease)


# ---- GitHub ----


def test_github_tokens_and_webhook_secret_are_only_saved(admin_app: LiveApp, open_page: Any) -> None:
    page, watch = _open(open_page, f"{admin_app.url}/github", "GitHub")
    bodies = _api_bodies(page)
    page.get_by_label("Pull request token (read-only)").fill(READ_TOKEN)
    page.get_by_label("Commit status token").fill(STATUS_TOKEN)
    page.get_by_label("Link results to (optional)").fill("https://ci.example.com/")
    page.get_by_role("button", name="Save GitHub tokens").click()
    page.get_by_text("GitHub settings saved").wait_for()
    assert page.get_by_label(re.compile("^Pull request token")).input_value() == ""
    assert page.get_by_label(re.compile("^Commit status token")).input_value() == ""
    assert page.get_by_label("Link results to (optional)").input_value() == "https://ci.example.com"
    assert page.locator(".om-mark.om-l-sec", has_text="saved").count() == 2

    page.get_by_label("Webhook secret").fill(WEBHOOK_SECRET)
    page.get_by_label("Turn the webhook on").check()
    page.get_by_role("button", name="Save webhook").click()
    page.get_by_text("Webhook settings saved").wait_for()
    assert page.get_by_label(re.compile("^Webhook secret")).input_value() == ""
    page.locator(".om-card-h .om-st-ok", has_text="On").wait_for()

    # Blank keeps them.
    page.get_by_role("button", name="Save GitHub tokens").click()
    page.wait_for_load_state("networkidle")
    page.reload()
    page.get_by_role("heading", name="GitHub", exact=True).wait_for()
    page.locator(".om-mark.om-l-sec").nth(2).wait_for()
    assert page.get_by_label(re.compile("^Pull request token")).get_attribute("placeholder") == "Leave blank to keep"
    for secret in (READ_TOKEN, STATUS_TOKEN, WEBHOOK_SECRET):
        assert not any(secret in b for b in bodies)
        assert secret not in page.content()
        assert secret not in _stored(page)
    box = admin_app.app.state.secret_box
    row = store.get_settings(admin_app.app.state.db)
    assert box.decrypt_str(row["encrypted_read_token"]) == READ_TOKEN
    assert box.decrypt_str(row["encrypted_webhook_secret"]) == WEBHOOK_SECRET

    # An error doesn't repeat the value, and the field keeps it.
    page.get_by_label(re.compile("^Pull request token")).fill("not a token")
    page.get_by_role("button", name="Save GitHub tokens").click()
    alert = page.get_by_role("alert").filter(has_text="single token without spaces")
    alert.wait_for()
    _expected_422(watch)
    assert "not a token" not in alert.inner_text()
    assert page.get_by_label(re.compile("^Pull request token")).input_value() == "not a token"


def test_github_repo_settings(admin_app: LiveApp, open_page: Any) -> None:
    repo = admin_app.seeded["repo"]  # type: ignore[attr-defined]
    page, watch = _open(open_page, f"{admin_app.url}/github", "GitHub")
    gitlab = page.get_by_role("row", name=re.compile("gitlab-repo"))
    assert "Not a github.com URL" in gitlab.inner_text()
    assert gitlab.get_by_role("checkbox").first.is_disabled()
    auto = page.get_by_label(f"Run new PR commits for {repo['name']}")
    auto.check()
    page.get_by_label(f"Post results for {repo['name']}").check()
    page.get_by_role("button", name=f"Save GitHub options for {repo['name']}").click()
    page.get_by_text(f"Saved {repo['name']}'s GitHub options").wait_for()
    saved = store.list_repo_settings(admin_app.app.state.db)[repo["id"]]
    assert saved["pr_auto_run"] and saved["post_statuses"]


def test_fork_commit_approval_records_the_approver(admin_app: LiveApp, open_page: Any) -> None:
    page, watch = _open(open_page, f"{admin_app.url}/github", "GitHub")
    waiting = page.get_by_role("region", name="Waiting commits table")
    row = waiting.get_by_role("row", name=re.compile(FORK_SHA[:12]))
    assert row.get_by_title(FORK_SHA).inner_text() == FORK_SHA[:12]
    # The branch name is a stranger's text: shown as text.
    assert "feature/<b>bold</b>" in row.inner_text()
    assert row.locator("b").count() == 0
    assert "stranger/periscope-with-a-very-long-repository-name" in row.inner_text()
    commit = next(c for c in store.list_pr_commits(admin_app.app.state.db) if c["head_sha"] == FORK_SHA)
    # The name is required.
    row.get_by_role("button", name="Approve and run").click()
    assert row.get_by_role("textbox").evaluate("el => el.validity.valueMissing")
    row.get_by_role("textbox").fill("Browser Admin")
    row.get_by_role("button", name="Approve and run").click()
    page.wait_for_url(re.compile(r"/runs/run_"))
    approved = store.get_pr_commit(admin_app.app.state.db, commit["id"])
    assert approved["state"] == "approved" and approved["approved_by"] == "Browser Admin"
    assert page.url.endswith(f"/runs/{approved['run_id']}")
    page.goto(f"{admin_app.url}/github")
    recent = page.get_by_role("region", name="Recent commits table")
    recent_row = recent.get_by_role("row", name=re.compile(FORK_SHA[:12]))
    assert "Browser Admin" in recent_row.inner_text() and "approved" in recent_row.inner_text()
    assert recent_row.get_by_role("link").get_attribute("href") == f"/runs/{approved['run_id']}"
    page.get_by_text("Nothing waiting.").wait_for()


# ---- Impact ----


def test_impact_period_settings_and_estimate(admin_app: LiveApp, open_page: Any) -> None:
    repo = admin_app.seeded["repo"]  # type: ignore[attr-defined]
    page, watch = _open(open_page, f"{admin_app.url}/impact", "Impact")
    page.get_by_role("heading", name="Queue and capacity").wait_for()
    assert page.get_by_label("Last").input_value() == "30"
    page.get_by_label("Last").select_option("7")
    page.wait_for_url(re.compile(r"/impact\?days=7$"))
    page.get_by_text("Showing the last 7 days.").wait_for()
    from act_ci import insights

    started = insights.impact_summary(admin_app.app.state.db, admin_app.app.state.settings, days=7,
                                      slot_count=1)["waits"]["runs"]
    assert page.get_by_role("row", name=re.compile("Runs started")).inner_text().split() == ["Runs", "started", str(started)]
    page.get_by_text("Set a rate and choose the repositories").wait_for()
    page.get_by_label("GitHub rate (US dollars per minute)").fill("abc")
    page.get_by_role("button", name="Save settings").click()
    page.get_by_role("alert").filter(has_text="The rate must be a number").wait_for()
    _expected_422(watch)
    assert page.get_by_label("GitHub rate (US dollars per minute)").input_value() == "abc"
    page.get_by_label("GitHub rate (US dollars per minute)").fill("$0.008")
    page.get_by_label(repo["name"]).check()
    page.get_by_role("button", name="Save settings").click()
    page.get_by_text("Settings saved").wait_for()
    assert page.get_by_label("GitHub rate (US dollars per minute)").input_value() == "0.008"
    page.locator(".act-adm-cost").wait_for()
    assert page.locator(".act-adm-cost").inner_text() == "$0.00"
    assert "at $0.008 per minute" in page.content()
    assert page.url.endswith("/impact?days=7")
    page.go_back()
    page.wait_for_url(re.compile(r"/impact$"))
    assert page.get_by_label("Last").input_value() == "30"


# ---- Review fixes ----


def test_the_new_token_is_gone_after_a_full_page_load_and_back(admin_app: LiveApp,
                                                                open_page: Any) -> None:
    page, _ = _open(open_page, f"{admin_app.url}/tokens", "API tokens")
    page.get_by_label("Token name").fill("bfcache-agent")
    page.get_by_role("button", name="Create token").click()
    value = page.locator("#new-token-value").inner_text().strip()
    assert value.startswith("actci_")
    # A full page load (every sidebar page is an app page now, so load one by URL), then Back
    # (the back/forward cache).
    page.goto(f"{admin_app.url}/runs")
    page.get_by_role("heading", name="Workflow runs").wait_for()
    page.go_back()
    page.get_by_role("heading", name="API tokens", exact=True).wait_for()
    page.get_by_role("row", name=re.compile("bfcache-agent")).wait_for()
    assert page.locator("#new-token-value").count() == 0
    assert value not in page.content()
    # In-app: once another page shows, Back doesn't bring the token back either.
    page.get_by_label("Token name").fill("in-app-agent")
    page.get_by_role("button", name="Create token").click()
    value = page.locator("#new-token-value").inner_text().strip()
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Runs")).click()
    page.get_by_role("heading", name="Workflow runs").wait_for()
    page.go_back()
    page.get_by_role("row", name=re.compile("in-app-agent")).wait_for()
    assert page.locator("#new-token-value").count() == 0
    assert value not in page.content()


def test_focus_stays_in_the_row_after_token_actions(admin_app: LiveApp, open_page: Any) -> None:
    svc = admin_app.app.state.service
    meta, _ = svc.create_token(name="focus-op", role="operator")
    page, watch = _open(open_page, f"{admin_app.url}/tokens", "API tokens")
    row = page.get_by_role("row", name=re.compile("focus-op"))
    row.get_by_label("Queue priority for focus-op").fill("5")
    row.get_by_label("Queue priority for focus-op").press("Enter")
    page.get_by_text("Queue settings saved for focus-op").wait_for()
    assert page.evaluate("document.activeElement.getAttribute('aria-label') || document.activeElement.title") in (
        "Queue priority", "Save queue limits for focus-op")
    assert row.get_by_label("Queue priority for focus-op").input_value() == "5"
    hold = row.get_by_role("button", name="focus-op: Hold to revoke", exact=True)
    assert hold.evaluate("el => document.getElementById(el.getAttribute('aria-describedby')).textContent") == (
        "Press and hold Space or Enter")
    hold.focus()
    page.keyboard.down("Enter")
    page.wait_for_timeout(1600)
    page.keyboard.up("Enter")
    page.get_by_text("Token focus-op revoked").wait_for()
    wait_js(page, "document.activeElement && document.activeElement.textContent === 'Revoked'")
    # Errors are shown in their own row.
    other, _ = svc.create_token(name="err-op", role="operator")
    page.reload()
    err_row = page.get_by_role("row", name=re.compile("err-op"))
    err_row.get_by_label("Max active runs for err-op").fill("1.5")
    err_row.get_by_role("button", name="Save queue limits for err-op").click()
    problem = page.get_by_text(re.compile("^Max active runs must be a whole number"))
    problem.wait_for()
    assert problem.count() == 1
    # The field with the problem takes the focus.
    wait_js(page, "document.activeElement && document.activeElement.getAttribute('aria-invalid') === 'true'")


def test_activity_past_the_end_links_back(admin_app: LiveApp, open_page: Any) -> None:
    page, _ = _open(open_page, f"{admin_app.url}/activity?offset=100000", "Activity log")
    total = admin_app.app.state.db.count_audit_logs()
    page.get_by_text(f"Nothing this far back: the log has {total} entries.").wait_for()
    page.get_by_role("link", name="Newest entries").click()
    page.wait_for_url(f"{admin_app.url}/activity")
    page.locator("table tbody tr").first.wait_for()
    # Paging to the last page by keyboard: focus never falls to the page's top.
    page.goto(f"{admin_app.url}/activity?limit=10")
    page.locator("table tbody tr").first.wait_for()
    assert page.get_by_role("link", name="Newer").count() == 0
    older = page.get_by_role("link", name="Older")
    older.focus()
    page.keyboard.press("Enter")
    page.get_by_text(re.compile(r"Showing 11–20 of")).wait_for()
    newer = page.get_by_role("link", name="Newer")
    newer.focus()
    page.keyboard.press("Enter")
    page.get_by_text(re.compile(r"Showing 1–10 of")).wait_for()
    wait_js(page, "document.activeElement && document.activeElement !== document.body")


def test_backup_form_gets_a_fresh_token_and_the_error_can_be_dismissed(admin_app: LiveApp,
                                                                       open_page: Any) -> None:
    page, _ = _open(open_page, f"{admin_app.url}/backup", "Backup")
    # A token from a page left open too long: the form still works.
    page.locator("form[action='/backup/download'] input[name=csrf_token]").evaluate(
        "el => { el.value = 'expired-token'; }")
    with page.expect_download() as download:
        page.get_by_role("button", name="Download backup").click()
    assert download.value.suggested_filename.endswith(".tar.gz")
    page.get_by_role("status").filter(has_text="The backup is made").wait_for(timeout=10_000)
    # The server's error comes back in the address: shown once, dismissable, then gone from it.
    page.goto(f"{admin_app.url}/backup?flash=The+backup+failed%3A+disk+full")
    alert = page.get_by_role("alert").filter(has_text="The backup failed: disk full")
    alert.wait_for()
    page.wait_for_url(f"{admin_app.url}/backup")
    alert.get_by_role("button", name="Dismiss").click()
    assert page.get_by_role("alert").filter(has_text="disk full").count() == 0


def test_github_secret_fields_ask_password_managers_to_stay_away(admin_app: LiveApp,
                                                                  open_page: Any) -> None:
    page, _ = _open(open_page, f"{admin_app.url}/github", "GitHub")
    for field in ("read_token", "status_token", "webhook_secret"):
        el = page.locator(f"input[name={field}]")
        assert el.get_attribute("type") == "password"
        assert el.get_attribute("autocomplete") == "new-password"
        assert el.get_attribute("data-lpignore") == "true"


def test_revoke_and_approve_by_keyboard_keep_the_focus_or_hand_it_to_the_heading(
        admin_app: LiveApp, open_page: Any) -> None:
    """Hold to revoke and Approve and run, by keyboard: the pressed button keeps the focus while the
    server answers (never `disabled`, which sends it to the page itself in Chromium); a revoked token
    hands it to its row's new status, and a row that goes hands it to its section's heading."""
    svc, db = admin_app.app.state.service, admin_app.app.state.db
    repo = admin_app.seeded["repo"]  # type: ignore[attr-defined]
    svc.create_token(name="kbd-op", role="operator")
    page, watch = _open(open_page, f"{admin_app.url}/tokens", "API tokens")
    row = page.get_by_role("row", name=re.compile("kbd-op"))
    hold = row.get_by_role("button", name="kbd-op: Hold to revoke", exact=True)
    hold.focus()
    page.keyboard.down("Space")
    page.wait_for_timeout(1500)
    page.keyboard.up("Space")
    page.get_by_text("Token kbd-op revoked").wait_for()
    wait_js(page,
        "() => { const el = document.activeElement; return el && el.textContent === 'Revoked'"
        " && el.closest('tr').textContent.includes('kbd-op'); }")

    # A fork commit closed elsewhere while the page is open: approving it by keyboard is refused,
    # its row goes with the refresh, and the focus moves to the section's heading.
    sha = "7" * 40
    store.add_pr_commit(db, repo_id=repo["id"], pr_number=77, head_sha=sha, head_ref="kbd", base_ref="main",
                        head_repo="stranger/kbd", is_fork=True, state="awaiting_approval", source="poll")
    page, watch = _open(open_page, f"{admin_app.url}/github", "GitHub")
    waiting = page.get_by_role("region", name="Waiting commits table")
    commit_row = waiting.get_by_role("row", name=re.compile(sha[:12]))
    commit_row.get_by_role("textbox").focus()
    page.keyboard.type("Keyboard Admin")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.textContent") == "Approve and run"
    store.close_prs(db, repo["id"], pr_number=77)
    page.keyboard.press("Enter")
    wait_js(page, "() => document.activeElement && document.activeElement.id === 'waiting-title'")
    assert commit_row.count() == 0
    assert page.evaluate("document.activeElement.textContent") == "Fork commits waiting for approval"
    watch.errors[:] = [e for e in watch.errors if "status of 4" not in e]
