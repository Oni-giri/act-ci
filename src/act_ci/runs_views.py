"""The Runs page's data, shared by the Jinja page and ``/admin/api/runs`` (ACT-47), so both UIs
show the same runs, tabs and counts. Free of HTML and request handling, like ``admin_views``."""

from __future__ import annotations

from dataclasses import dataclass, field

from act_ci.admin_views import filter_attention_runs
from act_ci.db import VALID_RUN_STATUSES
from act_ci.models import Principal, RunPublicView
from act_ci.service import CiService

# The tabs count the newest runs of the selected repo; the list shows fewer.
RUNS_TAB_LIMIT = 200
RUNS_LIST_LIMIT = 100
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
    # is dropped ("" for none), as the Jinja page does.
    selected_repo: str
    selected_status: str
    tab_counts: dict[str, int]
    tab_total: int
    attention_count: int
    attention_has_failed: bool
    step_summaries: dict[str, StepSummary] = field(default_factory=dict)


def clean_filters(repo: str | None, status: str | None) -> tuple[str | None, str]:
    clean_repo = repo.strip() if repo and repo.strip() else None
    raw_status = status.strip() if status and status.strip() else ""
    if raw_status != ATTENTION and raw_status not in VALID_RUN_STATUSES:
        raw_status = ""
    return clean_repo, raw_status


def runs_list(
    svc: CiService, principal: Principal, repo: str | None, status: str | None
) -> RunsList:
    clean_repo, selected_status = clean_filters(repo, status)
    repo_names = [r.name for r in svc.list_repos(principal)]
    scoped = svc.list_runs(principal, repo=clean_repo, status=None, limit=RUNS_TAB_LIMIT)
    tab_counts = {s: 0 for s in VALID_RUN_STATUSES}
    for r in scoped:
        if r.status in tab_counts:
            tab_counts[r.status] += 1
    attention = filter_attention_runs(scoped)
    if selected_status == ATTENTION:
        runs = attention[:RUNS_LIST_LIMIT]
    elif selected_status:
        runs = svc.list_runs(
            principal, repo=clean_repo, status=selected_status, limit=RUNS_LIST_LIMIT
        )
    else:
        # The same rows the unfiltered list query would return: the newest, in the same order.
        runs = scoped[:RUNS_LIST_LIMIT]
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
        tab_total=len(scoped),
        attention_count=len(attention),
        attention_has_failed=any(r.status in ("failed", "timed_out") for r in attention),
        step_summaries=summaries,
    )
