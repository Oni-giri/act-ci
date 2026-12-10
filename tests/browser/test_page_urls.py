"""Every page URL the server serves (``SPA_PAGE_PATTERNS``) on a full page load, in a real browser.

Bookmarks and old links (with their query strings) open the right page with the right state, a
refresh keeps it, an unknown URL shows "Page not found" in the shell, and API and asset URLs never
get the app's index.html.
"""

from __future__ import annotations

import re
from typing import Any, Iterator

import pytest

from act_ci.spa import SPA_PAGE_PATTERNS
from tests.browser.conftest import LiveApp
from tests.browser.test_shell import Watch

pytestmark = pytest.mark.browser

ROOT_MARKER = '<div id="root">'


def _seed(app: Any) -> dict[str, Any]:
    from act_ci.models import TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    svc, db = app.state.service, app.state.db
    alpha = svc.create_repo_admin(name="alpha", git_url="https://example.invalid/alpha.git",
                                  credential_type="none")
    svc.create_repo_admin(name="beta", git_url="https://example.invalid/beta.git", credential_type="none")
    failed = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="alpha", ref="main"))
    db.finish_run(failed.id, status="failed", exit_code=1, error_message="act exited with code 1")
    passed = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="alpha", ref="main"))
    db.finish_run(passed.id, status="passed", exit_code=0)
    other = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="beta", ref="main"))
    db.finish_run(other.id, status="failed", exit_code=1)
    for _ in range(25):
        db.append_audit(source="api", token_id=None, token_name="agent", role="operator",
                        action="runs.list", result="ok")
    return {"repo_id": alpha["id"], "run_id": failed.id}


@pytest.fixture(scope="module")
def urls_app(live_app: LiveApp) -> LiveApp:
    live_app.seeded = _seed(live_app.app)  # type: ignore[attr-defined]
    return live_app


@pytest.fixture
def fresh_page(browser: Any) -> Iterator[Any]:
    """A page in its own context, so each load is a first visit; its console must stay clean."""
    context = browser.new_context()
    page = context.new_page()
    watch = Watch(page)
    yield page
    watch.check()
    context.close()


# Every server page pattern: (URL with the seeded ids, the page's main heading once loaded, its
# title without " · Act-CI").
def _pages(seeded: dict[str, Any]) -> dict[str, tuple[str, str, str]]:
    repo_id, run_id = seeded["repo_id"], seeded["run_id"]
    return {
        "/": ("/", "Workflow runs", "Workflow runs"),
        "/runs": ("/runs", "Workflow runs", "Workflow runs"),
        "/runs/{run_id}": (f"/runs/{run_id}", "alpha @ main", run_id),
        "/repos": ("/repos", "Repositories", "Repositories"),
        "/repos/{repo_id}/limits": (f"/repos/{repo_id}/limits", "Limits · alpha", "Limits · alpha"),
        "/repos/{repo_id}/schedules": (f"/repos/{repo_id}/schedules", "Schedules · alpha", "Schedules · alpha"),
        "/impact": ("/impact", "Impact", "Impact"),
        "/tokens": ("/tokens", "API tokens", "API tokens"),
        "/github": ("/github", "GitHub", "GitHub"),
        "/activity": ("/activity", "Activity log", "Activity log"),
        "/backup": ("/backup", "Backup", "Backup"),
    }


def test_every_server_page_is_covered() -> None:
    assert sorted(_pages({"repo_id": 1, "run_id": "r"})) == sorted(SPA_PAGE_PATTERNS)


@pytest.mark.parametrize("pattern", SPA_PAGE_PATTERNS)
def test_a_full_page_load_opens_the_real_page(urls_app: LiveApp, fresh_page: Any, pattern: str) -> None:
    from playwright.sync_api import expect  # here, not at the top: Level 1 imports this file without Playwright

    path, heading, title = _pages(urls_app.seeded)[pattern]  # type: ignore[attr-defined]
    page = fresh_page
    response = page.goto(f"{urls_app.url}{path}")
    assert response is not None and response.status == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    assert "sha256-" in response.headers["content-security-policy"]
    page.get_by_role("heading", name=heading, exact=True).wait_for()
    expect(page).to_have_title(f"{title} · Act-CI")  # set just after the page renders
    assert page.get_by_role("navigation", name="Main").is_visible()
    assert page.get_by_role("heading", name="Page not found").count() == 0
    # A refresh shows the same page.
    page.reload()
    page.get_by_role("heading", name=heading, exact=True).wait_for()
    assert page.url == f"{urls_app.url}{path}"


def test_an_old_runs_link_with_filters_opens_them_and_a_refresh_keeps_them(urls_app: LiveApp, fresh_page: Any) -> None:
    from playwright.sync_api import expect  # here, not at the top: Level 1 imports this file without Playwright

    page = fresh_page
    url = f"{urls_app.url}/runs?repo=alpha&status=failed"
    response = page.goto(url)
    assert response is not None and response.status == 200
    for _ in range(2):
        page.get_by_role("heading", name="Workflow runs", exact=True).wait_for()
        expect(page.get_by_label("Filter by repository")).to_have_value("alpha")
        expect(page.get_by_label("Filter by status")).to_have_value("failed")
        rows = page.locator("table.act-runs-table tbody tr")
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text(urls_app.seeded["run_id"])  # type: ignore[attr-defined]
        assert page.url == url
        page.reload()
    # A filter chosen on the page is in the address, so a refresh keeps it too.
    page.get_by_label("Filter by repository").select_option("beta")
    page.wait_for_url(f"{urls_app.url}/runs?repo=beta&status=failed")
    page.reload()
    expect(page.get_by_label("Filter by repository")).to_have_value("beta")
    expect(page.locator("table.act-runs-table tbody tr")).to_have_count(1)


def test_an_old_repos_edit_link_opens_the_form_and_a_refresh_keeps_it(urls_app: LiveApp, fresh_page: Any) -> None:
    page = fresh_page
    url = f"{urls_app.url}/repos?edit={urls_app.seeded['repo_id']}"  # type: ignore[attr-defined]
    response = page.goto(url)
    assert response is not None and response.status == 200
    for _ in range(2):
        heading = page.get_by_role("heading", name="Edit repository · alpha")
        heading.wait_for()
        form = page.locator("section", has=heading)
        assert form.get_by_label("Git clone URL").input_value() == "https://example.invalid/alpha.git"
        assert page.url == url
        page.reload()


def test_an_old_activity_link_with_paging_opens_that_page_and_a_refresh_keeps_it(
    urls_app: LiveApp, fresh_page: Any
) -> None:
    page = fresh_page
    total = urls_app.app.state.db.count_audit_logs()
    assert total > 20
    url = f"{urls_app.url}/activity?limit=10&offset=10"
    response = page.goto(url)
    assert response is not None and response.status == 200
    for _ in range(2):
        page.get_by_role("heading", name="Activity log", exact=True).wait_for()
        page.get_by_text(f"Showing 11–20 of {total}").wait_for()
        assert page.locator("table tbody tr").count() == 10
        assert page.url == url
        page.reload()


def test_an_unknown_url_shows_page_not_found_in_the_shell(urls_app: LiveApp, fresh_page: Any) -> None:
    from playwright.sync_api import expect  # here: Level 1 imports this file without Playwright

    page = fresh_page
    for path in ("/no-such-page", "/runs/abc/def", "/repos/1/nothing?x=1"):
        response = page.goto(f"{urls_app.url}{path}")
        assert response is not None and response.status == 404, path
        assert response.headers["content-type"].startswith("text/html"), path
        page.get_by_role("heading", name="Page not found").wait_for()
        expect(page).to_have_title("Page not found · Act-CI")
        assert page.get_by_role("navigation", name="Main").is_visible()


@pytest.mark.parametrize("path", ["/api/v1/x", "/admin/api/x", "/ui-assets/x", "/ui-assets/app/x",
                                  "/ui-assets/app/index.html"])
def test_api_and_asset_urls_never_get_the_app(urls_app: LiveApp, browser: Any, path: str) -> None:
    context = browser.new_context()
    try:
        # As the browser asks for a page (its own Accept header), and as a plain HTML request.
        page = context.new_page()
        response = page.goto(f"{urls_app.url}{path}")
        assert response is not None and response.status == 404, path
        assert ROOT_MARKER not in response.text()
        direct = context.request.get(f"{urls_app.url}{path}", headers={"Accept": "text/html"})
        assert direct.status == 404, path
        assert ROOT_MARKER not in direct.text()
        assert not re.match(r"text/html", direct.headers.get("content-type", "")), path
    finally:
        context.close()
