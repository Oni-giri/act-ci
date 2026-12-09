"""Rerun only the failed jobs of a finished run (ACT-37).

act runs one job per ``-j``, and runs the jobs that job ``needs`` with it. So each failed job
gets its own partial run (like a run of one job, ACT-26), queued like any other run:

- Same commit SHA, workflow, event, private flag, overlay files and replacement workflow as
  the original. Never the branch's newer commits.
- Same trust: the runner treats a rerun like the run it reruns (see
  ``github_store.pr_commit_for_run_or_original``). Fork pull request runs can't be rerun at
  all, because each fork run needs an admin to approve its commit.
- Everything else is decided now, as for a new run: secrets marked default branch only, Docker
  inside jobs, RAM and CPU limits, drain mode and the fair queue. Results are never reused.
- Jobs a failed job needs run again with it, so their outputs exist. Jobs that were skipped
  because a job they need failed aren't rerun.
"""

from __future__ import annotations

import re
import sqlite3
from typing import TYPE_CHECKING, Any

from act_ci import github_store
from act_ci.models import (
    NotFoundError,
    Principal,
    RerunFailedJobsResponse,
    RerunLinkView,
    ValidationApiError,
)

if TYPE_CHECKING:
    from act_ci.service import CiService

ACTION = "runs.rerun_failed"
# Steps Act-CI adds itself, and act output that isn't part of a job: ``__act__`` holds act's
# plain-text output, such as "Error: Job 'test' failed", and ends failed with the run.
NOT_JOBS = frozenset({"__system__", "__workflow__", "__act__"})
MAX_RERUN_JOBS = 20
FULL_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class _RerunsActive(Exception):
    def __init__(self, run_id: str) -> None:
        super().__init__(run_id)
        self.run_id = run_id


def partial_reason(original: str | None) -> str | None:
    """The text shown for a rerun of failed jobs, in the UI, API and MCP."""
    return f"partial — reruns failed jobs of run {original}" if original else None


def rerun_links(svc: CiService, run_id: str) -> list[RerunLinkView]:
    return [
        RerunLinkView(run_id=r["id"], job=r.get("job_filter"), status=r["status"])
        for r in svc.db.list_reruns_of(run_id)
    ]


def rerunnable_jobs(svc: CiService, row: dict[str, Any]) -> list[str]:
    """The failed job IDs of a finished run, or an empty list. For the run page's button."""
    if row["status"] in ("queued", "running"):
        return []
    try:
        return _failed_jobs(svc, row["id"], timed_out=row["status"] == "timed_out")
    except ValidationApiError:
        return []


def is_pseudo_job(job_id: str) -> bool:
    """Job IDs that aren't workflow jobs: Act-CI's own steps and act's output."""
    return job_id in NOT_JOBS


def _failed_jobs(svc: CiService, run_id: str, *, timed_out: bool = False) -> list[str]:
    """Failed job IDs. In a timed-out run, the jobs that were still running when it timed out
    (their steps end ``cancelled``) count as failed too: those are the ones worth rerunning."""
    from act_ci.service import validate_job_id

    jobs = [
        j
        for j in svc.db.failed_job_ids(run_id, include_cancelled=timed_out)
        if not is_pseudo_job(j)
    ]
    for job in jobs:
        try:
            validate_job_id(job)
        except ValidationApiError:
            raise ValidationApiError(
                f"A failed job's ID can't be passed to act on its own: {job!r}. "
                "Use Re-run commit instead."
            ) from None
    return jobs


def rerun_failed_jobs(
    svc: CiService, principal: Principal, run_id: str
) -> RerunFailedJobsResponse:
    svc._require_role(principal, ("admin", "operator"), action=ACTION, run_id=run_id)
    row = svc.db.get_run(run_id)
    if not row:
        svc._audit(principal, ACTION, "not_found", run_id=run_id)
        raise NotFoundError(f"Run '{run_id}' not found")
    repo_row = svc.db.get_repo_by_id(row["repo_id"])
    if not repo_row:
        raise NotFoundError(f"Repository for run '{run_id}' no longer exists")

    def refuse(reason: str, message: str) -> ValidationApiError:
        svc._audit(principal, ACTION, reason, repo_name=repo_row["name"], run_id=run_id)
        return ValidationApiError(message)

    if row["status"] in ("queued", "running"):
        raise refuse(
            "invalid_request:active",
            f"Nothing to rerun yet: run {run_id} is still {row['status']}. "
            "Wait until it finishes.",
        )
    pr_commit = github_store.pr_commit_for_run_or_original(svc.db, run_id)
    if pr_commit and pr_commit["is_fork"]:
        raise refuse(
            "denied:fork_pull_request",
            "Fork pull request runs can't be rerun: each run needs an admin to approve its "
            "commit on the GitHub page",
        )
    commit_sha = str(row.get("commit_sha") or "").lower()
    if not FULL_SHA_RE.fullmatch(commit_sha):
        raise refuse(
            "invalid_request:no_commit",
            f"Nothing to rerun: run {run_id} never checked out a commit, so no job ran",
        )
    # A commit Act-CI also saw in a fork pull request is checked when the rerun checks it out,
    # as for Re-run commit: the runner refuses it unless it's the head of one of the
    # repository's branches (a fast-forward merged pull request), so it never runs fork code
    # with secrets (ACT-3).
    masker = svc.build_masker_for_repo(repo_row)
    try:
        jobs = _failed_jobs(svc, run_id, timed_out=row["status"] == "timed_out")
    except ValidationApiError as exc:
        raise refuse("invalid_request:job_id", masker.mask(exc.detail)) from None
    if not jobs:
        raise refuse(
            "invalid_request:no_failed_jobs",
            f"Nothing to rerun: no job failed in run {run_id}. If it failed before or outside "
            "its jobs (for example act or Act-CI reported an error), use Re-run commit instead.",
        )
    if len(jobs) > MAX_RERUN_JOBS:
        raise refuse(
            "invalid_request:too_many_jobs",
            f"{len(jobs)} jobs failed, more than {MAX_RERUN_JOBS}: use Re-run commit instead",
        )

    resources_row = svc.db.get_run_resources(run_id) or {}
    req_ram = (
        resources_row.get("requested_ram_mb")
        if resources_row.get("ram_limit_source") == "request"
        else None
    )
    req_cpus = (
        resources_row.get("requested_cpus")
        if resources_row.get("cpu_limit_source") == "request"
        else None
    )
    try:
        ram_mb, ram_src, cpus, cpu_src = svc._resolve_run_limits(
            repo_row=repo_row,
            workflow_path=None if row["has_replacement_workflow"] else row["workflow_path"],
            req_ram_mb=req_ram,
            req_cpus=req_cpus,
        )
    except ValidationApiError as exc:
        raise refuse(f"invalid_request:{exc.detail}", exc.detail) from None

    def link(conn: sqlite3.Connection, new_row: dict[str, Any]) -> None:
        conn.execute(
            "UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (run_id, new_row["id"])
        )

    created: list[dict[str, Any]] = []
    try:
        # One transaction for every job's run: two clicks can't both start reruns, and a
        # failure part way leaves none of them queued.
        with svc.db.connection(write=True) as conn:
            active = conn.execute(
                "SELECT id FROM runs WHERE rerun_of_run_id = ? "
                "AND status IN ('queued', 'running') LIMIT 1",
                (run_id,),
            ).fetchone()
            if active is not None:
                raise _RerunsActive(active["id"])
            for job in jobs:
                new_row, _ = svc.db.create_run_and_cancel_outdated(
                    repo_id=repo_row["id"],
                    repo_name=repo_row["name"],
                    requested_ref=commit_sha,
                    workflow_path=row["workflow_path"],
                    event_name=row["event_name"],
                    is_private=bool(row["is_private"]),
                    has_overlay=bool(row["has_overlay"]),
                    has_replacement_workflow=bool(row["has_replacement_workflow"]),
                    encrypted_payload=row["encrypted_payload"] or "",
                    callback_url=None,
                    triggered_by=principal.token_name,
                    run_group=row.get("run_group"),
                    requested_ram_mb=ram_mb,
                    requested_cpus=cpus,
                    ram_limit_source=ram_src,
                    cpu_limit_source=cpu_src,
                    allow_dind=bool(svc.settings.allow_dind_jobs and repo_row.get("allow_dind")),
                    job_filter=job,
                    skip_reuse=True,
                    token_id=principal.token_id,
                    in_transaction=link,
                    connection=conn,
                )
                created.append(new_row)
    except _RerunsActive as exc:
        raise refuse(
            "invalid_request:reruns_active",
            f"Failed jobs of run {run_id} are already being rerun (run {exc.run_id}). "
            "Wait until those runs finish.",
        ) from None
    for job, new_row in zip(jobs, created):
        svc._audit(
            principal, ACTION, f"ok:from={run_id}:job={job}",
            repo_name=repo_row["name"], run_id=new_row["id"],
        )
    if svc.on_run_enqueued:
        svc.on_run_enqueued()
    wait_reasons = svc._queued_wait_reasons(principal)
    views = []
    for new_row in created:
        fresh = svc.db.get_run(new_row["id"]) or new_row
        views.append(
            svc._serialize_run(
                fresh, principal, masker, svc.db.get_run_resources(fresh["id"]),
                wait_reason=wait_reasons.get(fresh["id"]),
            )
        )
    return RerunFailedJobsResponse(
        rerun_of_run_id=run_id, jobs=[masker.mask(j) for j in jobs], runs=views
    )
