"""The Runs and Run details routes of ``/admin/api`` (ACT-47).

They call the same ``CiService`` methods as ``/api/v1`` and MCP, as the admin, with the same checks
as every ``/admin/api`` route (``new_admin_api_router``: access, then CSRF and origin for
changes, before the body is read). Run details, its report and logs are ACT-43's routes in
``admin_api``.

Read routes build their JSON themselves (no second validation of up to 100 runs); their models
describe it for the generated types, and a test checks real responses against them.
"""

from __future__ import annotations

from typing import Any

from fastapi import Query, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from act_ci import github_store, rerun_failed
from act_ci.admin_api import new_admin_api_router
from act_ci.admin_api_runs_models import (
    AdminClearLogsRequest,
    AdminDrainRequest,
    AdminLogRetention,
    AdminLogsCleared,
    AdminRerunFailed,
    AdminRunActions,
    AdminRunCreated,
    AdminRunsList,
    AdminTriggerRun,
)
from act_ci.admin_api_models import AdminRun
from act_ci.live_logs import ADMIN_PRINCIPAL
from act_ci.log_reads import json_response
from act_ci.models import NotFoundError, QueueStatusView, TriggerRunRequest
from act_ci.runs_views import runs_list
from act_ci.service import CiService

# The age the Clear old logs dialog selects first.
DEFAULT_LOG_RETENTION_DAYS = 30
MAX_FILTER_CHARS = 256
# Run IDs are "run_" and 16 hex digits; a cursor is one.
MAX_RUN_ID_CHARS = 64

router = new_admin_api_router()


def _svc(request: Request) -> CiService:
    return request.app.state.service


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def format_bytes(n: int) -> str:
    """A size for people: ``512 B``, ``4.0 KB``, ``1.5 MB``, ``2.0 GB``."""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


# ---- Runs ----


@router.get("/runs", response_model=AdminRunsList)
def admin_runs(
    request: Request,
    repo: str | None = Query(default=None, max_length=MAX_FILTER_CHARS),
    status: str | None = Query(default=None, max_length=MAX_FILTER_CHARS),
    before: str | None = Query(default=None, max_length=MAX_RUN_ID_CHARS),
    after: str | None = Query(default=None, max_length=MAX_RUN_ID_CHARS),
) -> Response:
    """The Runs page: one page of runs (from the run ``before`` or ``after`` it), tab counts, Needs you, step results and the queue (sync:
    a worker thread). Polled every 5 s while a run is active, else every 30 s. Reads no logs."""
    svc = _svc(request)
    data = runs_list(svc, ADMIN_PRINCIPAL, repo, status, before=before or None, after=after or None)
    return json_response(
        {
            "runs": [r.model_dump() for r in data.runs],
            "repos": data.repos,
            "selected_repo": data.selected_repo,
            "selected_status": data.selected_status,
            "tab_counts": data.tab_counts,
            "tab_total": data.tab_total,
            "attention_count": data.attention_count,
            "attention_has_failed": data.attention_has_failed,
            "total": data.total,
            "offset": data.offset,
            "limit": data.limit,
            "step_summaries": {
                run_id: {"passed": s.passed, "failed": s.failed, "total": s.total}
                for run_id, s in data.step_summaries.items()
            },
            "queue": svc.current_queue_status().model_dump(),
        }
    )


@router.post("/runs", response_model=AdminRunCreated)
def admin_trigger_run(body: AdminTriggerRun, request: Request) -> AdminRunCreated:
    """Run a workflow (Run workflow, Re-run commit)."""
    optional: dict[str, Any] = {}
    if body.group is not None:
        # Unset when blank, so the repository's default group still applies.
        optional["group"] = body.group
    run = _svc(request).trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(
            repo=body.repo,
            ref=body.ref,
            workflow=body.workflow,
            event=body.event,
            private=body.private,
            ram_mb=body.ram_mb,
            cpus=body.cpus,
            job=body.job,
            **optional,
        ),
    )
    return AdminRunCreated(
        run=AdminRun.model_validate(run.model_dump()),
        merged_into_existing=bool(run.merged_into_existing),
    )


@router.post("/runs/{run_id}/cancel", response_model=AdminRun)
def admin_cancel_run(run_id: str, request: Request) -> AdminRun:
    """Stop a run. It may still be ``running`` until the runner stops it."""
    run = _svc(request).cancel_run(ADMIN_PRINCIPAL, run_id)
    return AdminRun.model_validate(run.model_dump())


@router.post("/runs/{run_id}/run-again", response_model=AdminRun)
def admin_run_again(run_id: str, request: Request) -> AdminRun:
    """Run the same commit and settings again, never reusing a result (a reused run's Run
    again)."""
    run = _svc(request).run_again(ADMIN_PRINCIPAL, run_id)
    return AdminRun.model_validate(run.model_dump())


@router.post("/runs/{run_id}/rerun-failed", response_model=AdminRerunFailed)
def admin_rerun_failed(run_id: str, request: Request) -> AdminRerunFailed:
    """Queue one partial run per failed job of a finished run, at the same commit (ACT-37)."""
    result = _svc(request).rerun_failed_jobs(ADMIN_PRINCIPAL, run_id)
    return AdminRerunFailed(
        rerun_of_run_id=result.rerun_of_run_id,
        jobs=result.jobs,
        runs=[AdminRun.model_validate(r.model_dump()) for r in result.runs],
    )


@router.get("/runs/{run_id}/actions", response_model=AdminRunActions)
def admin_run_actions(run_id: str, request: Request) -> AdminRunActions:
    """Whether Re-run commit and Rerun failed jobs apply. Fetched once, and again when the run
    finishes; never polled (finding failed jobs reads the run's steps)."""
    svc = _svc(request)
    row = svc.db.get_run(run_id)
    if not row:
        raise NotFoundError(f"Run '{run_id}' not found")
    pr_commit = github_store.pr_commit_for_run_or_original(svc.db, run_id)
    fork_pr_run = bool(pr_commit and pr_commit["is_fork"])
    return AdminRunActions(
        can_rerun_commit=not fork_pr_run,
        rerun_jobs=[] if fork_pr_run else rerun_failed.rerunnable_jobs(svc, row),
    )


# ---- Queue and drain mode ----


@router.get("/queue", response_model=QueueStatusView)
def admin_queue(request: Request) -> QueueStatusView:
    return _svc(request).current_queue_status()


@router.put("/queue/drain", response_model=QueueStatusView)
def admin_set_drain(body: AdminDrainRequest, request: Request) -> QueueStatusView:
    """Turn drain mode on (no new runs start, active runs finish) or off."""
    return _svc(request).set_drain_mode(ADMIN_PRINCIPAL, body.draining)


# ---- Log retention ----


@router.get("/log-retention", response_model=AdminLogRetention)
def admin_log_retention(request: Request) -> AdminLogRetention:
    """Stored log sizes, and what each age choice would clear. Reads sizes, never logs."""
    summary = _svc(request).log_retention_summary_admin()
    return AdminLogRetention.model_validate(
        {**summary, "default_days": DEFAULT_LOG_RETENTION_DAYS}
    )


@router.post("/log-retention/clear", response_model=AdminLogsCleared)
async def admin_clear_logs(body: AdminClearLogsRequest, request: Request) -> AdminLogsCleared:
    """Clear the logs of runs that finished more than ``days`` ago, then compact the database
    (in a worker thread: it can take a while)."""
    days = body.days
    stats = await run_in_threadpool(_svc(request).clear_logs_older_than_admin, days)
    if stats["runs"]:
        message = (
            f"Cleared logs from {stats['runs']} {_plural(stats['runs'], 'run', 'runs')} older "
            f"than {days} days, freeing about {format_bytes(stats['bytes'])}"
        )
    else:
        message = f"No logs older than {days} days to clear"
    return AdminLogsCleared(runs=stats["runs"], bytes=stats["bytes"], days=days, message=message)
