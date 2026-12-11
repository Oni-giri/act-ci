"""Every data table, at the widths people use: phones (360, 390), a tablet (768), laptops and
desktops (1024 to 1920).

One pattern for every table (``TableBox`` in ``components/TableBox.tsx``):
- No sideways page scroll at any width, and no sideways table scroll at 1024 px and up.
- Every button, link and field in a row is fully shown and on top (nothing paints over it), once
  scrolled to.
- No cell's content spills out of it; text cut short ends with an ellipsis and keeps the whole of
  it in a title.
- Rows are cards of label and value lines on phones, and table rows from 1024 px.
- The box takes the focus (to scroll by keyboard) only when it scrolls.
"""

from __future__ import annotations

from typing import Any, Iterator

import pytest

from act_ci import github_store as store
from tests.browser.conftest import LiveApp, start_live_app
from tests.browser.test_shell import open_page  # noqa: F401 - a fixture

pytestmark = pytest.mark.browser

LONG_REPO = "a-very-long-repository-name-that-keeps-going-and-going-to-test-wrapping"
LONG_TOKEN = "token-24-" + "x" * 72
LONG_REF = "feature/a-very-long-branch-name-that-would-widen-the-table-0123456789"
LONG_WF = ".github/workflows/a-very-long-workflow-file-name-for-nightly-integration.yml"
WIDTHS = (360, 390, 768, 960, 1024, 1280, 1440, 1920)


def _seed(app: Any) -> dict[str, Any]:
    from act_ci import schedules
    from act_ci.cgroup_ctl import MEASUREMENT_SOURCE_CGROUP_V2
    from act_ci.dep_cache import MIB
    from act_ci.models import TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    svc, db = app.state.service, app.state.db
    long = svc.create_repo_admin(
        name=LONG_REPO, git_url=f"https://github.com/example-organisation/{LONG_REPO}.git",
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
    running = trigger(LONG_REPO, LONG_REF)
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
                (finished[0], "Started run, which then failed on a step", made["id"]),
            )

    store.add_pr_commit(db, repo_id=long["id"], pr_number=4242, head_sha="f" * 40,
                        head_ref="feature/a-very-long-fork-branch-name", base_ref="main",
                        head_repo=f"stranger-with-a-long-name/{LONG_REPO}", is_fork=True,
                        state="awaiting_approval", source="poll")
    store.add_pr_commit(db, repo_id=long["id"], pr_number=4241, head_sha="e" * 40, head_ref="fix",
                        base_ref="main", head_repo=f"example-organisation/{LONG_REPO}", is_fork=False,
                        state="started", source="poll", run_id=finished[1])
    with db.connection(write=True) as conn:
        conn.execute("UPDATE github_pr_commits SET approved_by = 'a-maintainer-with-a-long-name', "
                     "approved_at = '2026-12-11T10:00:00Z' WHERE pr_number = 4241")

    for i in range(12):
        db.append_audit(source="api" if i % 3 else "mcp", token_id=None, token_name=LONG_TOKEN if i % 2 else "ci-bot",
                        role="operator", action="runs.trigger" if i % 2 else "backup.download",
                        repo_name=LONG_REPO if i % 2 else None, run_id=finished[0] if i % 4 == 1 else None,
                        result="ok" if i % 5 else "error:500")
    return {"long_id": long["id"]}


@pytest.fixture(scope="module")
def tables_app(browser_name: str) -> Iterator[LiveApp]:
    with start_live_app() as live:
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
    if (display === 'table-row' && table.tHead) {
      const heads = [...table.querySelectorAll('thead th')].filter(shown).length;
      for (const tr of table.querySelectorAll('tbody tr')) {
        const cells = [...tr.children].filter(shown);
        if (cells.length === 1 && cells[0].colSpan > 1) continue;
        if (cells.length !== heads) { problems.push(`${name}: ${heads} headings over ${cells.length} cells`); break; }
      }
    } else {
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
]


@pytest.mark.parametrize("path,title", PAGES, ids=[p.split("/")[-1] or "runs" for p, _ in PAGES])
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
