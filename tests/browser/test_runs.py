"""Runs and Run details in React (ACT-47), in a real browser against Act-CI started in-process:
every item of the plan's "Runs" and "Run details" checklists, live logs (open steps, selected
text and scroll position survive updates), long logs, and the speed gates that need a browser
(an idle run page reads no logs, a live update is small, opening a 2 MiB step has no long task).

Set ``ACT_CI_SCREENSHOTS_DIR`` to save screenshots (desktop and 390 px, light and dark).
"""

from __future__ import annotations

import json
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

import pytest

from act_ci.db import LOG_CLEARED_PREFIX, STEP_LOG_TRUNCATION_MARKER
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL
from scripts.ui_bench.seed import FAILURE_TEXT
from tests.browser.conftest import LiveApp, start_live_app
from tests.browser.test_shell import (
    DESKTOP,
    PHONE,
    Watch,
    _actions_out_of_view,
    _axe,
    _no_sideways_scroll,
    _shot,
    grant_clipboard,
)


def expect(*args: Any, **kwargs: Any) -> Any:
    """Playwright's expect, imported here, not at the top: Level 1 collects this file without Playwright."""
    from playwright.sync_api import expect as playwright_expect

    return playwright_expect(*args, **kwargs)


pytestmark = pytest.mark.browser

SHA = "5f3a9c18d4e011223344556677889900aabbccdd"
SECRET = "s3cr3t-value-xyz"


class Seeded:
    def __init__(self, live: LiveApp) -> None:
        self.live = live
        self.app = live.app
        self.svc = live.app.state.service
        self.db = live.app.state.db
        self.url = live.url
        self.ids: dict[str, str] = {}

    def trigger(self, repo: str = "alpha", **kw: Any) -> str:
        return self.svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo, **kw)).id

    def step(self, run_id: str, job: str, step_id: str, name: str, status: str, text: str = "",
             job_name: str | None = None) -> None:
        self.db.upsert_step_log(
            run_id, job_id=job, job_name=job_name or job.title(), step_id=step_id, step_name=name,
            status=status, exit_code=1 if status == "failed" else 0 if status == "passed" else None,
            append_text=text,
        )

    def sql(self, query: str, *args: Any) -> None:
        with self.db.connection(write=True) as conn:
            conn.execute(query, args)

    def set_running(self, run_id: str) -> None:
        self.sql("UPDATE runs SET status = 'running', started_at = created_at WHERE id = ?", run_id)

    def run(self, run_id: str) -> dict[str, Any]:
        return self.db.get_run(run_id)


def _lines(prefix: str, n: int) -> str:
    return "".join(f"{prefix} line {i:05d} of the output\n" for i in range(n))


def _seed(s: Seeded) -> None:
    s.svc.create_repo_admin(name="alpha", git_url="https://example.invalid/alpha.git",
                            credential_type="none", secrets_dict={"TOKEN": SECRET})
    s.svc.create_repo_admin(name="beta", git_url="https://example.invalid/beta.git",
                            credential_type="none")
    ids = s.ids

    overlay = s.trigger(
        ref="main", overlay={"tests/test_holdout.py": "def test_x():\n    assert True\n"},
        replacement_workflow=f"on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo {SECRET}\n",
    )
    s.db.finish_run(overlay, status="passed", exit_code=0)
    ids["overlay"] = overlay

    logs = s.trigger(ref="logs")
    s.step(logs, "build", "1", "Cleared", "passed", f"{LOG_CLEARED_PREFIX} on 2026-01-01: logs older than 30 days were removed.]\n")
    s.step(logs, "build", "2", "Shortened", "passed", "begin\n" + STEP_LOG_TRUNCATION_MARKER)
    s.step(logs, "build", "3", "Quiet", "passed", "")
    s.db.finish_run(logs, status="passed", exit_code=0)
    ids["logs"] = logs

    nosteps = s.trigger(ref="nothing")
    s.db.finish_run(nosteps, status="passed", exit_code=0)
    ids["nosteps"] = nosteps

    # A failed run with a failure summary, kept artifacts and a failed job to rerun.
    failed = s.trigger(ref="main")
    s.db.set_run_commit_sha(failed, SHA)
    s.step(failed, "build", "1", "Checkout", "passed", "checkout ok\n")
    s.step(failed, "build", "2", "Test", "failed", "running tests\n" + FAILURE_TEXT)
    s.step(failed, "build", "3", "Upload", "skipped", "")
    s.db.finish_run(failed, status="failed", exit_code=1, error_message="act exited with code 1")
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "1" / "test-report" / "report.html"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"<html>report</html>" * 50)
        s.svc.artifact_store().collect(failed, Path(td))
    ids["failed"] = failed

    passed = s.trigger("beta", ref="main", private=True, group="pr-1", job="test")
    s.step(passed, "test", "1", "Run", "passed", "ok\n")
    s.db.finish_run(passed, status="passed", exit_code=0)
    ids["passed"] = passed

    reused = s.trigger("beta", ref="main")
    s.db.finish_run(reused, status="passed", exit_code=0)
    s.sql("UPDATE runs SET reused_from_run_id = ? WHERE id = ?", passed, reused)
    ids["reused"] = reused

    timed_out = s.trigger(ref="slow")
    s.db.finish_run(timed_out, status="timed_out", exit_code=1, error_message="Run timed out")
    ids["timed_out"] = timed_out

    superseded = s.trigger(ref="feature", group="g1")
    s.db.finish_run(superseded, status="cancelled", error_message="Cancelled: a newer run replaced it")
    s.sql("UPDATE runs SET replaced_by_run_id = ? WHERE id = ?", failed, superseded)
    ids["superseded"] = superseded

    running = s.trigger(ref="dev")
    s.set_running(running)
    s.step(running, "build", "1", "Setup", "passed", _lines("setup", 5))
    s.step(running, "build", "2", "Long", "running", _lines("long", 40))
    ids["running"] = running

    ids["queued"] = s.trigger(ref="other")


@pytest.fixture(scope="module")
def site(browser_name: str) -> Iterator[Seeded]:
    with start_live_app(artifacts_max_mb=50) as live:
        s = Seeded(live)
        _seed(s)
        yield s


@pytest.fixture
def open_page(browser: Any) -> Iterator[Any]:
    contexts: list[Any] = []
    watches: list[Watch] = []

    def make(url: str, *, viewport: dict[str, int] = DESKTOP, scheme: str = "light",
             wait: str | None = None, init: str | None = None) -> tuple[Any, Watch]:
        context = browser.new_context(viewport=viewport, color_scheme=scheme)
        contexts.append(context)
        if init:
            context.add_init_script(init)
        page = context.new_page()
        watch = Watch(page)
        watches.append(watch)
        page.goto(url)
        if wait:
            page.get_by_role("heading", name=wait).first.wait_for()
        return page, watch

    yield make
    for watch in watches:
        watch.check()
    for context in contexts:
        context.close()


def _log_requests(page: Any) -> list[list[dict[str, Any]]]:
    """The steps each /logs request asked for, as they're sent."""
    sent: list[list[dict[str, Any]]] = []

    def on_request(request: Any) -> None:
        url = urlparse(request.url)
        if url.path.endswith("/logs") and url.path.startswith("/admin/api/runs/"):
            sent.append(json.loads(parse_qs(url.query)["steps"][0]))

    page.on("request", on_request)
    return sent


def _step(page: Any, step_id: str, job: str = "build") -> Any:
    return page.locator(f'[data-job-id="{job}"][data-step-id="{step_id}"]')


def _toggle(page: Any, step_id: str, job: str = "build") -> Any:
    return _step(page, step_id, job).get_by_role("button").first


def _wait_for_other_run(page: Any) -> str:
    """The id of the run the page goes to next (not the one it shows)."""
    current = page.url
    page.wait_for_url(lambda url: url != current and re.search(r"/runs/run_[0-9a-f]+$", url) is not None)
    return page.url.rsplit("/", 1)[1]


def _poll(check: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _expect_http_error(watch: Watch, status: int) -> None:
    """The browser logs every failed response; the page itself must stay quiet."""
    watch.errors[:] = [e for e in watch.errors if f"status of {status}" not in e]


# ---- Runs ----


def test_tabs_icons_counts_columns_and_marks(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs", wait="Workflow runs")
    tabs = page.get_by_role("navigation", name="Filter runs by status")
    tabs.get_by_role("link").first.wait_for()
    names = [re.sub(r"\s*\d+$", "", t.strip()) for t in tabs.get_by_role("link").all_inner_texts()]
    assert names == ["All", "Needs you", "Running", "Queued", "Passed", "Failed", "Timed out", "Cancelled"]
    counts = {n: int(re.search(r"(\d+)$", t.strip()).group(1))
              for n, t in zip(names, tabs.get_by_role("link").all_inner_texts())}
    total = len(site.db.list_runs(limit=500))
    assert counts["All"] == total
    assert counts["Running"] == 1 and counts["Failed"] == 1 and counts["Timed out"] == 1
    # Needs you: the red urgent mark (unresolved failures) and its count.
    needs = tabs.get_by_role("link", name=re.compile("^Needs you"))
    assert counts["Needs you"] == 2, counts  # the failed and the timed-out run
    assert needs.locator(".om-pri-urgent").count() == 1
    # Every other tab has its status glyph.
    assert tabs.locator(".om-st").count() == 6
    assert tabs.get_by_role("link", name=re.compile("^All")).get_attribute("aria-current") == "page"

    table = page.locator("table.act-runs-table")
    assert [h.strip() for h in table.locator("thead th").all_inner_texts()] == [
        "Run", "Status", "Steps", "Ref", "Started", "Actions"]
    row = table.locator("tr", has=page.get_by_role("link", name=site.ids["passed"]))
    assert row.locator(".om-m-sealed").inner_text() == "Private"
    assert row.locator(".om-m-all").inner_text() == "pr-1"
    assert "Partial · test" in " ".join(row.inner_text().split())
    reused = table.locator("tr", has=page.get_by_role("link", name=site.ids["reused"]))
    assert "Reused" in reused.inner_text()
    overlay = table.locator("tr", has=page.get_by_role("link", name=site.ids["overlay"]))
    assert "overlay" in overlay.inner_text()
    failed = table.locator("tr", has=page.get_by_role("link", name=site.ids["failed"]))
    assert "1 passed, 1 failed" in failed.inner_text()
    # The ref, then its commit and who started it under it; the start time, short, in UTC.
    ref_lines = [t.strip() for t in failed.locator(".act-stack").nth(1).inner_text().split("\n")]
    assert ref_lines[0] == "main" and ref_lines[1].startswith(f"{SHA[:8]} · by "), ref_lines
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d UTC", failed.locator("time").inner_text())
    assert failed.get_by_role("img", name="failed run").count() == 1
    queued = table.locator("tr", has=page.get_by_role("link", name=site.ids["queued"]))
    reason = site.svc.get_run_status(ADMIN_PRINCIPAL, site.ids["queued"]).wait_reason
    if reason and reason != "Ready to start":
        assert reason in queued.inner_text()
    assert queued.get_by_role("button", name=f"Stop run {site.ids['queued']}").is_visible()
    running = table.locator("tr", has=page.get_by_role("link", name=site.ids["running"]))
    # A running run's time so far, counting up.
    started = running.locator(".act-started .act-line-2")
    assert re.fullmatch(r"\d+ s|\d+ m \d\d s", started.inner_text()), started.inner_text()
    expect(started).not_to_have_text(started.inner_text(), timeout=3_000)
    # Shortcuts are listed.
    assert "run workflow" in page.locator(".act-runs-foot").inner_text()


def test_filters_live_in_the_url_with_labels_reset_and_back(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs", wait="Workflow runs")
    page.evaluate("window.__same = true")
    page.locator("table.act-runs-table").wait_for()
    page.get_by_label("Filter by repository").select_option("beta")
    page.wait_for_url(f"{site.url}/runs?repo=beta")
    page.locator(".om-cond", has_text="Repository").wait_for()
    expect(page.locator("table.act-runs-table tbody tr")).to_have_count(2)
    page.get_by_label("Filter by status").select_option("passed")
    page.wait_for_url(f"{site.url}/runs?repo=beta&status=passed")
    # Tabs keep the repo filter.
    assert page.get_by_role("link", name=re.compile("^Failed")).get_attribute("href") == "/runs?repo=beta&status=failed"
    # Removing the status label keeps the repo.
    page.get_by_role("link", name="Clear status filter").click()
    page.wait_for_url(f"{site.url}/runs?repo=beta")
    page.go_back()
    page.wait_for_url(f"{site.url}/runs?repo=beta&status=passed")
    assert page.get_by_label("Filter by status").input_value() == "passed"
    page.get_by_role("link", name="Reset filters").click()
    page.wait_for_url(f"{site.url}/runs")
    expect(page.locator(".om-cond")).to_have_count(0)
    # A shared link with filters, and a refresh, show the same.
    page.goto(f"{site.url}/runs?status=attention")
    needs = page.get_by_role("navigation", name="Filter runs by status").get_by_role("link", name=re.compile("^Needs you"))
    expect(needs).to_have_attribute("aria-current", "page")
    expect(page.locator("table.act-runs-table tbody tr")).to_have_count(2)


def test_tabs_and_labels_follow_the_url_while_the_list_loads(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs?repo=beta", wait="Workflow runs")
    page.locator(".om-cond", has_text="Repository").wait_for()
    held: list[Any] = []
    page.route(re.compile(r"/admin/api/runs\?repo=beta&status=failed$"), lambda route: held.append(route))
    tabs = page.get_by_role("navigation", name="Filter runs by status")
    tabs.get_by_role("link", name=re.compile("^Failed")).click()
    page.wait_for_url(f"{site.url}/runs?repo=beta&status=failed")
    expect(tabs.get_by_role("link", name=re.compile("^Failed"))).to_have_attribute("aria-current", "page")
    expect(page.locator(".om-cond", has_text="Status")).to_contain_text("failed")
    expect(page.get_by_label("Filter by status")).to_have_value("failed")
    assert len(held) == 1
    held[0].continue_()
    expect(page.locator("table.act-runs-table, .om-empty").first).to_be_visible()


def test_row_click_opens_the_run_and_new_tab_clicks_still_work(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs", wait="Workflow runs")
    page.evaluate("window.__same = true")
    run_id = site.ids["passed"]
    row = page.locator("tr", has=page.get_by_role("link", name=run_id))
    # Hovering the run's link loads its page's code and data before the click.
    with page.expect_request(lambda r: r.url.endswith(f"/admin/api/runs/{run_id}")):
        row.get_by_role("link", name=run_id).hover()
    # Ctrl-click and middle-click on the row open a new tab; this page stays.
    with page.context.expect_page() as new_tab:
        row.locator("td").nth(3).click(modifiers=["Control"])
    assert new_tab.value.url.endswith(f"/runs/{run_id}") or new_tab.value.url == "about:blank"
    new_tab.value.close()
    with page.context.expect_page() as middle:
        row.locator("td").nth(3).click(button="middle")
    middle.value.close()
    # Ctrl-click on the link itself is the browser's own (a real link).
    assert row.get_by_role("link", name=run_id).get_attribute("href") == f"/runs/{run_id}"
    assert page.url == f"{site.url}/runs"
    # A plain click on the row opens the run in this tab, without a reload.
    row.locator("td").nth(3).click()
    page.wait_for_url(f"{site.url}/runs/{run_id}")
    page.get_by_role("heading", name=re.compile("^beta")).wait_for()
    assert page.evaluate("window.__same") is True
    expect(page.get_by_role("heading", level=1)).to_be_focused()
    assert page.title() == f"{run_id} · Act-CI"


def test_stop_run_without_opening_it(site: Seeded, open_page: Any) -> None:
    run_id = site.trigger("beta", ref="stop-me")
    page, _ = open_page(f"{site.url}/runs", wait="Workflow runs")
    held: list[Any] = []
    page.route(f"**/admin/api/runs/{run_id}/cancel", lambda route: held.append(route))
    button = page.get_by_role("button", name=f"Stop run {run_id}")
    button.click()
    # Off while the server works on it (aria-disabled, so it keeps the focus), so a double click
    # sends one request; nothing shows as done yet.
    expect(button).to_have_attribute("aria-disabled", "true")
    expect(button).to_be_focused()
    button.click(force=True)
    assert site.run(run_id)["status"] == "queued"
    assert page.get_by_text(f"Run {run_id} stopped").count() == 0
    assert len(held) == 1
    held[0].continue_()
    page.get_by_text(f"Run {run_id} stopped").wait_for()
    page.wait_for_timeout(200)
    assert len(held) == 1
    assert page.url == f"{site.url}/runs"
    assert site.run(run_id)["status"] == "cancelled"
    row = page.locator("tr", has=page.get_by_role("link", name=run_id))
    row.get_by_text("Cancelled").wait_for()
    assert row.get_by_role("button", name=re.compile("Stop run")).count() == 0


def test_run_workflow_dialog_and_the_r_shortcut(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs?repo=beta", wait="Workflow runs")
    page.locator("table.act-runs-table").wait_for()
    # "r" doesn't fire while typing.
    page.get_by_label("Filter by status").focus()
    opener = page.get_by_role("button", name="Run workflow")
    opener.focus()
    page.keyboard.press("r")
    dialog = page.get_by_role("dialog", name="Run workflow")
    dialog.wait_for()
    # The selected repo is filled in; Esc closes and focus goes back.
    assert dialog.get_by_label("Repository").input_value() == "beta"
    assert dialog.get_by_label("Branch, tag or commit SHA").input_value() == "HEAD"
    page.keyboard.press("Escape")
    dialog.wait_for(state="detached")
    assert page.evaluate("document.activeElement.textContent.trim()") == "Run workflow"
    opener.click()
    dialog.wait_for()
    dialog.get_by_label("Repository").select_option("alpha")
    dialog.get_by_label("Branch, tag or commit SHA").fill("release")
    dialog.get_by_label("Event name").fill("workflow_dispatch")
    dialog.get_by_label("Workflow path").fill(".github/workflows/ci.yml")
    dialog.get_by_label("Only this job (optional)").fill("lint")
    page.keyboard.press("r")  # typing in a field never opens anything
    assert dialog.get_by_label("Only this job (optional)").input_value() == "lintr"
    dialog.get_by_label("Only this job (optional)").fill("lint")
    dialog.get_by_role("switch", name="Seal logs from viewer tokens").click()
    before = {r["id"] for r in site.db.list_runs(limit=500)}
    dialog.get_by_role("button", name="Queue run").click()
    new_id = _wait_for_other_run(page)
    assert new_id not in before
    row = site.run(new_id)
    assert (row["repo_name"], row["requested_ref"], row["event_name"], row["workflow_path"],
            row["job_filter"], bool(row["is_private"])) == (
        "alpha", "release", "workflow_dispatch", ".github/workflows/ci.yml", "lint", True)
    page.get_by_text(f"Run {new_id} queued").wait_for()
    site.db.finish_run(new_id, status="cancelled")


def test_run_workflow_keeps_what_was_typed_when_it_fails(site: Seeded, open_page: Any) -> None:
    page, watch = open_page(f"{site.url}/runs", wait="Workflow runs")
    page.get_by_role("button", name="Run workflow").click()
    dialog = page.get_by_role("dialog", name="Run workflow")
    dialog.get_by_label("Branch, tag or commit SHA").fill("-bad-ref")
    dialog.get_by_role("button", name="Queue run").click()
    dialog.get_by_role("alert").wait_for()
    assert "Invalid git ref" in dialog.get_by_role("alert").inner_text()
    assert dialog.get_by_label("Branch, tag or commit SHA").input_value() == "-bad-ref"
    assert page.url == f"{site.url}/runs"
    # Closed and opened again: still there, and the error is gone.
    dialog.get_by_role("button", name="Cancel").click()
    dialog.wait_for(state="hidden")
    page.get_by_role("button", name="Run workflow").click()
    assert dialog.get_by_label("Branch, tag or commit SHA").input_value() == "-bad-ref"
    assert dialog.get_by_role("alert").count() == 0
    _expect_http_error(watch, 422)


def test_drain_mode_on_and_off(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs", wait="Workflow runs")
    page.get_by_role("button", name="Drain", exact=True).click()
    card = page.get_by_role("region", name="Drain mode")
    card.wait_for()
    assert card.get_by_role("heading", name="Draining").is_visible()
    text = card.inner_text()
    assert "active run" in text and "queued" in text
    assert site.svc.current_queue_status().draining is True
    assert page.get_by_role("button", name="Drain", exact=True).count() == 0
    card.get_by_role("button", name="Stop draining").click()
    card.wait_for(state="detached")
    assert site.svc.current_queue_status().draining is False
    page.get_by_role("button", name="Drain", exact=True).wait_for()


def test_clear_old_logs_with_hold_to_confirm(site: Seeded, open_page: Any) -> None:
    old = site.trigger("beta", ref="ancient")
    site.step(old, "build", "1", "Old", "passed", "old output\n" * 50)
    site.db.finish_run(old, status="passed", exit_code=0)
    site.sql("UPDATE runs SET finished_at = '2020-01-01T00:00:00Z' WHERE id = ?", old)
    page, _ = open_page(f"{site.url}/runs", wait="Workflow runs")
    page.get_by_role("button", name="Clear old logs").click()
    dialog = page.get_by_role("dialog", name="Clear old logs")
    days = dialog.get_by_label("Clear logs of runs that finished more than")
    days.wait_for()
    assert days.input_value() == "30"
    # Text content, not inner text: Playwright's Firefox crashes laying out these options.
    options = days.locator("option").all_text_contents()
    assert [o.split(" ")[0] for o in options] == ["7", "30", "90", "180", "365"]
    assert "1 run" in options[1]
    assert "Logs take" in dialog.inner_text()
    hold = dialog.get_by_role("button", name="Hold to clear logs")
    # A short press only asks, in a dialog over this one; Esc closes that one only.
    hold.hover()
    page.mouse.down()
    page.wait_for_timeout(300)
    page.mouse.up()
    question = page.get_by_role("dialog", name="Clear logs older than 30 days?")
    question.wait_for()
    page.keyboard.press("Escape")
    question.wait_for(state="detached")
    expect(dialog).to_be_visible()
    assert not site.db.get_step_log(old, "build", "1")["log_text"].startswith(LOG_CLEARED_PREFIX)
    # Holding with the keyboard confirms.
    hold.focus()
    page.keyboard.down("Space")
    page.get_by_text("Cleared logs from 1 run older than 30 days").wait_for(timeout=5000)
    page.keyboard.up("Space")
    dialog.wait_for(state="detached")
    assert site.db.get_step_log(old, "build", "1")["log_text"].startswith(LOG_CLEARED_PREFIX)


def _focused(page: Any) -> str:
    """The focused element, as `tag#id "text"`."""
    return page.evaluate(
        "() => { const el = document.activeElement;"
        " return `${el.tagName.toLowerCase()}#${el.id} \"${(el.textContent || '').trim()}\"`; }"
    )


def test_stop_and_clear_old_logs_by_keyboard_keep_the_focus(site: Seeded, open_page: Any) -> None:
    run_id = site.trigger("beta", ref="stop-by-keyboard")
    old = site.trigger("beta", ref="ancient-keyboard")
    site.step(old, "build", "1", "Old", "passed", "old output\n" * 50)
    site.db.finish_run(old, status="passed", exit_code=0)
    site.sql("UPDATE runs SET finished_at = '2020-01-01T00:00:00Z' WHERE id = ?", old)
    page, _ = open_page(f"{site.url}/runs", wait="Workflow runs")

    # Stop: Enter on the row's button. It keeps the focus while the server works on it, a second
    # Enter sends nothing, and when the run has stopped and the button goes, its row's run link
    # takes the focus (not the page itself, nor the top of the page).
    held: list[Any] = []
    page.route(f"**/admin/api/runs/{run_id}/cancel", lambda route: held.append(route))
    stop = page.get_by_role("button", name=f"Stop run {run_id}")
    stop.focus()
    page.keyboard.press("Enter")
    expect(stop).to_have_text("Stopping…")
    expect(stop).to_have_attribute("aria-disabled", "true")
    expect(stop).to_be_focused()
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    assert len(held) == 1
    held[0].continue_()
    page.get_by_text(f"Run {run_id} stopped").wait_for()
    expect(stop).to_have_count(0)
    _poll(lambda: _focused(page) == f'a# "{run_id}"')

    # Clear old logs: Enter opens it, Space held confirms. The hold button keeps the focus while
    # it clears; then the dialog closes and gives the focus back to its opener.
    opener = page.get_by_role("button", name="Clear old logs")
    opener.focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="Clear old logs")
    hold = dialog.get_by_role("button", name="Hold to clear logs")
    hold.wait_for()
    clearing: list[Any] = []
    page.route("**/admin/api/log-retention/clear", lambda route: clearing.append(route))
    hold.focus()
    page.keyboard.down("Space")
    busy = dialog.get_by_role("button", name="Clearing logs…")
    busy.wait_for(timeout=5000)
    page.keyboard.up("Space")
    expect(busy).to_be_focused()
    expect(busy).to_have_attribute("aria-disabled", "true")
    expect(dialog.get_by_role("button", name="Cancel")).to_have_attribute("aria-disabled", "true")
    # Escape doesn't close it while clearing.
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    expect(dialog).to_be_visible()
    assert len(clearing) == 1
    clearing[0].continue_()
    page.get_by_text("Cleared logs from 1 run older than 30 days").wait_for(timeout=5000)
    dialog.wait_for(state="detached")
    expect(opener).to_be_focused()
    assert site.db.get_step_log(old, "build", "1")["log_text"].startswith(LOG_CLEARED_PREFIX)

    # In a list of queued runs, a stopped run's row goes: the next row's Stop button takes the
    # focus, or the previous row's for the last row, and the heading only once the list is empty.
    site.svc.create_repo_admin(name="focus-stop", git_url="https://example.invalid/focus-stop.git",
                               credential_type="none")
    for i in range(3):
        site.trigger("focus-stop", ref=f"focus-{i}")
    page, _ = open_page(f"{site.url}/runs?repo=focus-stop&status=queued", wait="Workflow runs")
    links = page.locator("table.act-runs-table a.act-run-id")
    expect(links).to_have_count(3)
    order = links.all_inner_texts()

    def stop_by_keyboard(stopped: str) -> None:
        page.get_by_role("button", name=f"Stop run {stopped}").focus()
        page.keyboard.press("Enter")
        page.get_by_text(f"Run {stopped} stopped").wait_for()
        expect(page.get_by_role("link", name=stopped)).to_have_count(0)

    stop_by_keyboard(order[0])
    _poll(lambda: _focused(page) == 'button# "Stop run"' and page.evaluate(
        "document.activeElement.getAttribute('aria-label')") == f"Stop run {order[1]}")
    stop_by_keyboard(order[2])
    _poll(lambda: page.evaluate("document.activeElement.getAttribute('aria-label')") == f"Stop run {order[1]}")
    stop_by_keyboard(order[1])
    _poll(lambda: _focused(page) == 'h1#runs-title "Workflow runs"')


@pytest.mark.parametrize("case", ["attention", "filtered", "no_repos"])
def test_the_three_empty_messages(site: Seeded, open_page: Any, case: str) -> None:
    page, _ = open_page("about:blank")
    path = "/runs?status=attention" if case == "attention" else "/runs?repo=nope"

    def fake(route: Any) -> None:
        response = route.fetch()
        data = response.json()
        data["runs"] = []
        if case == "no_repos":
            data["repos"] = []
        route.fulfill(response=response, json=data)

    page.route(re.compile(r"/admin/api/runs\?"), fake)
    page.goto(f"{site.url}{path}")
    empty = page.locator(".om-empty")
    empty.wait_for()
    expected = {
        "attention": "Nothing waiting on you. Unresolved failures appear here.",
        "filtered": "No workflow runs match the current filter. Trigger a run to execute workflows in the sidecar container.",
        "no_repos": "No repositories are configured yet. Add a repository on the Repositories page to start running workflows.",
    }[case]
    assert empty.inner_text() == expected
    if case == "no_repos":
        assert page.get_by_role("link", name="Add repository").get_attribute("href") == "/repos"
        assert page.get_by_role("button", name="Run workflow").count() == 0


def test_runs_refresh_every_5s_while_active_and_never_while_hidden(site: Seeded, open_page: Any) -> None:
    page, _ = open_page("about:blank")
    page.clock.install()
    lists: list[float] = []
    page.on("request", lambda r: lists.append(time.monotonic()) if re.search(r"/admin/api/runs(\?|$)", r.url) else None)
    page.goto(f"{site.url}/runs")
    page.locator("table.act-runs-table").wait_for()
    page.wait_for_timeout(500)
    start = len(lists)
    for _ in range(3):
        page.clock.run_for(5_100)
        page.wait_for_timeout(400)
    assert len(lists) - start == 3, len(lists) - start  # a run is active: every 5 s
    page.clock.run_for(3_000)
    page.wait_for_timeout(300)
    assert len(lists) - start == 3
    # Hidden: nothing.
    page.evaluate("""() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
      document.dispatchEvent(new Event('visibilitychange', { bubbles: true }));
    }""")
    hidden_start = len(lists)
    page.clock.run_for(40_000)
    page.wait_for_timeout(300)
    assert len(lists) == hidden_start
    # Visible again: refreshed straight away.
    page.evaluate("""() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
      document.dispatchEvent(new Event('visibilitychange', { bubbles: true }));
    }""")
    page.clock.run_for(500)
    page.wait_for_timeout(300)
    assert len(lists) > hidden_start


@pytest.mark.parametrize("width", [1280, 1440])
def test_runs_table_fits_with_its_stop_buttons_at_desktop_widths(site: Seeded, open_page: Any, width: int) -> None:
    """At 1280 px and up, the whole table fits its box: no column or Stop button to scroll to."""
    site.trigger("beta", ref="a-very-long-branch-name-that-would-widen-the-table-0123456789")
    page, _ = open_page(f"{site.url}/runs", viewport={"width": width, "height": 900}, wait="Workflow runs")
    table = page.locator("table.act-runs-table")
    table.locator("tbody tr").first.wait_for()
    assert table.locator(".act-c-act button").count() > 0
    assert _actions_out_of_view(table) == []
    assert table.evaluate("t => t.parentElement.scrollWidth <= t.parentElement.clientWidth"), "the table scrolls"
    _no_sideways_scroll(page)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_runs_accessibility_and_phone_layout(site: Seeded, open_page: Any, scheme: str) -> None:
    page, _ = open_page(f"{site.url}/runs", scheme=scheme, wait="Workflow runs")
    page.locator("table.act-runs-table").wait_for()
    _no_sideways_scroll(page)
    assert _axe(page) == []
    _shot(page, f"runs-desktop-{scheme}")
    page.get_by_role("button", name="Run workflow").click()
    page.get_by_role("dialog", name="Run workflow").wait_for()
    assert _axe(page) == []
    _shot(page, f"runs-trigger-{scheme}")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Clear old logs").click()
    page.get_by_role("dialog", name="Clear old logs").get_by_role("button", name="Hold to clear logs").wait_for()
    assert _axe(page) == []
    page.keyboard.press("Escape")
    phone, _ = open_page(f"{site.url}/runs", viewport=PHONE, scheme=scheme, wait="Workflow runs")
    phone.locator("table.act-runs-table").wait_for()
    _no_sideways_scroll(phone)
    assert _axe(phone) == []
    _shot(phone, f"runs-phone-{scheme}")


# ---- Run details ----


def test_run_details_header_cards_and_properties(site: Seeded, open_page: Any) -> None:
    run_id = site.ids["failed"]
    page, _ = open_page(f"{site.url}/runs/{run_id}", wait=re.compile("^alpha"))
    assert page.title() == f"{run_id} · Act-CI"
    crumbs = page.get_by_role("navigation", name="Breadcrumb")
    assert crumbs.get_by_role("link", name="Workflow runs").get_attribute("href") == "/runs"
    assert crumbs.get_by_role("link", name="alpha").get_attribute("href") == "/runs?repo=alpha"
    assert "@ main" in page.get_by_role("heading", level=1).inner_text()
    assert "1 of 3 steps passed" in page.locator(".act-run-marks").inner_text()
    alert = page.get_by_role("alert").filter(has_text="act exited with code 1")
    assert "Inspect the failed step output below" in alert.inner_text()
    # Failed tests from /report: names, files, short errors.
    failures = page.get_by_role("region", name="Failed tests")
    failures.wait_for()
    text = failures.inner_text()
    assert "test_refund_rounding" in text and "tests/test_refunds.py" in text
    # Artifacts: real download links, sizes and expiry.
    artifacts = page.get_by_role("region", name="Artifacts")
    link = artifacts.get_by_role("link", name=re.compile("^Download"))
    href = link.get_attribute("href")
    assert re.fullmatch(rf"/runs/{run_id}/artifacts/\d+", href)
    assert link.get_attribute("download") is not None
    assert "B" in artifacts.locator(".om-hint").first.inner_text()
    with page.expect_download() as download:
        link.click()
    assert download.value.suggested_filename.endswith("report.html")
    # Rerun failed jobs is explained; Re-run commit is offered.
    page.get_by_text("starts one partial run per failed job").wait_for()
    assert page.get_by_role("button", name="Re-run commit").is_visible()
    assert page.get_by_role("button", name="Rerun failed jobs").is_visible()
    # Properties.
    rail = page.get_by_role("complementary", name="Run properties")
    props = rail.inner_text()
    for expected in ("Repository", "alpha", "Commit", SHA[:12], "Workflow", ".github/workflows",
                     "Event", "push", "Triggered by", "admin-ui", "Visibility", "Standard", "Timing",
                     "pending slot"):
        assert expected in props, expected
    # The slot lifecycle shows the cleanup done.
    assert "Deleted workspace and destroyed all job containers" in page.get_by_role("list", name="Slot lifecycle").inner_text()


def test_failed_running_and_last_steps_start_open_then_the_users_choice_wins(site: Seeded, open_page: Any) -> None:
    run_id = site.trigger(ref="choice")
    site.set_running(run_id)
    site.step(run_id, "build", "1", "Setup", "passed", _lines("setup", 3))
    site.step(run_id, "build", "2", "Compile", "failed", _lines("compile", 3))
    site.step(run_id, "build", "3", "Long", "running", _lines("long", 3))
    site.step(run_id, "lint", "1", "Lint", "passed", _lines("lint", 3))
    site.step(run_id, "lint", "2", "Report", "passed", _lines("report", 3))
    page, _ = open_page("about:blank")
    sent = _log_requests(page)
    page.goto(f"{site.url}/runs/{run_id}")
    _step(page, "3").locator("pre").get_by_text("long line 00002").wait_for()
    expanded = {k: _toggle(page, sid, job).get_attribute("aria-expanded")
                for k, (job, sid) in {"setup": ("build", "1"), "compile": ("build", "2"), "long": ("build", "3"),
                                      "lint": ("lint", "1"), "report": ("lint", "2")}.items()}
    assert expanded == {"setup": "false", "compile": "true", "long": "true", "lint": "false", "report": "true"}
    # Logs are asked for only for open steps, all in one request.
    asked = {(s["job_id"], s["step_id"]) for s in sent[0]}
    assert asked == {("build", "2"), ("build", "3"), ("lint", "2")}
    assert all(("build", "1") not in {(s["job_id"], s["step_id"]) for s in r} for r in sent)
    # The user opens Setup and closes the running step.
    _toggle(page, "1").click()
    _step(page, "1").locator("pre").get_by_text("setup line 00002").wait_for()
    _toggle(page, "3").click()
    # Updates arrive: Long gets output, Setup finished long ago. Choices stay.
    site.step(run_id, "build", "3", "Long", "running", "more output\n")
    site.step(run_id, "build", "4", "Next", "running", "next step\n")
    _step(page, "4").locator("pre").get_by_text("next step").wait_for(timeout=10_000)
    assert _toggle(page, "1").get_attribute("aria-expanded") == "true"
    assert _toggle(page, "3").get_attribute("aria-expanded") == "false"
    assert _step(page, "3").locator("pre").count() == 0
    site.db.finish_run(run_id, status="cancelled")


def test_live_updates_keep_selected_text_and_scroll_position(site: Seeded, open_page: Any) -> None:
    run_id = site.trigger(ref="live")
    site.set_running(run_id)
    for i in range(1, 6):
        site.step(run_id, "build", str(i), f"Step {i}", "passed", _lines(f"step{i}", 30))
    site.step(run_id, "build", "6", "Tail", "running", _lines("tail", 30))
    page, _ = open_page(f"{site.url}/runs/{run_id}", viewport={"width": 1280, "height": 700})
    for i in range(1, 6):
        _toggle(page, str(i)).click()
    tail = _step(page, "6").locator("pre")
    tail.get_by_text("tail line 00029").wait_for()
    _step(page, "3").locator("pre").get_by_text("step3 line 00029").wait_for()
    # Select text in the running step's log, and scroll the page to the middle.
    selected = page.evaluate("""() => {
      const pre = document.querySelector('[data-step-id="6"] pre');
      const node = pre.querySelector('span').firstChild;
      const r = document.createRange();
      r.setStart(node, 0); r.setEnd(node, 40);
      getSelection().removeAllRanges(); getSelection().addRange(r);
      return getSelection().toString();
    }""")
    assert selected.startswith("tail line 00000")
    page.evaluate("window.scrollTo(0, 900)")
    page.wait_for_timeout(100)
    before = page.evaluate("window.scrollY")
    for n in range(3):
        site.step(run_id, "build", "6", "Tail", "running", f"appended {n}\n")
        tail.get_by_text(f"appended {n}").wait_for(timeout=10_000)
    assert page.evaluate("getSelection().toString()") == selected
    assert abs(page.evaluate("window.scrollY") - before) <= 2
    # The text was added, not replaced: the first piece is the same node.
    assert page.evaluate("document.querySelectorAll('[data-step-id=\"6\"] pre span').length") >= 2
    site.db.finish_run(run_id, status="cancelled")


def test_plain_output_loads_every_step(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs/{site.ids['failed']}", wait=re.compile("^alpha"))
    page.get_by_role("radio", name="Plain output").click()
    plain = page.get_by_role("region", name="Combined plain-text log")
    plain.get_by_text("=== [Build / Checkout] ===").wait_for()
    text = plain.locator("pre").inner_text()
    assert text.index("=== [Build / Checkout] ===") < text.index("=== [Build / Test] ===")
    assert "checkout ok" in text and "test_refund_rounding" in text
    assert "Upload" not in text  # no output: no heading, as on the server page
    page.get_by_role("radio", name="Grouped steps").click()
    _toggle(page, "1").wait_for()


def test_stop_run_on_the_details_page(site: Seeded, open_page: Any) -> None:
    run_id = site.trigger(ref="stop-detail")
    page, _ = open_page(f"{site.url}/runs/{run_id}", wait=re.compile("^alpha"))
    page.get_by_text("Preparing fresh workspace and waiting for runner output…").wait_for()
    page.get_by_role("button", name="Stop run").click()
    page.get_by_text("Run stopped").wait_for()
    assert site.run(run_id)["status"] == "cancelled"
    page.get_by_text("Deleted workspace and destroyed all job containers").wait_for(timeout=10_000)
    assert page.get_by_role("button", name="Stop run").count() == 0


def test_rerun_commit_keeps_the_settings_and_never_the_overlay(site: Seeded, open_page: Any) -> None:
    source = site.trigger("alpha", ref="main", private=True, group="g9", event="push",
                          workflow=".github/workflows/ci.yml", ram_mb=512,
                          overlay={"x.txt": "y"})
    site.db.set_run_commit_sha(source, SHA)
    site.db.finish_run(source, status="passed", exit_code=0)
    page, _ = open_page(f"{site.url}/runs/{source}", wait=re.compile("^alpha"))
    page.get_by_role("button", name="Re-run commit").click()
    new_id = _wait_for_other_run(page)
    assert new_id != source
    row = site.run(new_id)
    assert (row["requested_ref"], bool(row["is_private"]), row["run_group"], row["event_name"],
            row["workflow_path"], bool(row["has_overlay"])) == (SHA, True, "g9", "push",
                                                                  ".github/workflows/ci.yml", False)
    res = site.db.get_run_resources(new_id)
    assert (res["requested_ram_mb"], res["ram_limit_source"]) == (512, "request")
    site.db.finish_run(new_id, status="cancelled")


def test_rerun_failed_jobs_goes_to_the_new_run(site: Seeded, open_page: Any) -> None:
    run_id = site.trigger(ref="main")
    site.db.set_run_commit_sha(run_id, SHA)
    site.step(run_id, "unit", "1", "Unit", "failed", "boom\n")
    site.db.finish_run(run_id, status="failed", exit_code=1)
    page, _ = open_page(f"{site.url}/runs/{run_id}", wait=re.compile("^alpha"))
    page.get_by_role("button", name="Rerun failed jobs").click()
    new_id = _wait_for_other_run(page)
    assert new_id != run_id
    page.get_by_text("Partial — reruns failed jobs of run").wait_for()
    assert page.get_by_role("link", name=run_id).first.get_attribute("href") == f"/runs/{run_id}"
    # The original now links to its rerun.
    page.go_back()
    page.get_by_text("Failed jobs rerun").wait_for()
    assert page.get_by_role("link", name=new_id).is_visible()
    assert page.get_by_role("button", name="Rerun failed jobs").count() == 1  # still offered, as on the server page
    site.db.finish_run(new_id, status="cancelled")


def test_superseded_by_link(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs/{site.ids['superseded']}", wait=re.compile("^alpha"))
    alert = page.get_by_role("alert").filter(has_text="Superseded by newer run")
    link = alert.get_by_role("link", name=site.ids["failed"])
    assert link.get_attribute("href") == f"/runs/{site.ids['failed']}"
    rail = page.get_by_role("complementary", name="Run properties")
    assert "Replaced by" in rail.inner_text()
    # Plain output here; the next run starts afresh, loading only the steps it opens.
    page.get_by_role("radio", name="Plain output").click()
    page.wait_for_timeout(300)
    sent = _log_requests(page)
    link.click()
    page.wait_for_url(f"{site.url}/runs/{site.ids['failed']}")
    page.get_by_role("region", name="Failed tests").wait_for()
    _step(page, "2").locator("pre").get_by_text("test_refund_rounding").first.wait_for()
    assert page.get_by_role("radio", name="Grouped steps").is_checked()
    page.wait_for_timeout(500)
    asked = {s["step_id"] for steps in sent for s in steps}
    assert "1" not in asked and "2" in asked, sent  # Checkout passed and isn't last: closed


def test_overlay_files_and_masked_replacement_workflow(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs/{site.ids['overlay']}", wait=re.compile("^alpha"))
    card = page.get_by_role("region", name="Overlay and workflow override")
    assert "tests/test_holdout.py" in card.inner_text()
    assert "def test_x" not in page.content()
    card.get_by_text("Inspect replacement workflow").click()
    workflow = card.locator("pre").inner_text()
    assert "echo ***" in workflow
    assert SECRET not in page.content()
    assert "Replacement workflow" in page.locator(".act-run-marks").inner_text()


def test_cleared_shortened_empty_and_missing_logs_and_an_unknown_run(site: Seeded, open_page: Any) -> None:
    page, watch = open_page(f"{site.url}/runs/{site.ids['logs']}", wait=re.compile("^alpha"))
    for sid in ("1", "2"):
        _toggle(page, sid).click()
    _step(page, "1").locator("pre").get_by_text(LOG_CLEARED_PREFIX, exact=False).wait_for()
    _step(page, "2").locator("pre").get_by_text("step log truncated at 2 MiB limit", exact=False).wait_for()
    _step(page, "3").locator("pre").get_by_text("(no output)").wait_for()  # last step: open
    page.goto(f"{site.url}/runs/{site.ids['nosteps']}")
    page.get_by_text("No step output was recorded for this run.").wait_for()
    page.goto(f"{site.url}/runs/run_doesnotexist")
    page.get_by_role("alert").filter(has_text="Not found").wait_for()
    assert "run_doesnotexist" in page.get_by_role("alert").inner_text()
    assert page.title() == "run_doesnotexist · Act-CI"
    _expect_http_error(watch, 404)


def test_an_unknown_run_is_read_once_on_a_direct_load(site: Seeded, open_page: Any) -> None:
    page, watch = open_page("about:blank")
    reads: list[str] = []
    page.on("request", lambda r: reads.append(r.url) if "/admin/api/runs/" in r.url else None)
    page.goto(f"{site.url}/runs/run_doesnotexist")
    page.get_by_role("alert").filter(has_text="Not found").wait_for()
    page.wait_for_timeout(500)
    assert reads == [f"{site.url}/admin/api/runs/run_doesnotexist"], reads
    _expect_http_error(watch, 404)


def test_plain_output_follows_the_order_steps_ran_across_jobs(site: Seeded, open_page: Any) -> None:
    """As the Jinja page's combined log: parallel jobs interleave, as they ran."""
    run_id = site.trigger(ref="parallel")
    order = [("lint", "1", "Lint setup"), ("test", "1", "Test setup"), ("lint", "2", "Lint run"),
             ("test", "2", "Test run")]
    for job, step_id, name in order:
        site.step(run_id, job, step_id, name, "passed", f"{name} output\n")
    site.db.finish_run(run_id, status="passed", exit_code=0)
    page, _ = open_page(f"{site.url}/runs/{run_id}", wait=re.compile("^alpha"))
    page.get_by_role("radio", name="Plain output").click()
    plain = page.get_by_role("region", name="Combined plain-text log")
    heads = [f"=== [{job.title()} / {name}] ===" for job, _, name in order]
    for head in heads:
        expect(plain.locator("pre")).to_contain_text(head)
    text = plain.locator("pre").inner_text()
    assert [text.index(h) for h in heads] == sorted(text.index(h) for h in heads), text


def test_leaving_run_details_stops_loading_its_logs(site: Seeded, open_page: Any) -> None:
    """A big Plain output still loading when the user leaves: the request out is dropped, and
    nothing more is asked for (it went on for 31 MiB before)."""
    run_id = site.trigger(ref="leave")
    big = "".join(f"step output line {i:06d} with some padding text here....\n" for i in range(18_000))
    for i in range(12):
        site.step(run_id, "build", str(i), f"S{i}", "passed", big)
    site.db.finish_run(run_id, status="passed", exit_code=0)
    page, _ = open_page(f"{site.url}/runs/{run_id}", wait=re.compile("^alpha"))
    page.wait_for_timeout(500)

    def slow(route: Any) -> None:
        time.sleep(0.3)
        try:
            route.continue_()
        except Exception:  # noqa: BLE001 (the page aborted it)
            pass

    page.route("**/admin/api/runs/*/logs?*", slow)
    sent: list[float] = []
    page.on("request", lambda r: sent.append(time.monotonic()) if "/logs?" in r.url else None)
    page.get_by_role("radio", name="Plain output").click()
    page.wait_for_timeout(700)
    assert sent, "Plain output asked for no logs"
    left = time.monotonic()
    page.locator("nav[aria-label=Main]").get_by_role("link", name="API tokens").click()
    page.wait_for_url("**/tokens")
    page.wait_for_timeout(4_000)
    after = [t for t in sent if t > left + 0.5]
    assert after == [], f"{len(after)} log requests after leaving"
    page.unroute("**/admin/api/runs/*/logs?*")


def test_find_in_a_long_log_and_open_it_as_text(site: Seeded, open_page: Any) -> None:
    """Long logs render only the lines in view, so the browser's own find can't see the rest:
    Find in log searches every line, jumps to each match and highlights it; Open as text gives
    the whole log as text/plain."""
    run_id = site.trigger(ref="find")
    lines = [f"{i:07d} " + "x" * 56 for i in range(30_000)]
    lines[3] = "0000003 FIRST-NEEDLE <b>not markup</b>"
    lines[12_000] = "0012000 a needle in the middle"
    lines[25_000] = "0025000 LAST-NEEDLE and a needle"
    site.step(run_id, "build", "1", "Huge", "passed", "\n".join(lines) + "\n")
    site.step(run_id, "build", "2", "After", "passed", "after\n")
    site.db.finish_run(run_id, status="passed", exit_code=0)
    init = """
      window.__long = [];
      if (PerformanceObserver.supportedEntryTypes.includes('longtask'))
        new PerformanceObserver((list) => { for (const e of list.getEntries()) window.__long.push(e.duration); })
          .observe({ type: 'longtask', buffered: true });
    """
    page, _ = open_page(f"{site.url}/runs/{run_id}", init=init, wait=re.compile("^alpha"))
    _toggle(page, "1").click()
    step = _step(page, "1")
    box = step.get_by_role("region", name="Log of Build / Huge")
    box.locator(".act-log-line").first.wait_for()
    # The whole log, which may arrive in more than one answer.
    expect(step.locator(".act-log-bar .om-hint")).to_contain_text(f"{30_000:,} lines")
    box.evaluate("el => { el.scrollTop = el.scrollHeight; }")
    page.wait_for_timeout(200)
    # The browser's find can't see a line out of view.
    assert "FIRST-NEEDLE" not in page.locator("body").inner_text()
    page.evaluate("window.__long = []")
    find = step.get_by_role("searchbox", name="Find in log")
    find.fill("needle")
    status = step.get_by_role("status").filter(has_text=re.compile(r"of|No matches"))
    expect(status).to_have_text("1 of 3")
    # Typing started at the bottom: the first match is the one at or after the top line in view,
    # so it wraps to the first line.
    now = box.locator(".act-log-now")
    expect(now).to_have_text("0000003 FIRST-NEEDLE <b>not markup</b>")
    assert now.locator("mark").first.inner_text() == "NEEDLE"
    assert box.locator("b").count() == 0
    assert box.evaluate("""el => { const r = el.querySelector('.act-log-now').getBoundingClientRect();
        const b = el.getBoundingClientRect(); return r.top >= b.top && r.bottom <= b.bottom; }""")
    find.press("Enter")
    expect(status).to_have_text("2 of 3")
    expect(now).to_contain_text("in the middle")
    find.press("Shift+Enter")
    find.press("Shift+Enter")
    expect(status).to_have_text("3 of 3")
    expect(now).to_contain_text("LAST-NEEDLE")
    step.get_by_role("button", name="Next").click()
    step.get_by_role("button", name="Next").click()
    expect(status).to_have_text("2 of 3")
    find.fill("nothing like this")
    expect(status).to_have_text("No matches")
    longest = max(page.evaluate("window.__long") or [0])
    assert longest < 200, f"a task took {longest} ms"

    # Open as text: the whole step as text/plain, never rendered as HTML.
    with page.context.expect_page() as opened:
        step.get_by_role("link", name="Open as text").click()
    text_page = opened.value
    text_page.wait_for_load_state()
    assert text_page.url == f"{site.url}/admin/api/runs/{run_id}/log.txt?job_id=build&step_id=1"
    body = text_page.locator("body").inner_text()
    assert "0000003 FIRST-NEEDLE <b>not markup</b>" in body and "0025000 LAST-NEEDLE" in body
    assert text_page.locator("b").count() == 0
    response = text_page.request.get(text_page.url)
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["x-content-type-options"] == "nosniff"
    text_page.close()


def test_reused_run_offers_run_again(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs/{site.ids['reused']}", wait=re.compile("^beta"))
    page.get_by_text("Reused result: nothing ran").wait_for()
    assert page.get_by_role("link", name=site.ids["passed"]).first.get_attribute("href") == f"/runs/{site.ids['passed']}"
    page.get_by_role("button", name="Run again").click()
    new_id = _wait_for_other_run(page)
    assert new_id != site.ids["reused"]
    assert site.run(new_id)["skip_reuse"] == 1
    site.db.finish_run(new_id, status="cancelled")


def test_an_idle_run_page_reads_no_logs(site: Seeded, open_page: Any) -> None:
    page, _ = open_page("about:blank")
    sent = _log_requests(page)
    details: list[str] = []
    page.on("request", lambda r: details.append(r.url) if r.url.endswith(f"/admin/api/runs/{site.ids['failed']}") else None)
    page.goto(f"{site.url}/runs/{site.ids['failed']}")
    _step(page, "2").locator("pre").get_by_text("test_refund_rounding").first.wait_for()
    page.wait_for_timeout(500)
    first = len(sent)
    assert first == 1
    # Nothing changes for a while, the window regains focus (run details refresh): no log reads.
    page.wait_for_timeout(3_500)
    page.evaluate("window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_timeout(1_000)
    assert len(sent) == first
    assert len(details) <= 3  # a finished run isn't polled


def _seed_big_running(site: Seeded, *, running_open: bool) -> tuple[str, int]:
    run_id = site.trigger(ref="big")
    site.set_running(run_id)
    # Just under the 2 MiB cap, so the live update still fits.
    big = "".join(f"{i:07d} " + "x" * 56 + "\n" for i in range((2 * 1024 * 1024 - 4096) // 65))
    site.step(run_id, "build", "1", "Huge", "passed" if not running_open else "running", big)
    site.step(run_id, "build", "2", "After", "running" if not running_open else "passed", "after\n")
    return run_id, len(big)


def test_opening_a_2mib_step_is_smooth_and_renders_only_visible_lines(site: Seeded, open_page: Any) -> None:
    run_id, size = _seed_big_running(site, running_open=False)
    assert size > 2_090_000
    init = """
      window.__long = [];
      // Only Chromium reports long tasks; other engines check the rest.
      if (PerformanceObserver.supportedEntryTypes.includes('longtask'))
        new PerformanceObserver((list) => { for (const e of list.getEntries()) window.__long.push(e.duration); })
          .observe({ type: 'longtask', buffered: true });
    """
    page, _ = open_page(f"{site.url}/runs/{run_id}", init=init)
    _toggle(page, "1").wait_for()
    page.wait_for_timeout(300)
    page.evaluate("window.__long = []")
    _toggle(page, "1").click()
    box = _step(page, "1").get_by_role("region", name="Log of Build / Huge")
    box.locator(".act-log-line").first.wait_for()
    page.wait_for_timeout(800)
    longest = max(page.evaluate("window.__long") or [0])
    assert longest < 200, f"a task took {longest} ms"
    rendered = box.locator(".act-log-line").count()
    assert 0 < rendered < 200
    # Scrolling shows other lines (still only those in view), text is selectable and copyable.
    box.evaluate("el => { el.scrollTop = el.scrollHeight / 2; }")
    page.wait_for_timeout(200)
    middle = box.locator(".act-log-line").first.inner_text()
    assert re.match(r"\d{7} x+", middle) and not middle.startswith("0000000")
    assert box.locator(".act-log-line").count() < 200
    grant_clipboard(page.context)
    _step(page, "1").get_by_role("button", name="Copy log").click()
    page.wait_for_timeout(300)
    copied = page.evaluate("navigator.clipboard.readText()")
    assert len(copied) == size
    site.db.finish_run(run_id, status="cancelled")


def test_a_live_update_of_1kb_in_a_2mib_step_is_small(site: Seeded, open_page: Any) -> None:
    run_id, _size = _seed_big_running(site, running_open=True)
    page, _ = open_page("about:blank")
    bodies: list[int] = []

    def on_response(response: Any) -> None:
        if urlparse(response.url).path == f"/admin/api/runs/{run_id}/logs":
            try:
                bodies.append(len(response.body()))
            except Exception:  # noqa: BLE001 (navigated away)
                pass

    page.on("response", on_response)
    page.goto(f"{site.url}/runs/{run_id}")
    box = _step(page, "1").get_by_role("region", name="Log of Build / Huge")
    box.locator(".act-log-line").first.wait_for()
    # The running step starts at its end, and keeps following while there.
    _poll(lambda: box.evaluate("b => b.scrollTop + b.clientHeight >= b.scrollHeight - 40"))
    page.wait_for_timeout(2_000)
    before = len(bodies)
    site.step(run_id, "build", "1", "Huge", "running", "z" * 1000 + "\nTHE-END\n")
    box.get_by_text("THE-END").wait_for(timeout=10_000)
    page.wait_for_timeout(300)
    new = bodies[before:]
    assert new and max(new) < 10 * 1024, new
    site.db.finish_run(run_id, status="cancelled")


def test_slot_lifecycle_text_never_overlaps_on_a_phone(site: Seeded, open_page: Any) -> None:
    """At 390 px the run ID wraps instead of running under the timestamp."""
    page, _ = open_page(f"{site.url}/runs/{site.ids['running']}", viewport=PHONE, wait=re.compile("^alpha"))
    page.get_by_role("list", name="Slot lifecycle").wait_for()
    overlaps = page.evaluate("""() => [...document.querySelectorAll('[aria-label="Slot lifecycle"] li')].flatMap((li) => {
        const leaves = [...li.querySelectorAll('*')].filter((e) => e.children.length === 0 && e.textContent.trim());
        const boxes = leaves.map((e) => [e.textContent.trim().slice(0, 24), e.getBoundingClientRect()]);
        const out = [];
        for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
          const [n, a] = boxes[i], [m, b] = boxes[j];
          if (a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom) out.push(n + ' X ' + m);
        }
        return out;
      })""")
    assert overlaps == []
    _no_sideways_scroll(page)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_run_details_accessibility_and_phone_layout(site: Seeded, open_page: Any, scheme: str) -> None:
    for key in ("failed", "running"):
        page, _ = open_page(f"{site.url}/runs/{site.ids[key]}", scheme=scheme, wait=re.compile("^alpha"))
        page.locator(".act-step").first.wait_for()
        page.locator("pre").first.wait_for()
        # Step rows are laid out in a row with gaps, not run together.
        assert page.locator(".act-step-btn").first.evaluate(
            "el => [getComputedStyle(el).display, getComputedStyle(el).columnGap]") == ["flex", "10px"]
        _no_sideways_scroll(page)
        assert _axe(page) == []
        _shot(page, f"run-{key}-desktop-{scheme}")
        page.get_by_role("radio", name="Plain output").click()
        page.get_by_role("region", name="Combined plain-text log").wait_for()
        assert _axe(page) == []
        phone, _ = open_page(f"{site.url}/runs/{site.ids[key]}", viewport=PHONE, scheme=scheme, wait=re.compile("^alpha"))
        phone.locator(".act-step").first.wait_for()
        _no_sideways_scroll(phone)
        assert _axe(phone) == []
        _shot(phone, f"run-{key}-phone-{scheme}")


FIRST_LOADS = [
    ("run", "failed"), ("run", "logs"), ("run", "nosteps"), ("run", "passed"), ("run", "running"),
    ("run", "queued"), ("page", "/"), ("page", "/runs"), ("page", "/runs?status=failed"),
    ("page", "/repos"), ("page", "/tokens"), ("page", "/activity"),
    ("page", "/backup"), ("page", "/github"), ("page", "/impact"),
]


def test_first_loads_use_every_preload_and_read_each_thing_once(site: Seeded, browser: Any) -> None:
    """ACT-51: index.html asks Chromium to preload the page's first reads; the app's own requests
    must reuse them (one request each, none unused), on every page and kind of run. Firefox and
    WebKit wouldn't reuse them, so they get the early script instead, which starts the same reads:
    the app must take each one (one request each) and leave none behind."""
    chromium = browser.browser_type.name == "chromium"
    opened = []
    for kind, value in FIRST_LOADS:
        url = f"{site.url}/runs/{site.ids[value]}" if kind == "run" else f"{site.url}{value}"
        context = browser.new_context(viewport=DESKTOP)
        page = context.new_page()
        watch = Watch(page)
        reads: list[str] = []
        page.on("request", lambda r, reads=reads: reads.append(r.url) if "/admin/api/" in r.url else None)
        page.goto(url)
        page.locator("h1").first.wait_for()
        page.wait_for_timeout(300)
        # What the first load read, before any refresh (Run details polls a running run).
        opened.append((url, context, page, watch, list(reads)))
    # Chromium warns about a preload left unused a few seconds after the load event.
    opened[-1][2].wait_for_timeout(3_500)
    for url, context, page, watch, reads in opened:
        hinted = page.evaluate(
            "() => [...document.querySelectorAll('link[rel=preload][as=fetch]')].map((l) => l.href)"
        )
        counts = {read: reads.count(read) for read in reads}
        assert {read: n for read, n in counts.items() if n > 1} == {}, url
        assert any(read.endswith("/admin/api/session") for read in reads), url
        # The code and CSS hints go to every engine.
        assert page.evaluate("() => document.querySelectorAll('link[rel=modulepreload]').length"), url
        early = page.evaluate(
            "() => [...document.querySelectorAll('script[data-act-ci-reads]')]"
            ".map((s) => s.getAttribute('data-act-ci-reads'))"
        )
        if not chromium:
            assert hinted == [] and len(early) == 1, url
            started = [site.url + read for read in early[0].split(" ")]
            # Started by the early script, then taken by the app: each sent once.
            assert set(started) <= set(reads), url
            # The app claimed them as its code loaded (lib/earlyReads.ts).
            assert page.evaluate("() => '__actCiEarlyReads' in window") is False, url
            hinted = started
        else:
            assert early == [], url
        assert hinted, url
        assert set(hinted) <= set(reads), url
        if "/runs/run_" in url and any(url.endswith(site.ids[k]) for k in ("failed", "logs", "passed")):
            # An ended run: its report, actions and open steps' logs came with the page.
            assert any(h.endswith("/report") for h in hinted), url
            assert any(h.endswith("/actions") for h in hinted), url
            assert any("/logs?steps=" in h for h in hinted), url
        if url.endswith(site.ids["running"]) or url.endswith(site.ids["queued"]):
            assert not any(h.endswith(("/report", "/actions")) or "/logs?" in h for h in hinted), url
        watch.check()
        context.close()
