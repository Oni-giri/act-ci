"""The Repositories, Limits and Schedules pages (ACT-48) in a real browser.

Every page: axe (no serious or critical violations) in light and dark, no console errors or React
warnings, no sideways scroll at 390 px. The flows: add with secrets and a credential (nothing kept
in browser storage, the query cache or anywhere in the page's memory), a failed save keeps what
was typed, edit through ``?edit=``, discard edits, hold to remove by keyboard, the Git connection,
Run HEAD, limits (set, clear, Use suggestion) and schedules (add, edit, remove).

Set ``ACT_CI_SCREENSHOTS_DIR`` to also save screenshots (desktop and 390 px, light and dark).
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.browser.conftest import LiveApp
from tests.browser.test_shell import (  # noqa: F401 - open_page is a fixture
    wait_js,
    DESKTOP,
    PHONE,
    _PAINTED_JS,
    _actions_out_of_view,
    _axe,
    _centre,
    _no_sideways_scroll,
    _shot,
    browser_name_of,
    open_page,
)

pytestmark = pytest.mark.browser

SECRET = "browser-s3cr3t-value-never-kept"
TOKEN = "github_pat_BROWSERNEVERKEPT0123456789"
WF = ".github/workflows/ci.yml"


def _seed(app: Any) -> dict[str, int]:
    """Two repositories (one with secrets, a token and limits), measured runs for a suggestion,
    and a schedule with a last run."""
    from act_ci import schedules
    from act_ci.dep_cache import MIB
    from act_ci.cgroup_ctl import MEASUREMENT_SOURCE_CGROUP_V2
    from act_ci.models import TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    svc, db = app.state.service, app.state.db
    if db.get_repo_by_name("pier"):
        return {"pier": db.get_repo_by_name("pier")["id"]}
    pier = svc.create_repo_admin(
        name="pier", git_url="https://example.invalid/pier.git", credential_type="token",
        credential_value="github_pat_seeded_token_value",
        secrets_dict={"NPM_TOKEN": "seeded-secret", "DEPLOY_KEY": "seeded-deploy"},
        default_branch_secret_keys=["DEPLOY_KEY"],
    )
    db.set_repo_queue_limits(pier["id"], max_active_runs=2, queue_priority=3)
    svc.create_repo_admin(name="harbor", git_url="https://example.invalid/harbor.git", credential_type="none")
    db.set_workflow_resource_limit(pier["id"], WF, ram_mb=1024, cpus=None)
    for i in range(10):
        run_id = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="pier", ref="main", workflow=WF)).id
        db.finish_run(run_id, status="passed", exit_code=0)
        db.upsert_run_resources(run_id, peak_ram_bytes=(900 + i) * MIB, measurement_source=MEASUREMENT_SOURCE_CGROUP_V2)
    schedules.create_schedule_admin(svc, pier["id"], cron="0 3 * * *", ref="main")
    return {"pier": pier["id"]}


@pytest.fixture(scope="module")
def repo_app(live_app: LiveApp) -> LiveApp:
    _seed(live_app.app)
    return live_app


def _ids(app: LiveApp) -> dict[str, int]:
    return _seed(app.app)


def _heap_text(page: Any) -> str | None:
    """The page's JavaScript memory after a garbage collection, as a heap snapshot's text. Only
    Chromium has heap snapshots (``None`` elsewhere; CI runs these tests in Chromium too)."""
    if browser_name_of(page) != "chromium":
        return None
    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send("HeapProfiler.enable")
        cdp.send("HeapProfiler.collectGarbage")
        chunks: list[str] = []
        cdp.on("HeapProfiler.addHeapSnapshotChunk", lambda e: chunks.append(e["chunk"]))
        cdp.send("HeapProfiler.takeHeapSnapshot", {"reportProgress": False})
        return "".join(chunks)
    finally:
        cdp.detach()


def _no_secret_anywhere(page: Any, *secrets: str) -> None:
    """Not in localStorage, sessionStorage, IndexedDB, Cache Storage or cookies; and, after a
    garbage collection, nowhere in the page's JavaScript memory (the query and mutation caches
    included)."""
    stored = page.evaluate("""async () => {
      const dbs = indexedDB.databases ? (await indexedDB.databases()).map((d) => d.name) : [];
      const caches_ = self.caches ? await caches.keys() : [];
      return JSON.stringify([{ ...localStorage }, { ...sessionStorage }, document.cookie, dbs, caches_]);
    }""")
    heap = _heap_text(page)
    assert heap is None or len(heap) > 100_000  # a real snapshot
    for secret in secrets:
        assert secret not in stored
        assert heap is None or secret not in heap, f"{secret[:6]}… is still in the page's memory"


def _expect_refusals(watch: Any, *statuses: int) -> None:
    """The browser logs a refused request (422, 404) as a console error: expected here, so leave
    those out of the console check, and nothing else."""
    marks = tuple(f"status of {s} " for s in statuses)
    watch.errors[:] = [e for e in watch.errors if not (e.startswith("error: Failed to load resource") and any(m in e for m in marks))]


FOCUSED_JS = ("() => { const el = document.activeElement;"
              " return el ? `${el.tagName}:${(el.getAttribute('aria-label') || el.textContent || '').trim()}` : 'none'; }")


def _focused(page: Any) -> str:
    """The focused element, as "TAG:accessible text" ("BODY:" when the focus was lost)."""
    return page.evaluate(FOCUSED_JS)


def _expect_focus(page: Any, expected: str) -> None:
    """Wait until the focus is on ``expected`` ("TAG:accessible text"): the app moves it after
    rendering, which some engines finish a frame later."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout  # Level 1 has no Playwright

    try:
        wait_js(page, f"(expected) => ({FOCUSED_JS})() === expected", arg=expected, timeout=5000)
    except PlaywrightTimeout:
        assert _focused(page) == expected


def _hold(locator: Any) -> None:
    """Hold to confirm, by keyboard (Space down for 1.5 s)."""
    locator.focus()
    locator.page.keyboard.down("Space")
    locator.page.wait_for_timeout(1500)
    locator.page.keyboard.up("Space")


# ---- Repositories ----


def test_repositories_page(repo_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{repo_app.url}/repos", wait="Add repository")
    page.get_by_role("region", name="Configured repositories table").wait_for()
    assert page.title() == "Repositories · Act-CI"
    slots = page.get_by_role("list", name="Runner slots").get_by_role("listitem")
    assert slots.count() >= 1 and "Runner off" in slots.first.inner_text()
    assert "Not connected" in page.locator("section", has_text="Git account connection").first.inner_text()
    table = page.get_by_role("region", name="Configured repositories table")
    rows = table.locator("tbody tr")
    assert rows.count() == 2
    pier = rows.filter(has_text="pier")
    text = pier.inner_text()
    assert "2 key(s) · 1 default branch only" in text and "max 2" in text and "priority +3" in text
    assert "seeded-secret" not in page.content() and "github_pat_seeded" not in page.content()
    # The Docker switch only when the server allows it (it doesn't here).
    assert page.get_by_text("Allow Docker inside workflow jobs").count() == 0
    _no_sideways_scroll(page)
    assert _axe(page) == []
    _shot(page, "repos-desktop-light")
    page.evaluate("document.documentElement.setAttribute('data-theme', 'dark')")
    assert _axe(page) == []
    _shot(page, "repos-desktop-dark")


@pytest.mark.parametrize("width", [1280, 1440])
def test_repository_actions_and_names_are_in_view_at_desktop_widths(repo_app: LiveApp, open_page: Any,
                                                                    width: int) -> None:
    """The actions column stays in view (the columns between scroll under it), and each row's name
    and clone URL show beside it."""
    page, _ = open_page(f"{repo_app.url}/repos", viewport={"width": width, "height": 900}, wait="Add repository")
    table = page.get_by_role("region", name="Configured repositories table").locator("table")
    table.get_by_role("button", name="Run HEAD of pier").wait_for()
    assert _actions_out_of_view(table) == []
    end = table.locator("td.act-end").first.bounding_box()
    name = table.locator("tbody tr").first.locator("td").first.bounding_box()
    assert end and name and name["x"] + name["width"] <= end["x"]
    # Scrolled to its end, the actions don't move.
    before = end["x"]
    table.evaluate("t => { t.parentElement.scrollLeft = t.parentElement.scrollWidth; }")
    after = table.locator("td.act-end").first.bounding_box()
    assert after and abs(after["x"] - before) < 1
    _no_sideways_scroll(page)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_repositories_at_390px(repo_app: LiveApp, open_page: Any, theme: str) -> None:
    page, _ = open_page(f"{repo_app.url}/repos?edit={_ids(repo_app)['pier']}", viewport=PHONE, theme=theme,
                        wait="Edit repository · pier")
    _no_sideways_scroll(page)
    # The table scrolls inside its own box.
    region = page.get_by_role("region", name="Configured repositories table")
    assert region.evaluate("el => el.scrollWidth > el.clientWidth")
    assert _axe(page) == []
    _shot(page, f"repos-phone-{theme}")


def test_add_a_repository_keeps_nothing_secret(repo_app: LiveApp, open_page: Any) -> None:
    page, watch = open_page(f"{repo_app.url}/repos", wait="Add repository")
    form = page.locator("section", has=page.get_by_role("heading", name="Add repository"))
    form.get_by_label("Repository name").fill("lighthouse")
    form.get_by_label("Git clone URL").fill("https://example.invalid/lighthouse.git")
    form.get_by_label("Per-repo HTTPS token").check()
    form.get_by_label("Credential secret").fill(TOKEN)
    # A bad line first: refused, with nothing typed lost or repeated.
    form.get_by_label("Workflow secrets").fill(f"API_KEY={SECRET}\n{SECRET}")
    form.get_by_role("button", name="Save repository").click()
    alert = form.get_by_role("alert")
    alert.wait_for()
    assert "Workflow secrets, line 2: expected KEY=VALUE" in alert.inner_text()
    assert SECRET not in alert.inner_text()
    assert form.get_by_label("Credential secret").input_value() == TOKEN
    assert form.get_by_label("Workflow secrets").input_value() == f"API_KEY={SECRET}\n{SECRET}"
    assert form.get_by_label("Repository name").input_value() == "lighthouse"
    # The memory check below can see a secret: while it's typed, it's there.
    heap = _heap_text(page)
    assert heap is None or TOKEN in heap
    # Fixed: saved, and the form is empty again.
    form.get_by_label("Workflow secrets").fill(f"API_KEY={SECRET}")
    form.get_by_role("button", name="Save repository").click()
    page.get_by_text("Repository saved").wait_for()
    page.get_by_role("region", name="Configured repositories table").locator("tr", has_text="lighthouse").wait_for()
    assert form.get_by_label("Credential secret").input_value() == ""
    assert form.get_by_label("Workflow secrets").input_value() == ""
    row = repo_app.app.state.db.get_repo_by_name("lighthouse")
    svc = repo_app.app.state.service
    assert svc.secret_box.decrypt_dict(row["encrypted_secrets"]) == {"API_KEY": SECRET}
    assert svc.secret_box.decrypt_str(row["encrypted_credential"]) == TOKEN
    _no_secret_anywhere(page, SECRET, TOKEN)
    _expect_refusals(watch, 422)


def test_edit_discard_and_keep_the_saved_credential(repo_app: LiveApp, open_page: Any) -> None:
    pier = _ids(repo_app)["pier"]
    page, _ = open_page(f"{repo_app.url}/repos", wait="Add repository")
    table = page.get_by_role("region", name="Configured repositories table")
    # Edit is a real link, handled in the app (no full load), and focus goes to the form.
    page.evaluate("window.__sameDocument = true")
    table.get_by_role("link", name="Edit pier").click()
    page.wait_for_url(f"{repo_app.url}/repos?edit={pier}")
    heading = page.get_by_role("heading", name="Edit repository · pier")
    heading.wait_for()
    assert page.evaluate("window.__sameDocument") is True
    assert heading.evaluate("el => el === document.activeElement")
    form = page.locator("section", has=heading)
    assert form.get_by_label("Credential secret").get_attribute("placeholder") == "Leave blank to keep existing encrypted credential"
    assert "Stored keys: DEPLOY_KEY, NPM_TOKEN." in form.inner_text()
    assert form.get_by_role("switch", name="Replace existing secrets").count() == 1
    assert form.get_by_role("checkbox", name="DEPLOY_KEY").is_checked()
    # Discard edits.
    form.get_by_label("Queue priority").fill("9")
    form.get_by_role("link", name="Discard edits").click()
    page.get_by_role("heading", name="Add repository").wait_for()
    assert page.url == f"{repo_app.url}/repos"
    # The focus goes to the add form, never to the page itself.
    _expect_focus(page, "H2:Add repository")
    # Edit again from the table and save a change, by keyboard: the credential and secrets stay,
    # and the focus moves to the add form.
    table.get_by_role("link", name="Edit pier").click()
    heading.wait_for()
    _expect_focus(page, "H2:Edit repository · pier")
    form = page.locator("section", has=heading)
    form.get_by_label("Queue priority").fill("4")
    form.get_by_label("Workflow secrets").fill("EXTRA=1")
    form.get_by_role("button", name="Save changes").focus()
    page.keyboard.press("Enter")
    page.get_by_role("heading", name="Add repository").wait_for()
    page.get_by_text("Repository updated").wait_for()
    _expect_focus(page, "H2:Add repository")
    row = repo_app.app.state.db.get_repo_by_name("pier")
    svc = repo_app.app.state.service
    assert row["queue_priority"] == 4
    assert svc.secret_box.decrypt_str(row["encrypted_credential"]) == "github_pat_seeded_token_value"
    assert set(svc.secret_box.decrypt_dict(row["encrypted_secrets"])) == {"NPM_TOKEN", "DEPLOY_KEY", "EXTRA"}


def test_git_connection_and_hold_to_remove(repo_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{repo_app.url}/repos", wait="Git account connection")
    card = page.locator("section", has=page.get_by_role("heading", name="Git account connection"))
    card.get_by_label("Token or private key").fill(TOKEN)
    card.get_by_role("button", name="Save Git connection").click()
    card.get_by_text("Connected · token").wait_for()
    # The button that was busy while saving kept the focus.
    _expect_focus(page, "BUTTON:Save Git connection")
    assert card.get_by_label("Token or private key").input_value() == ""
    assert card.get_by_label("Token or private key").get_attribute("placeholder") == "Leave blank to keep the saved credential"
    # Disconnect appears once connected.
    card.get_by_label("Credential type").select_option("none")
    card.get_by_role("button", name="Disconnect").click()
    card.get_by_text("Not connected").wait_for()
    # Hold to remove, by keyboard; a short press only asks.
    svc = repo_app.app.state.service
    svc.create_repo_admin(name="zz-remove-me", git_url="https://example.invalid/x.git", credential_type="none")
    page.reload()
    row = page.get_by_role("region", name="Configured repositories table").locator("tr", has_text="zz-remove-me")
    hold = row.get_by_role("button", name="Hold to remove zz-remove-me", exact=True)
    hold.focus()
    page.keyboard.press("Space")
    question = page.get_by_role("dialog", name="Remove zz-remove-me?")
    question.wait_for()
    _expect_focus(page, "BUTTON:Cancel")
    page.keyboard.press("Escape")
    question.wait_for(state="detached")
    assert repo_app.app.state.db.get_repo_by_name("zz-remove-me") is not None
    _hold(hold)
    assert question.count() == 0
    row.wait_for(state="detached")
    assert repo_app.app.state.db.get_repo_by_name("zz-remove-me") is None
    page.get_by_text("Repository removed").wait_for()
    # Its row is gone: the focus is on the table's heading.
    _expect_focus(page, "H2:Configured repositories")
    _no_secret_anywhere(page, TOKEN)


def test_clear_the_dependency_cache_keeps_the_focus(repo_app: LiveApp, open_page: Any, tmp_path: Any) -> None:
    from act_ci.dep_cache import MIB, DependencyCache

    worker = repo_app.app.state.worker
    off = worker.dep_cache
    worker.dep_cache = DependencyCache(tmp_path / "dep-cache", 10 * MIB)  # the live app has it off
    try:
        page, _ = open_page(f"{repo_app.url}/repos", wait="Dependency cache")
        hold = page.get_by_role("button", name="Hold to clear cache")
        _hold(hold)
        page.get_by_text(re.compile(r"^Cleared .* from the dependency cache$")).wait_for()
        # The same button, busy then back: the focus never left it.
        _expect_focus(page, "BUTTON:Hold to clear cache")
    finally:
        worker.dep_cache = off


def test_run_head_opens_the_run(repo_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{repo_app.url}/repos", wait="Add repository")
    page.get_by_role("button", name="Run HEAD of harbor").click()
    page.wait_for_url(re.compile(r"/runs/[^/?]+$"))
    run_id = page.url.rsplit("/", 1)[1]
    run = repo_app.app.state.db.get_run(run_id)
    assert run["repo_name"] == "harbor" and run["requested_ref"] == "HEAD"


# ---- Limits ----


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("viewport", ["desktop", "phone"])
def test_limits_page(repo_app: LiveApp, open_page: Any, theme: str, viewport: str) -> None:
    pier = _ids(repo_app)["pier"]
    page, _ = open_page(f"{repo_app.url}/repos/{pier}/limits", viewport=PHONE if viewport == "phone" else DESKTOP,
                        theme=theme, wait="Limits · pier")
    page.get_by_role("region", name="Suggested RAM limits table").wait_for()
    assert page.title() == "Limits · pier · Act-CI"
    assert "Not enforced" in page.inner_text("main")
    suggestions = page.get_by_role("region", name="Suggested RAM limits table")
    assert "needs" not in suggestions.inner_text()
    _no_sideways_scroll(page)
    assert _axe(page) == []
    _shot(page, f"limits-{viewport}-{theme}")


def test_limits_set_clear_and_use(repo_app: LiveApp, open_page: Any) -> None:
    pier = _ids(repo_app)["pier"]
    page, watch = open_page(f"{repo_app.url}/repos/{pier}/limits", wait="Limits · pier")
    defaults = page.locator("section", has=page.get_by_role("heading", name="Repository defaults"))
    defaults.get_by_label("RAM (MB)").fill("2048")
    defaults.get_by_label("CPUs").fill("1.5")
    defaults.get_by_role("button", name="Save repository defaults").click()
    page.get_by_text("Limits saved").wait_for()
    _expect_focus(page, "BUTTON:Save repository defaults")
    row = repo_app.app.state.db.get_repo_by_name("pier")
    assert (row["default_ram_mb"], row["default_cpus"]) == (2048, 1.5)
    # Too much for... nothing (no budget here), too little: the server's message.
    defaults.get_by_label("RAM (MB)").fill("10")
    defaults.get_by_role("button", name="Save repository defaults").click()
    defaults.get_by_role("alert").wait_for()
    assert "between 64" in defaults.get_by_role("alert").inner_text()
    assert defaults.get_by_label("RAM (MB)").input_value() == "10"
    # Use the suggestion for the workflow, then clear the workflow's limits.
    suggestions = page.get_by_role("region", name="Suggested RAM limits table")
    use = suggestions.get_by_role("button", name=re.compile(r"^Use \d+ MB for \.github\/workflows\/ci\.yml, push$"))
    use.focus()
    page.keyboard.press("Enter")
    page.get_by_text(re.compile(r"Saved \d+ MB RAM for \.github/workflows/ci\.yml")).wait_for()
    suggestions.get_by_text("Already set").wait_for()
    _expect_focus(page, "H2:Suggested RAM limits")
    workflows = page.get_by_role("region", name="Workflow limits table")
    workflows.get_by_role("button", name=f"Clear {WF}").click()
    workflows.wait_for(state="detached")
    _expect_focus(page, "H2:Workflow limits")
    assert page.get_by_text("0 set").count() == 1
    _expect_refusals(watch, 422)


# ---- Schedules ----


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("viewport", ["desktop", "phone"])
def test_schedules_page(repo_app: LiveApp, open_page: Any, theme: str, viewport: str) -> None:
    pier = _ids(repo_app)["pier"]
    page, _ = open_page(f"{repo_app.url}/repos/{pier}/schedules", viewport=PHONE if viewport == "phone" else DESKTOP,
                        theme=theme, wait="Schedules · pier")
    table = page.get_by_role("region", name="Schedules table")
    assert re.search(r"\d{4}-\d\d-\d\d 03:00 UTC", table.inner_text())
    _no_sideways_scroll(page)
    assert _axe(page) == []
    _shot(page, f"schedules-{viewport}-{theme}")


def test_schedules_add_edit_remove(repo_app: LiveApp, open_page: Any) -> None:
    pier = _ids(repo_app)["pier"]
    page, watch = open_page(f"{repo_app.url}/repos/{pier}/schedules", wait="Schedules · pier")
    add = page.get_by_role("form", name="Add schedule")
    add.get_by_label("Cron (UTC)").fill("* * * * *")
    add.get_by_role("button", name="Add schedule").click()
    add.get_by_role("alert").wait_for()
    assert "10 minutes" in add.get_by_role("alert").inner_text()
    assert add.get_by_label("Cron (UTC)").input_value() == "* * * * *"
    add.get_by_label("Cron (UTC)").fill("30 1 * * 1-5")
    add.get_by_label("Event").fill("workflow_dispatch")
    add.get_by_role("button", name="Add schedule").click()
    page.get_by_text("Schedule added").wait_for()
    table = page.get_by_role("region", name="Schedules table")
    rows = table.locator("tbody tr")
    rows.nth(1).wait_for()
    new_id = max(s["id"] for s in _schedule_rows(repo_app, pier))
    cron = table.get_by_label(f"Cron expression for schedule #{new_id}")
    assert cron.input_value() == "30 1 * * 1-5"
    cron.fill("45 2 * * *")
    table.get_by_label(f"Schedule #{new_id} is on").uncheck()
    table.get_by_role("button", name=f"Save schedule #{new_id}").click()
    page.get_by_text("Schedule saved").wait_for()
    _expect_focus(page, f"BUTTON:Save schedule #{new_id}")
    saved = next(s for s in _schedule_rows(repo_app, pier) if s["id"] == new_id)
    assert (saved["cron"], saved["enabled"], saved["next_run_at"]) == ("45 2 * * *", 0, None)
    table.get_by_role("button", name=f"Remove schedule #{new_id}").click()
    page.get_by_text("Schedule removed").wait_for()
    assert all(s["id"] != new_id for s in _schedule_rows(repo_app, pier))
    _expect_focus(page, "H2:Schedules")
    _expect_refusals(watch, 422)


def _schedule_rows(app: LiveApp, repo_id: int) -> list[dict[str, Any]]:
    from act_ci import schedules

    return schedules.list_schedule_rows(app.app.state.service, repo_id)


def test_unknown_repository_pages(repo_app: LiveApp, open_page: Any) -> None:
    for path, title in (("/repos/987654/limits", "Limits"), ("/repos/987654/schedules", "Schedules")):
        page, watch = open_page("about:blank", wait=None)
        reads: list[str] = []
        page.on("request", lambda r, reads=reads: reads.append(r.url) if "/admin/api/repos/" in r.url else None)
        page.goto(f"{repo_app.url}{path}")
        page.get_by_role("heading", name=title).first.wait_for()
        page.get_by_text("This repository doesn't exist, or was removed.").wait_for()
        # Read once on a direct load: the page doesn't ask again for what the first load got.
        page.wait_for_timeout(500)
        assert reads == [f"{repo_app.url}/admin/api{path}"], reads
        assert _axe(page) == []
        _expect_refusals(watch, 404)


@pytest.mark.parametrize("width", [1280, 1440])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_hold_to_remove_question_is_above_the_tables_sticky_actions(repo_app: LiveApp, open_page: Any,
                                                                     width: int, theme: str) -> None:
    """The question a click on Hold to remove asks sits above everything: its Remove button is
    what's painted where it shows, and a click on the backdrop over another row's (sticky) action
    button reaches nothing below."""
    svc, db = repo_app.app.state.service, repo_app.app.state.db
    names = [f"zz-stack-{i}" for i in range(4)]
    for name in names:
        svc.create_repo_admin(name=name, git_url=f"https://example.invalid/{name}.git", credential_type="none")
    try:
        page, _ = open_page(f"{repo_app.url}/repos", viewport={"width": width, "height": 900}, theme=theme,
                            wait="Add repository")
        writes: list[str] = []

        def refuse(route: Any) -> None:
            if route.request.method != "GET":
                writes.append(f"{route.request.method} {route.request.url}")
                route.fulfill(status=500, content_type="application/json", body='{"detail":"refused","code":"test"}')
            else:
                route.continue_()

        page.route("**/admin/api/**", refuse)
        hold = page.get_by_role("button", name=f"Hold to remove {names[0]}", exact=True)
        hold.evaluate("el => el.scrollIntoView({ block: 'center' })")
        hold.click()
        dialog = page.get_by_role("dialog", name=f"Remove {names[0]}?")
        dialog.wait_for()
        remove = dialog.get_by_role("button", name="Remove", exact=True)
        assert page.evaluate(_PAINTED_JS, list(_centre(remove))) == "dialog:Remove"
        # Every later row's action buttons: under the backdrop, never above it.
        box = dialog.bounding_box()
        assert box is not None
        outside = None
        for name in names[1:]:
            for label in (f"Run HEAD of {name}", f"Hold to remove {name}"):
                x, y = _centre(page.get_by_role("button", name=label, exact=True))
                inside = box["x"] <= x <= box["x"] + box["width"] and box["y"] <= y <= box["y"] + box["height"]
                painted = page.evaluate(_PAINTED_JS, [x, y])
                assert not painted.startswith("BUTTON:"), f"{label} shows above the question: {painted}"
                if not inside and outside is None:
                    outside = (x, y)
        assert outside is not None
        question = dialog.locator(".act-hold-q")
        assert question.evaluate("el => el.scrollWidth <= el.clientWidth"), "the question is cut off"
        page.mouse.click(*outside)
        page.wait_for_timeout(500)
        assert writes == []
        assert page.url == f"{repo_app.url}/repos"
        assert all(db.get_repo_by_name(name) is not None for name in names)
        page.unroute("**/admin/api/**")
    finally:
        for name in names:
            repo = db.get_repo_by_name(name)
            if repo is not None:
                svc.delete_repo_admin(repo["id"])


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_hold_to_remove_question_fits_a_phone(repo_app: LiveApp, open_page: Any, theme: str) -> None:
    svc, db = repo_app.app.state.service, repo_app.app.state.db
    svc.create_repo_admin(name="zz-phone", git_url="https://example.invalid/zz-phone.git", credential_type="none")
    try:
        page, _ = open_page(f"{repo_app.url}/repos", viewport=PHONE, theme=theme, wait="Add repository")
        hold = page.get_by_role("button", name="Hold to remove zz-phone", exact=True)
        hold.evaluate("el => el.click()")
        dialog = page.get_by_role("dialog", name="Remove zz-phone?")
        dialog.wait_for()
        question = dialog.locator(".act-hold-q")
        assert question.evaluate("el => el.scrollWidth <= el.clientWidth"), "the question is cut off"
        assert "This cannot be undone." in question.inner_text()
        remove = dialog.get_by_role("button", name="Remove", exact=True)
        assert page.evaluate(_PAINTED_JS, list(_centre(remove))) == "dialog:Remove"
        _no_sideways_scroll(page)
        assert _axe(page) == []
        _shot(page, f"repos-hold-question-phone-{theme}")
        page.keyboard.press("Escape")
        dialog.wait_for(state="detached")
    finally:
        repo = db.get_repo_by_name("zz-phone")
        if repo is not None:
            svc.delete_repo_admin(repo["id"])
