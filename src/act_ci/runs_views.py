"""The Runs page's data for ``/admin/api/runs`` (ACT-47): runs, tabs and counts. Free of HTML and
request handling, like ``admin_views``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from act_ci.admin_views import SIDEBAR_RUN_LIMIT, filter_attention_runs
from act_ci.db import VALID_RUN_STATUSES, Database
from act_ci.models import Principal, RunPublicView
from act_ci.service import CiService

# The list shows one page of runs; Newer and Older reach every run the tabs count.
RUNS_PAGE_SIZE = 100
# Needs you looks at the newest runs only, as many as the sidebar's Needs you does.
ATTENTION_WINDOW = SIDEBAR_RUN_LIMIT
ATTENTION = "attention"


@dataclass(frozen=True)
class StepSummary:
    passed: int = 0
    failed: int = 0
    total: int = 0


@dataclass
class RunsList:
    runs: list[RunPublicView]
    repos: list[str]
    # The filters as applied: an unknown repo stays (it matches nothing), an unknown status
    # is dropped ("" for none), as the old Jinja page did.
    selected_repo: str
    selected_status: str
    # Every run of the selected repo, by status.
    tab_counts: dict[str, int]
    tab_total: int
    attention_count: int
    attention_has_failed: bool
    # How many runs match the filters (the selected tab's count), and where this page starts.
    total: int = 0
    offset: int = 0
    limit: int = RUNS_PAGE_SIZE
    step_summaries: dict[str, StepSummary] = field(default_factory=dict)


def clean_filters(repo: str | None, status: str | None) -> tuple[str | None, str]:
    clean_repo = repo.strip() if repo and repo.strip() else None
    raw_status = status.strip() if status and status.strip() else ""
    if raw_status != ATTENTION and raw_status not in VALID_RUN_STATUSES:
        raw_status = ""
    return clean_repo, raw_status


def count_runs(db: Database, repo: str | None) -> tuple[dict[str, int], int]:
    """Every run of the repo (or of all repos) by status, and in all: one grouped count."""
    where, params = ("WHERE repo_name = ?", (repo,)) if repo else ("", ())
    with db.connection(write=False) as conn:
        rows = conn.execute(
            f"SELECT status, COUNT(*) FROM runs {where} GROUP BY status", params
        ).fetchall()
    counts = {s: 0 for s in VALID_RUN_STATUSES}
    total = 0
    for status, n in rows:
        total += int(n)
        if status in counts:
            counts[status] = int(n)
    return counts, total


def attention_rows(db: Database, repo: str | None) -> list[dict[str, object]]:
    """The newest runs Needs you looks at: only the columns it uses, in list_runs' order."""
    where, params = ("WHERE repo_name = ?", (repo,)) if repo else ("", ())
    with db.connection(write=False) as conn:
        rows = conn.execute(
            f"""
            SELECT repo_name, requested_ref, status, job_filter FROM runs {where}
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (*params, ATTENTION_WINDOW),
        ).fetchall()
    return [dict(r) for r in rows]


def runs_list(
    svc: CiService,
    principal: Principal,
    repo: str | None,
    status: str | None,
    offset: int = 0,
) -> RunsList:
    clean_repo, selected_status = clean_filters(repo, status)
    offset = max(0, offset)
    repo_names = [r.name for r in svc.list_repos(principal)]
    tab_counts, tab_total = count_runs(svc.db, clean_repo)
    runs: list[RunPublicView]
    if selected_status == ATTENTION:
        attention: list[Any] = filter_attention_runs(
            svc.list_runs(principal, repo=clean_repo, limit=ATTENTION_WINDOW)
        )
        runs = attention[offset : offset + RUNS_PAGE_SIZE]
        total = len(attention)
    else:
        attention = filter_attention_runs(attention_rows(svc.db, clean_repo))
        runs = svc.list_runs(
            principal,
            repo=clean_repo,
            status=selected_status or None,
            limit=RUNS_PAGE_SIZE,
            offset=offset,
        )
        total = tab_counts[selected_status] if selected_status else tab_total
    counts = svc.db.count_run_steps_by_status([r.id for r in runs])
    summaries = {
        run_id: StepSummary(
            passed=c.get("passed", 0), failed=c.get("failed", 0), total=sum(c.values())
        )
        for run_id, c in counts.items()
    }
    return RunsList(
        runs=runs,
        repos=repo_names,
        selected_repo=clean_repo or "",
        selected_status=selected_status,
        tab_counts=tab_counts,
        tab_total=tab_total,
        attention_count=len(attention),
        attention_has_failed=any(_status(r) in ("failed", "timed_out") for r in attention),
        total=total,
        offset=offset,
        limit=RUNS_PAGE_SIZE,
        step_summaries=summaries,
    )


def _status(run: Any) -> str:
    return str(run["status"] if isinstance(run, dict) else run.status)
