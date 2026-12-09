"""Scheduled runs (ACT-39): admins start runs of a ref and workflow on a cron schedule in UTC.

Rules:
- Schedules live in the database with their next and last run times, so they survive restarts.
- After downtime, a schedule that was due starts one run, however many times it was missed.
- A schedule doesn't start a run while its previous run is still queued or running; that time
  is skipped.
- In drain mode schedules wait: no runs are created and nothing is skipped, so a due schedule
  starts one run when draining ends (or after the restart).
- Runs go through the normal start path (CiService.trigger_run), like a run started on the Runs
  page: fair queue, limits, default-branch-only secrets, outdated-run rules and the
  Docker-in-jobs setting all apply.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable

from pydantic import BaseModel

from act_ci import github_store
from act_ci.cron import CronError, CronExpression, parse_schedule
from act_ci.db import utc_now_iso
from act_ci.git_refs import unsafe_ref_reason
from act_ci.models import (
    ApiError,
    NotFoundError,
    Principal,
    TriggerRunRequest,
    ValidationApiError,
)

if TYPE_CHECKING:
    from act_ci.service import CiService

logger = logging.getLogger(__name__)

MIN_INTERVAL_MINUTES = 10
MAX_SCHEDULES_PER_REPO = 20
CHECK_SECONDS = 30.0
MAX_RESULT_CHARS = 300


class ScheduleView(BaseModel):
    id: int
    repo: str
    cron: str
    ref: str
    workflow: str | None = None
    event: str | None = None
    enabled: bool
    next_run_at: str | None = None
    last_run_at: str | None = None
    last_run_id: str | None = None
    last_result: str | None = None
    created_at: str
    updated_at: str


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def schedule_principal(schedule_id: int) -> Principal:
    """Who a scheduled run is started by. Like the admin UI, it has no token."""
    return Principal(
        role="admin", token_id=None, token_name=f"schedule #{schedule_id}", source="admin"
    )


# ---- Validation ----


def _clean_fields(
    svc: "CiService",
    repo_row: dict[str, Any],
    *,
    cron: str,
    ref: str,
    workflow: str | None,
    event: str | None,
) -> tuple[CronExpression, str, str | None, str | None]:
    from act_ci.service import EVENT_NAME_RE, validate_relative_workspace_path

    try:
        parsed = parse_schedule(cron, min_gap_minutes=MIN_INTERVAL_MINUTES)
    except CronError as exc:
        raise ValidationApiError(f"Schedule: {exc}") from None
    clean_ref = (ref or "").strip()
    if not clean_ref:
        raise ValidationApiError("Enter a branch, tag or commit to run, for example main")
    if len(clean_ref) > 256 or clean_ref.startswith("-") or "\x00" in clean_ref:
        raise ValidationApiError("Invalid git ref or commit SHA")
    reason = unsafe_ref_reason(clean_ref)
    if reason:
        raise ValidationApiError(f"Invalid git ref: {reason}")
    fork_reason = github_store.fork_ref_reason(svc.db, int(repo_row["id"]), clean_ref)
    if fork_reason:
        raise ValidationApiError(f"{fork_reason}: schedules can't run fork pull request code")
    clean_workflow: str | None = None
    if workflow and workflow.strip():
        if len(workflow.strip()) > 512:
            raise ValidationApiError("Workflow file path is too long")
        clean_workflow = validate_relative_workspace_path(workflow.strip())
    clean_event: str | None = None
    if event and event.strip():
        if not EVENT_NAME_RE.match(event.strip()):
            raise ValidationApiError(f"Invalid event name: {event.strip()}")
        clean_event = event.strip()
    return parsed, clean_ref, clean_workflow, clean_event


# ---- Storage ----


def _row(conn: sqlite3.Connection, schedule_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT s.*, r.name AS repo_name FROM run_schedules s JOIN repos r ON r.id = s.repo_id "
        "WHERE s.id = ?",
        (schedule_id,),
    ).fetchone()
    return dict(row) if row else None


def get_schedule(svc: "CiService", schedule_id: int) -> dict[str, Any] | None:
    with svc.db.connection() as conn:
        return _row(conn, schedule_id)


def list_schedule_rows(svc: "CiService", repo_id: int | None = None) -> list[dict[str, Any]]:
    sql = (
        "SELECT s.*, r.name AS repo_name FROM run_schedules s JOIN repos r ON r.id = s.repo_id"
    )
    args: tuple[Any, ...] = ()
    if repo_id is not None:
        sql += " WHERE s.repo_id = ?"
        args = (repo_id,)
    sql += " ORDER BY r.name, s.id"
    with svc.db.connection() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def to_view(row: dict[str, Any]) -> ScheduleView:
    return ScheduleView(
        id=int(row["id"]),
        repo=row["repo_name"],
        cron=row["cron"],
        ref=row["ref"],
        workflow=row.get("workflow_path"),
        event=row.get("event_name"),
        enabled=bool(row["enabled"]),
        next_run_at=row.get("next_run_at"),
        last_run_at=row.get("last_run_at"),
        last_run_id=row.get("last_run_id"),
        last_result=row.get("last_result"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ---- Admin (UI only: API tokens can't do admin actions) ----


def create_schedule_admin(
    svc: "CiService",
    repo_id: int,
    *,
    cron: str,
    ref: str,
    workflow: str | None = None,
    event: str | None = None,
    enabled: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    repo_row = svc.db.get_repo_by_id(repo_id)
    if not repo_row:
        raise NotFoundError(f"Repository id={repo_id} not found")
    parsed, clean_ref, clean_wf, clean_event = _clean_fields(
        svc, repo_row, cron=cron, ref=ref, workflow=workflow, event=event
    )
    current = now or _now()
    stamp = utc_now_iso()
    next_run = _iso(parsed.next_after(current)) if enabled else None
    with svc.db.connection(write=True) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM run_schedules WHERE repo_id = ?", (repo_id,)
        ).fetchone()[0]
        if count >= MAX_SCHEDULES_PER_REPO:
            raise ValidationApiError(
                f"A repository can have at most {MAX_SCHEDULES_PER_REPO} schedules"
            )
        cur = conn.execute(
            """
            INSERT INTO run_schedules
                (repo_id, cron, ref, workflow_path, event_name, enabled, next_run_at,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (repo_id, parsed.text, clean_ref, clean_wf, clean_event, 1 if enabled else 0,
             next_run, stamp, stamp),
        )
        row = _row(conn, int(cur.lastrowid or 0))
    assert row is not None
    return row


def update_schedule_admin(
    svc: "CiService",
    repo_id: int,
    schedule_id: int,
    *,
    cron: str,
    ref: str,
    workflow: str | None = None,
    event: str | None = None,
    enabled: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    existing = get_schedule(svc, schedule_id)
    if not existing or int(existing["repo_id"]) != repo_id:
        raise NotFoundError("Schedule not found")
    repo_row = svc.db.get_repo_by_id(repo_id)
    assert repo_row is not None
    parsed, clean_ref, clean_wf, clean_event = _clean_fields(
        svc, repo_row, cron=cron, ref=ref, workflow=workflow, event=event
    )
    current = now or _now()
    next_run = _iso(parsed.next_after(current)) if enabled else None
    with svc.db.connection(write=True) as conn:
        conn.execute(
            """
            UPDATE run_schedules
            SET cron = ?, ref = ?, workflow_path = ?, event_name = ?, enabled = ?,
                next_run_at = ?, updated_at = ?
            WHERE id = ? AND repo_id = ?
            """,
            (parsed.text, clean_ref, clean_wf, clean_event, 1 if enabled else 0, next_run,
             utc_now_iso(), schedule_id, repo_id),
        )
        row = _row(conn, schedule_id)
    if row is None:
        raise NotFoundError("Schedule not found")
    return row


def delete_schedule_admin(svc: "CiService", repo_id: int, schedule_id: int) -> bool:
    with svc.db.connection(write=True) as conn:
        cur = conn.execute(
            "DELETE FROM run_schedules WHERE id = ? AND repo_id = ?", (schedule_id, repo_id)
        )
        return cur.rowcount > 0


# ---- API and MCP (read only) ----


def list_schedules(
    svc: "CiService", principal: Principal, repo_name: str | None = None
) -> list[ScheduleView]:
    name = (repo_name or "").strip() or None
    svc._require_role(principal, ("admin", "operator"), action="schedules.list", repo_name=name)
    repo_id: int | None = None
    if name:
        repo_row = svc.db.get_repo_by_name(name)
        if not repo_row:
            svc._audit(principal, "schedules.list", "not_found:repo", repo_name=name)
            raise NotFoundError(f"Repository '{name}' not found")
        repo_id = int(repo_row["id"])
    views = [to_view(r) for r in list_schedule_rows(svc, repo_id)]
    svc._audit(principal, "schedules.list", "ok", repo_name=name)
    return views


# ---- Starting runs ----


def _set_result(
    conn: sqlite3.Connection,
    schedule_id: int,
    result: str,
    *,
    run_id: str | None = None,
    run_at: str | None = None,
) -> None:
    if run_id is not None:
        conn.execute(
            "UPDATE run_schedules SET last_result = ?, last_run_id = ?, last_run_at = ? "
            "WHERE id = ?",
            (result[:MAX_RESULT_CHARS], run_id, run_at, schedule_id),
        )
    else:
        conn.execute(
            "UPDATE run_schedules SET last_result = ? WHERE id = ?",
            (result[:MAX_RESULT_CHARS], schedule_id),
        )


class ScheduleRunner:
    """Starts due scheduled runs. ``tick`` does one check; ``start`` runs it every 30 seconds
    as a task on the app's event loop (the same way the GitHub poller runs)."""

    def __init__(
        self,
        service: "CiService",
        clock: Callable[[], datetime] | None = None,
        check_seconds: float = CHECK_SECONDS,
    ) -> None:
        self.service = service
        self.clock = clock or _now
        self.check_seconds = check_seconds
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def tick(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Start every due schedule once. Returns what happened to each one."""
        svc = self.service
        if svc.queue_control.draining:
            return []  # hold: nothing is started or skipped until draining ends
        current = now or self.clock()
        current_iso = _iso(current)
        with svc.db.connection() as conn:
            due = [
                dict(r)
                for r in conn.execute(
                    "SELECT id FROM run_schedules WHERE enabled = 1 AND next_run_at IS NOT NULL "
                    "AND next_run_at <= ? ORDER BY next_run_at, id",
                    (current_iso,),
                ).fetchall()
            ]
        results: list[dict[str, Any]] = []
        for item in due:
            try:
                outcome = self._fire(int(item["id"]), current)
            except Exception:
                logger.exception("Scheduled run %s failed unexpectedly", item["id"])
                continue
            if outcome is not None:
                results.append(outcome)
        return results

    def _fire(self, schedule_id: int, now: datetime) -> dict[str, Any] | None:
        svc = self.service
        now_iso = _iso(now)
        with svc.db.connection(write=True) as conn:
            row = _row(conn, schedule_id)
            if (
                row is None
                or not row["enabled"]
                or not row["next_run_at"]
                or row["next_run_at"] > now_iso
            ):
                return None
            try:
                next_run: str | None = _iso(CronExpression.parse(row["cron"]).next_after(now))
            except CronError as exc:
                next_run = None
                _set_result(conn, schedule_id, f"Not started: {exc}")
            # Claim this time first, so a failure never makes it fire again and again.
            conn.execute(
                "UPDATE run_schedules SET next_run_at = ? WHERE id = ?", (next_run, schedule_id)
            )
            if next_run is None:
                return {"schedule_id": schedule_id, "result": "invalid"}
            busy = conn.execute(
                "SELECT id, status FROM runs WHERE status IN ('queued', 'running') "
                "AND (schedule_id = ? OR id = ?) ORDER BY created_at LIMIT 1",
                (schedule_id, row.get("last_run_id") or ""),
            ).fetchone()
            if busy is not None:
                msg = f"Skipped at {now_iso[:16]}Z: run {busy['id']} is still {busy['status']}"
                _set_result(conn, schedule_id, msg)
                logger.info("Schedule #%s: %s", schedule_id, msg)
                return {"schedule_id": schedule_id, "result": "skipped", "run_id": busy["id"]}

        req = TriggerRunRequest(
            repo=row["repo_name"],
            ref=row["ref"],
            workflow=row.get("workflow_path"),
            event=row.get("event_name"),
            # A schedule is there to run again, so it never copies an earlier result.
            reuse=False,
        )
        try:
            run = svc.trigger_run(schedule_principal(schedule_id), req)
        except ApiError as exc:
            msg = f"Not started at {now_iso[:16]}Z: {exc.detail}"
            with svc.db.connection(write=True) as conn:
                _set_result(conn, schedule_id, msg)
            logger.warning("Schedule #%s: %s", schedule_id, msg)
            return {"schedule_id": schedule_id, "result": "error", "detail": exc.detail}

        merged = bool(run.merged_into_existing)
        with svc.db.connection(write=True) as conn:
            if not merged:
                conn.execute(
                    "UPDATE runs SET schedule_id = ? WHERE id = ?", (schedule_id, run.id)
                )
            msg = (
                f"Joined the identical queued run {run.id}" if merged else f"Started {run.id}"
            )
            _set_result(conn, schedule_id, msg, run_id=run.id, run_at=now_iso)
        logger.info("Schedule #%s for %s: %s", schedule_id, row["repo_name"], msg)
        return {
            "schedule_id": schedule_id,
            "result": "merged" if merged else "started",
            "run_id": run.id,
        }

    # ---- Background task ----

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Schedule check failed; trying again later")
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self.check_seconds)

    async def start(self) -> None:
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="act-ci-schedules")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._task = None
