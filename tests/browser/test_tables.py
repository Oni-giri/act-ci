"""Every data table, at the widths people use: phones (360, 390), a tablet (768), laptops and
desktops (1024 to 1920).

One pattern for every table (``TableBox`` in ``pages/TableBox.tsx``):
- No sideways page scroll at any width, and no sideways table scroll at 1024 px and up.
- Every button, link and field in a row is fully shown and on top (nothing paints over it), once
  scrolled to.
- No cell's content spills out of it. In a table row, text cut short ends with an ellipsis and
  keeps the whole of it in a title; on a phone card nothing is cut: values wrap.
- Rows are cards of label and value lines on phones, and table rows from 1024 px.
- No data is lost at any width: a column that goes on a narrow box shows its text in the row
  (a line under the row's name).
- The header cells pair with the row's cells, also in cards (for screen readers), and a card's
  visual label isn't read a second time.
- The box takes the focus (to scroll by keyboard) only when it scrolls.
- Long unbroken text (underscores, SHAs, paths) in every field a user or the API sets.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any, Iterator

import pytest

from act_ci import github_store as store
from tests.browser.conftest import LiveApp, start_live_app
from tests.browser.test_shell import open_page  # noqa: F401 - a fixture

pytestmark = pytest.mark.browser

# Underscores and hex aren't break opportunities: most of these are one long word.
LONG_REPO = "a_very_long_repository_name_that_keeps_going_and_going_to_test_wrapping"
LONG_TOKEN = "token_24_" + "x" * 72
LONG_REF = "feature/a_very_long_branch_name_that_would_widen_the_table_0123456789"
LONG_GROUP = "dependabot/npm_and_yarn/" + "a_very_long_package_name_" * 4
LONG_WF = ".github/workflows/a_very_long_workflow_file_name_for_nightly_integration.yml"
LONG_IMAGE = "ghcr.io/example_organisation/a_very_long_runner_image_name_for_tests:ubuntu_22.04_full"
LONG_ARTIFACT = "coverage_report_for_" + "a_very_long_module_name_" * 3
LONG_FILE = "index_" + "abcdef0123456789" * 6 + ".html"
LONG_CONTAINER = "act-CI-" + "a_very_long_job_name_" * 4 + "1"
LONG_RESULT = "skipped:_the_repository's_queue_was_full_" + "x" * 40
WIDTHS = (360, 390, 768, 960, 1024, 1180, 1280, 1440, 1920)


def _seed(app: Any) -> dict[str, Any]:
    from act_ci import schedules
    from act_ci.cgroup_ctl import MEASUREMENT_SOURCE_CGROUP_V2
    from act_ci.dep_cache import MIB
    from act_ci.models import TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    svc, db = app.state.service, app.state.db
    long = svc.create_repo_admin(
        name=LONG_REPO, git_url=f"https://github.com/example_organisation/{LONG_REPO}.git", default_image=LONG_IMAGE,
        credential_type="token", credential_value="github_pat_tables_seed",
        secrets_dict={"NPM_TOKEN": "s1", "DEPLOY_KEY": "s2"}, default_branch_secret_keys=["DEPLOY_KEY"],
    )
    db.set_repo_queue_limits(long["id"], max_active_runs=2, queue_priority=3)
    svc.create_repo_admin(name="api-gateway", git_url="https://github.com/example/api-gateway.git",
                          credential_type="none")
    svc.create_repo_admin(name="gitlab-repo", git_url="https://gitlab.example/a/b.git", credential_type="none")

    def trigger(repo: str, ref: str, **kw: Any) -> str:
        return svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo, ref=ref, **kw)).id

    finished = []
    for i in range(6):
        run_id = trigger(LONG_REPO, "main", workflow=LONG_WF)
        db.finish_run(run_id, status="failed" if i % 3 == 0 else "passed", exit_code=0)
        db.upsert_run_resources(run_id, peak_ram_bytes=(900 + i) * MIB, measurement_source=MEASUREMENT_SOURCE_CGROUP_V2)
        finished.append(run_id)
    for i in range(4):
        db.finish_run(trigger("api-gateway", "main", workflow=LONG_WF), status="passed", exit_code=0)
    running = trigger(LONG_REPO, LONG_REF, group=LONG_GROUP)
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET status = 'running', started_at = created_at WHERE id = ?", (running,))
    trigger("api-gateway", LONG_REF)  # queued: active too
    db.set_workflow_resource_limit(long["id"], LONG_WF, ram_mb=1024, cpus=2)

    for i, (name, role) in enumerate([(LONG_TOKEN, "operator"), ("ci-bot", "operator"), ("reader", "viewer"),
                                      ("old-agent", "operator")]):
        meta, _ = svc.create_token(name=name, role=role)
        if i == 0:
            svc.set_token_queue_limits_admin(meta["id"], max_active_runs=3, queue_priority=2)
        if i == 3:
            svc.revoke_token(meta["id"])

    for cron, event in [("0 3 * * *", "schedule"), ("*/15 * * * 1-5", "workflow_dispatch")]:
        made = schedules.create_schedule_admin(svc, long["id"], cron=cron, ref="main", workflow=LONG_WF, event=event)
        with db.connection(write=True) as conn:
            conn.execute(
                "UPDATE run_schedules SET last_run_id = ?, last_run_at = '2026-12-11T10:00:00Z', last_result = ? "
                "WHERE id = ?",
                (finished[0], LONG_RESULT, made["id"]),
            )

    store.add_pr_commit(db, repo_id=long["id"], pr_number=4242, head_sha="f" * 40,
                        head_ref="feature/a_very_long_fork_branch_name_" + "x" * 30, base_ref="main",
                        head_repo=f"stranger_with_a_long_name/{LONG_REPO}", is_fork=True,
                        state="awaiting_approval", source="poll")
    store.add_pr_commit(db, repo_id=long["id"], pr_number=4241, head_sha="e" * 40, head_ref="fix",
                        base_ref="main", head_repo=f"example_organisation/{LONG_REPO}", is_fork=False,
                        state="started", source="poll", run_id=finished[1])
    with db.connection(write=True) as conn:
        conn.execute("UPDATE github_pr_commits SET approved_by = 'a_maintainer_with_a_long_name', "
                     "approved_at = '2026-12-11T10:00:00Z' WHERE pr_number = 4241")

    for i in range(12):
        db.append_audit(source="api" if i % 3 else "mcp", token_id=None, token_name=LONG_TOKEN if i % 2 else "ci-bot",
                        role="operator", action="runs.trigger" if i % 2 else "backup.download",
                        repo_name=LONG_REPO if i % 2 else None, run_id=finished[0] if i % 4 == 1 else None,
                        result="ok" if i % 5 else "error:500")
    # A run's kept artifacts and its containers' peaks, with long names (the run page's tables).
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "1" / LONG_ARTIFACT / "reports" / LONG_FILE
        path.parent.mkdir(parents=True)
        path.write_bytes(b"<html>report</html>")
        svc.artifact_store().collect(finished[0], Path(td))
    db.record_sampled_peaks(finished[0], sampled_peak_ram_bytes=900 * MIB, containers=[
        {"container_id": "c1", "name": LONG_CONTAINER, "image": LONG_IMAGE, "peak_ram_bytes": 800 * MIB,
         "peak_cpu_percent": 150.0},
    ])
    return {"long_id": long["id"], "run_id": finished[0]}


@pytest.fixture(scope="module")
def tables_app(browser_name: str) -> Iterator[LiveApp]:
    with start_live_app(artifacts_max_mb=50) as live:
        live.seeded = _seed(live.app)  # type: ignore[attr-defined]
        yield live


# Every problem with the page's tables as laid out now (none: an empty list).
_CHECK_JS = r"""() => {
  const problems = [];
  const root = document.documentElement;
  if (root.scrollWidth > root.clientWidth) problems.push(`the page scrolls sideways (${root.scrollWidth} > ${root.clientWidth})`);
  const shown = (el) => el.getClientRects().length > 0;
  const boxes = [...document.querySelectorAll('main .act-tw')];
  if (!boxes.length) problems.push('no table');
  for (const box of boxes) {
    const name = box.getAttribute('aria-label') || 'table';
    const table = box.querySelector('table');
    const firstRow = table.querySelector('tbody tr');
    const display = getComputedStyle(firstRow).display;
    if (innerWidth <= 390 && display === 'table-row') problems.push(`${name}: rows aren't cards on a phone`);
    if (innerWidth >= 1024 && display !== 'table-row') problems.push(`${name}: rows are cards at ${innerWidth} px`);
    const scrolls = box.scrollWidth > box.clientWidth + 1;
    if (innerWidth >= 1024 && scrolls) problems.push(`${name}: scrolls sideways (${box.scrollWidth} > ${box.clientWidth})`);
    // Focusable only when it scrolls: keyboard users can scroll it, and it's no extra stop otherwise.
    if (scrolls !== (box.getAttribute('tabindex') === '0')) problems.push(`${name}: scrolls ${scrolls}, tabindex ${box.getAttribute('tabindex')}`);
    // Header cells pair with the row's cells, in cards too (screen readers still read a table).
    const displayed = (el) => getComputedStyle(el).display !== 'none';
    if (table.tHead) {
      const heads = [...table.querySelectorAll('thead th')].filter(displayed).length;
      for (const tr of table.querySelectorAll('tbody tr')) {
        const cells = [...tr.children].filter(displayed);
        if (cells.length === 1 && cells[0].colSpan > 1) continue;
        if (cells.length !== heads) { problems.push(`${name}: ${heads} headings over ${cells.length} cells`); break; }
      }
    }
    // No data lost: a cell that goes shows its text elsewhere in the row.
    for (const tr of table.querySelectorAll('tbody tr')) {
      const seen = tr.innerText.toLowerCase();
      for (const td of [...tr.children].filter((c) => !displayed(c))) {
        const words = [];
        const walk = document.createTreeWalker(td, NodeFilter.SHOW_TEXT);
        while (walk.nextNode()) words.push(...walk.currentNode.data.toLowerCase().split(/\s+/));
        const missing = words.filter((w) => w.length > 1 && !seen.includes(w));
        if (missing.length) { problems.push(`${name}: ${td.dataset.label || 'a cell'} is nowhere to see (${missing.slice(0, 3).join(' ')})`); break; }
      }
    }
    if (display !== 'table-row') {
      for (const td of table.querySelectorAll('tbody td[data-label]')) {
        if (!shown(td) || !td.textContent.trim()) continue;
        if (!getComputedStyle(td, '::before').content.includes(td.dataset.label)) {
          problems.push(`${name}: a card line without its label (${td.dataset.label})`);
          break;
        }
      }
    }
    // Every control: inside its box once scrolled to, and on top at both ends and in the middle.
    for (const el of table.querySelectorAll('tbody button, tbody a, tbody input, tbody select')) {
      if (!shown(el)) continue;
      el.scrollIntoView({ block: 'center', inline: 'nearest' });
      const r = el.getBoundingClientRect();
      const b = box.getBoundingClientRect();
      const what = `${name}: ${(el.getAttribute('aria-label') || el.textContent.trim() || el.tagName).slice(0, 60)}`;
      if (r.left < b.left - 1 || r.right > b.right + 1 || r.left < -1 || r.right > innerWidth + 1) {
        problems.push(`${what} isn't fully in view`);
        continue;
      }
      const y = r.top + r.height / 2;
      for (const x of [r.left + 2, r.left + r.width / 2, r.right - 2]) {
        const hit = document.elementFromPoint(x, y);
        if (!hit || !(hit === el || el.contains(hit))) {
          problems.push(`${what} is covered by ${hit ? hit.tagName + '.' + hit.className : 'nothing'}`);
          break;
        }
      }
    }
    box.scrollLeft = 0;
    // No cell's content spills out; text cut short has an ellipsis and its whole in a title.
    for (const td of table.querySelectorAll('tbody td')) {
      if (!shown(td)) continue;
      const text = td.textContent.trim().slice(0, 50);
      if (td.scrollWidth > td.clientWidth + 1) problems.push(`${name}: spills out of its cell: ${text}`);
      for (const el of td.querySelectorAll('*')) {
        // Fields scroll their own text; what's only for screen readers is 1 px wide on purpose.
        if (el.matches('input, select, textarea') || el.clientWidth <= 1 || el.scrollWidth <= el.clientWidth + 1) continue;
        const style = getComputedStyle(el);
        if (style.overflowX === 'visible') {
          if (style.display !== 'inline') problems.push(`${name}: spills out of its box: ${el.textContent.trim().slice(0, 50)}`);
          continue;
        }
        const whole = el.textContent.trim();
        if (display !== 'table-row') { problems.push(`${name}: cut on a phone card: ${whole.slice(0, 50)}`); continue; }
        if (style.textOverflow !== 'ellipsis') problems.push(`${name}: cut without an ellipsis: ${whole.slice(0, 50)}`);
        const titled = el.closest('[title]');
        if (!titled || !titled.title.includes(whole)) problems.push(`${name}: cut, and the whole isn't in a title: ${whole.slice(0, 50)}`);
      }
    }
  }
  return problems;
}"""


def _problems_at_every_width(page: Any) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {}
    for width in WIDTHS:
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(150)
        problems = page.evaluate(_CHECK_JS)
        if problems:
            found[width] = sorted(set(problems))[:12]
    return found


PAGES = [
    ("/runs", "Workflow runs"),
    ("/repos", "Repositories"),
    ("/tokens", "API tokens"),
    ("/github", "GitHub"),
    ("/repos/{long_id}/schedules", "Schedules"),
    ("/repos/{long_id}/limits", "Limits"),
    ("/activity", "Activity log"),
    ("/runs/{run_id}", "@ main"),
]


@pytest.mark.parametrize("path,title", PAGES, ids=[p.split("/")[-1].strip("{}") or "runs" for p, _ in PAGES])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_every_table_fits_at_every_width(tables_app: LiveApp, open_page: Any, path: str, title: str,
                                         scheme: str) -> None:
    url = tables_app.url + path.format(**tables_app.seeded)  # type: ignore[attr-defined]
    page, _ = open_page(url, scheme=scheme, wait=None)
    page.get_by_role("heading", name=title, level=1).first.wait_for()
    page.locator("main .act-tw tbody tr").first.wait_for()
    assert _problems_at_every_width(page) == {}


def test_a_long_name_is_cut_with_an_ellipsis_and_kept_whole(tables_app: LiveApp, open_page: Any) -> None:
    """The long repository name ends in an ellipsis, its title is the whole name, and its row's
    actions name it in full."""
    page, _ = open_page(f"{tables_app.url}/repos", wait=None)
    name = page.locator("main .act-tw tbody").get_by_title(LONG_REPO, exact=True)
    name.wait_for()
    assert name.evaluate("el => el.scrollWidth > el.clientWidth && getComputedStyle(el).textOverflow === 'ellipsis'")
    page.get_by_role("button", name=f"Run HEAD of {LONG_REPO}").wait_for()


@pytest.mark.parametrize("path,title", PAGES, ids=[p.split("/")[-1].strip("{}") or "runs" for p, _ in PAGES])
def test_no_table_scrolls_from_1024_px(tables_app: LiveApp, open_page: Any, path: str, title: str) -> None:
    """Every 10 px from 1024 to 1920 (the boxes cross 640 and 900 px of width on the way): no table
    scrolls sideways, and the page never does at any width from 300 px."""
    url = tables_app.url + path.format(**tables_app.seeded)  # type: ignore[attr-defined]
    page, _ = open_page(url, wait=None)
    page.get_by_role("heading", name=title, level=1).first.wait_for()
    page.locator("main .act-tw tbody tr").first.wait_for()
    found = {}
    for width in [*range(300, 1024, 20), *range(1024, 1930, 10)]:
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(30)
        wide = page.evaluate("""(w) => {
          const out = [];
          const root = document.documentElement;
          if (root.scrollWidth > root.clientWidth) out.push('page ' + root.scrollWidth);
          if (w >= 1024) for (const b of document.querySelectorAll('main .act-tw')) {
            if (b.scrollWidth > b.clientWidth + 1) out.push(b.getAttribute('aria-label') + ' ' + b.scrollWidth + '/' + b.clientWidth);
          }
          return out;
        }""", width)
        if wide:
            found[width] = wide
    assert found == {}


def test_card_labels_are_read_once_and_cells_keep_their_headers(tables_app: LiveApp, open_page: Any) -> None:
    """On a phone the cards keep the table's header and cell pairing, and a cell's name is its
    value alone: the visible label isn't read again."""
    page, _ = open_page(f"{tables_app.url}/tokens", viewport={"width": 360, "height": 800}, wait=None)
    table = page.get_by_role("region", name="Issued tokens table").locator("table")
    table.locator("tbody tr").first.wait_for()
    snapshot = table.aria_snapshot()
    assert 'columnheader "Last used"' in snapshot, snapshot
    assert 'cell "Status' not in snapshot and 'cell "Role' not in snapshot, snapshot


def test_a_runs_artifacts_and_containers_keep_long_names_whole(tables_app: LiveApp, open_page: Any) -> None:
    """The run page's two tables cut a long file, artifact, container or image name, and keep it
    whole in its title."""
    url = tables_app.url + "/runs/{run_id}".format(**tables_app.seeded)  # type: ignore[attr-defined]
    page, _ = open_page(url, wait=None)
    artifacts = page.get_by_role("region", name="Kept artifacts table")
    containers = page.get_by_role("region", name="Peak RAM per container table")
    artifacts.wait_for()
    for box, names in ((artifacts, (LONG_ARTIFACT, f"reports/{LONG_FILE}")), (containers, (LONG_CONTAINER, LONG_IMAGE))):
        for name in names:
            cut = box.locator(f'.act-clip[title="{name}"]')
            assert cut.count() == 1, name
            assert cut.evaluate("(el) => el.scrollWidth > el.clientWidth"), name


@pytest.mark.parametrize("width", [768, 1024, 1180, 1440])
def test_a_schedules_fields_line_up(tables_app: LiveApp, open_page: Any, width: int) -> None:
    """A schedule's fields share one line, even when its runs show under the workflow."""
    url = tables_app.url + "/repos/{long_id}/schedules".format(**tables_app.seeded)  # type: ignore[attr-defined]
    page, _ = open_page(url, wait=None)
    page.set_viewport_size({"width": width, "height": 900})
    row = page.get_by_role("region", name="Schedules table").locator("tbody tr").first
    row.wait_for()
    tops = row.locator("input.om-fld").evaluate_all("(els) => els.map((el) => Math.round(el.getBoundingClientRect().top))")
    assert len(tops) == 4 and max(tops) - min(tops) <= 2, tops


@pytest.mark.parametrize("width", [768, 1024, 1280, 1440, 1920])
def test_a_fork_branch_to_approve_shows_whole(tables_app: LiveApp, open_page: Any, width: int) -> None:
    """Before approving a fork's commit, its source repository and branch can be read in full,
    without a title (touch screens have none), on lines wide enough to read: never a few letters
    per line."""
    page, _ = open_page(tables_app.url + "/github", wait=None)
    page.set_viewport_size({"width": width, "height": 900})
    row = page.get_by_role("region", name="Waiting commits table").locator("tbody tr").first
    row.wait_for()
    assert f"stranger_with_a_long_name/{LONG_REPO}" in row.inner_text()
    assert "feature/a_very_long_fork_branch_name_" + "x" * 30 in row.inner_text().replace("\n", "")
    source = row.locator(".act-adm-from")
    # (Boxes only: Firefox gives an inline element a scroll width but no client width.)
    cut = source.evaluate("""(el) => [el, ...el.querySelectorAll('*')].filter((e) => getComputedStyle(e).display !== 'inline'
      && (e.scrollWidth > e.clientWidth + 1 || getComputedStyle(e).textOverflow === 'ellipsis')).map((e) => e.outerHTML)""")
    assert cut == []
    # At least 10rem wide (160 px), so a usual branch name ("feature/pr-8") reads on one line.
    assert source.evaluate("(el) => el.getBoundingClientRect().width") >= 160


@pytest.mark.parametrize("width", [390, 1024, 1440])
def test_a_rows_field_problems_show_whole_under_it(tables_app: LiveApp, open_page: Any, width: int) -> None:
    """A row's form checks its fields before sending: each problem shows under the row, whole and
    inside the table, as a card on a phone or a line across the table on a wider screen."""
    page, _ = open_page(tables_app.url + "/tokens", wait=None)
    page.set_viewport_size({"width": width, "height": 900})
    for path in ("/tokens", "/github"):
        if path == "/tokens":
            page.goto(tables_app.url + path)
            page.get_by_label(f"Max active runs for {LONG_TOKEN}").fill("1001")
            page.get_by_role("button", name=f"Save queue limits for {LONG_TOKEN}").click()
            page.get_by_text(re.compile("^Max active runs must be a whole number")).wait_for()
        else:
            page.goto(tables_app.url + path)
            page.get_by_role("region", name="Waiting commits table").get_by_role("button", name="Approve and run").click()
            page.get_by_text("Enter your name to approve this commit.").wait_for()
        assert page.evaluate(_CHECK_JS) == [], path
        spills = page.evaluate("""() => [...document.querySelectorAll('.act-field-error')].filter((el) => {
          const r = el.getBoundingClientRect(), box = el.closest('.act-tw').getBoundingClientRect();
          return r.left < box.left - 1 || r.right > box.right + 1 || el.scrollWidth > el.clientWidth + 1;
        }).map((el) => el.textContent)""")
        assert spills == [], path


@pytest.mark.parametrize("width", [390, 1024])
def test_a_schedule_row_checks_its_fields_before_saving(tables_app: LiveApp, open_page: Any, width: int) -> None:
    """A blank cron or ref isn't sent: the problem shows under the row (a card line on a phone),
    linked to its field, which takes the focus."""
    url = tables_app.url + "/repos/{long_id}/schedules".format(**tables_app.seeded)  # type: ignore[attr-defined]
    page, _ = open_page(url, wait=None)
    page.set_viewport_size({"width": width, "height": 900})
    cron = page.get_by_label("Cron expression for schedule", exact=False).first
    cron.fill("")
    page.get_by_role("button", name=re.compile("^Save schedule #")).first.click()
    problem = page.get_by_text("Enter a cron expression, for example 0 3 * * *")
    problem.wait_for()
    assert cron.get_attribute("aria-invalid") == "true"
    assert problem.get_attribute("id") in (cron.get_attribute("aria-describedby") or "").split()
    assert cron.evaluate("(el) => el === document.activeElement")
    assert page.get_by_text(re.compile("wasn't saved")).count() == 0
    # Five fields, or a shortcut.
    cron.fill("0 3 * *")
    page.get_by_role("button", name=re.compile("^Save schedule #")).first.click()
    page.get_by_text(re.compile("^Use 5 fields")).wait_for()
    assert page.evaluate(_CHECK_JS) == []
    # Fixed, the problem goes as the field changes, and the row saves.
    cron.fill("0 4 * * *")
    assert page.get_by_text(re.compile("^Use 5 fields")).count() == 0
    page.get_by_role("button", name=re.compile("^Save schedule #")).first.click()
    page.get_by_text("Schedule saved").wait_for()
