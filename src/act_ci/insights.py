"""Suggested RAM limits and the Impact page (ACT-10).

Everything here only reads run history, except the Impact settings. Nothing is applied
automatically: admins accept a suggestion themselves, which saves it as a normal limit.
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from act_ci.cgroup_ctl import MEASUREMENT_SOURCE_CGROUP_V2
from act_ci.config import Settings
from act_ci.db import Database, utc_now_iso
from act_ci.models import ValidationApiError

# A suggestion needs this many comparable, measured runs.
SUGGESTION_MIN_RUNS = 10
# Suggested limit = highest measured whole-run peak plus this share.
SUGGESTION_HEADROOM = 0.30
MIB = 1024 * 1024
MIN_LIMIT_MB = 64

# act runs the push event when a run names none.
DEFAULT_EVENT = "push"

IMPACT_WINDOW_CHOICES_DAYS = (7, 30, 90, 365)
DEFAULT_IMPACT_WINDOW_DAYS = 30
MAX_RATE_PER_MINUTE = 100.0
SYSTEM_JOB_ID = "__system__"
# Runs that did their work to the end. Cancelled, timed-out and replaced runs don't count.
COMPLETED_RUN_STATUSES = ("passed", "failed")
COMPLETED_STEP_STATUSES = ("passed", "failed", "skipped")


def _parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---- Suggested limits ----


def suggest_ram_mb(peak_bytes: int) -> int:
    """Highest measured peak plus 30%, rounded up to a whole MB."""
    return max(MIN_LIMIT_MB, math.ceil(peak_bytes * (1 + SUGGESTION_HEADROOM) / MIB))


def ram_suggestions(db: Database, settings: Settings, repo_row: dict[str, Any]) -> list[dict[str, Any]]:
    """RAM suggestions for one repository, one per (workflow, event).

    Comparable runs have the same repository, workflow and event, finished their work
    (passed or failed), had no overlay or replacement workflow, ran every job (not only one,
    ACT-26), and have a whole-run peak measured by cgroup v2. Sampled values are never used.
    Runs that ran out of memory don't count: they only show that their limit was too low.
    """
    repo_id = repo_row["id"]
    status_marks = ",".join("?" for _ in COMPLETED_RUN_STATUSES)
    with db.connection(write=False) as conn:
        measured = conn.execute(
            f"""
            SELECT r.workflow_path AS workflow, COALESCE(r.event_name, ?) AS event,
                   COUNT(*) AS runs, MAX(rr.peak_ram_bytes) AS peak_bytes
            FROM runs r JOIN run_resources rr ON rr.run_id = r.id
            WHERE r.repo_id = ?
              AND r.status IN ({status_marks})
              AND r.has_overlay = 0 AND r.has_replacement_workflow = 0
              AND COALESCE(r.job_filter, '') = ''
              AND r.reused_from_run_id IS NULL
              AND rr.measurement_source = ?
              AND rr.peak_ram_bytes IS NOT NULL AND rr.peak_ram_bytes > 0
              AND rr.oom_killed = 0
            GROUP BY r.workflow_path, COALESCE(r.event_name, ?)
            """,
            (
                DEFAULT_EVENT,
                repo_id,
                *COMPLETED_RUN_STATUSES,
                MEASUREMENT_SOURCE_CGROUP_V2,
                DEFAULT_EVENT,
            ),
        ).fetchall()
        oom = conn.execute(
            """
            SELECT r.workflow_path AS workflow, COALESCE(r.event_name, ?) AS event,
                   COUNT(*) AS runs, MAX(rr.requested_ram_mb) AS max_limit_mb
            FROM runs r JOIN run_resources rr ON rr.run_id = r.id
            WHERE r.repo_id = ?
              AND r.status NOT IN ('queued', 'running')
              AND r.has_overlay = 0 AND r.has_replacement_workflow = 0
              AND rr.oom_killed = 1
            GROUP BY r.workflow_path, COALESCE(r.event_name, ?)
            """,
            (DEFAULT_EVENT, repo_id, DEFAULT_EVENT),
        ).fetchall()

    workflow_limits = {
        w["workflow_path"]: w for w in db.list_workflow_resource_limits(repo_id)
    }
    groups: dict[tuple[str | None, str], dict[str, Any]] = {}
    for row in measured:
        groups[(row["workflow"], row["event"])] = {
            "runs": int(row["runs"]),
            "peak_bytes": int(row["peak_bytes"]),
            "oom_runs": 0,
            "oom_max_limit_mb": None,
        }
    for row in oom:
        g = groups.setdefault(
            (row["workflow"], row["event"]),
            {"runs": 0, "peak_bytes": None, "oom_runs": 0, "oom_max_limit_mb": None},
        )
        g["oom_runs"] = int(row["runs"])
        g["oom_max_limit_mb"] = row["max_limit_mb"]

    out: list[dict[str, Any]] = []
    for (workflow, event), g in groups.items():
        current_mb, current_source = _current_ram_limit(
            settings, repo_row, workflow_limits.get(workflow) if workflow else None
        )
        ready = g["runs"] >= SUGGESTION_MIN_RUNS and g["peak_bytes"] is not None
        suggested = suggest_ram_mb(g["peak_bytes"]) if ready else None
        over_budget = bool(
            suggested is not None
            and settings.budgets_enabled
            and settings.ram_budget_mb is not None
            and suggested > settings.ram_budget_mb
        )
        oom_limit = g["oom_max_limit_mb"]
        out.append(
            {
                "workflow": workflow,
                "event": event,
                "target": "workflow" if workflow else "repo",
                "runs": g["runs"],
                "runs_needed": max(0, SUGGESTION_MIN_RUNS - g["runs"]),
                "peak_mb": math.ceil(g["peak_bytes"] / MIB) if g["peak_bytes"] else None,
                "suggested_ram_mb": suggested,
                "ready": ready,
                "over_budget": over_budget,
                "current_ram_mb": current_mb,
                "current_source": current_source,
                "same_as_current": suggested is not None and suggested == current_mb,
                "oom_runs": g["oom_runs"],
                "oom_max_limit_mb": oom_limit,
                # An out-of-memory run at or above the suggestion means it is too low.
                "oom_warning": bool(
                    g["oom_runs"]
                    and (suggested is None or oom_limit is None or oom_limit >= suggested)
                ),
            }
        )
    out.sort(key=lambda s: (s["workflow"] is not None, s["workflow"] or "", s["event"]))
    return out


def _current_ram_limit(
    settings: Settings, repo_row: dict[str, Any], wf_row: dict[str, Any] | None
) -> tuple[int | None, str | None]:
    if wf_row and wf_row.get("ram_mb") is not None:
        return int(wf_row["ram_mb"]), "workflow"
    if repo_row.get("default_ram_mb") is not None:
        return int(repo_row["default_ram_mb"]), "repo"
    if settings.budgets_enabled:
        return int(settings.default_run_ram_mb), "default"
    return None, None


# ---- Impact settings ----


def get_impact_settings(db: Database) -> dict[str, Any]:
    with db.connection(write=False) as conn:
        row = conn.execute(
            "SELECT github_rate_per_minute FROM impact_settings WHERE id = 1"
        ).fetchone()
        repo_ids = [
            int(r["repo_id"])
            for r in conn.execute("SELECT repo_id FROM impact_repos ORDER BY repo_id").fetchall()
        ]
    rate = row["github_rate_per_minute"] if row else None
    return {"rate_per_minute": rate, "repo_ids": repo_ids}


def parse_rate(raw: str) -> float | None:
    text = (raw or "").strip().lstrip("$").strip()
    if not text:
        return None
    try:
        rate = float(text)
    except ValueError as exc:
        raise ValidationApiError("The rate must be a number of dollars per minute, or blank") from exc
    if not math.isfinite(rate) or rate < 0 or rate > MAX_RATE_PER_MINUTE:
        raise ValidationApiError(
            f"The rate must be between 0 and {MAX_RATE_PER_MINUTE:g} dollars per minute"
        )
    return rate


def save_impact_settings(
    db: Database, *, rate_per_minute: float | None, repo_ids: list[int]
) -> None:
    known = {r["id"] for r in db.list_repos()}
    chosen = sorted({int(i) for i in repo_ids if int(i) in known})
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO impact_settings (id, github_rate_per_minute, updated_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                github_rate_per_minute = excluded.github_rate_per_minute,
                updated_at = excluded.updated_at
            """,
            (rate_per_minute, now),
        )
        conn.execute("DELETE FROM impact_repos")
        conn.executemany(
            "INSERT INTO impact_repos (repo_id, added_at) VALUES (?, ?)",
            [(i, now) for i in chosen],
        )


# ---- Impact summary ----


def _union_seconds(intervals: list[tuple[datetime, datetime]]) -> float:
    total = 0.0
    cur_start: datetime | None = None
    cur_end: datetime | None = None
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if cur_end is None or start > cur_end:
            if cur_start is not None and cur_end is not None:
                total += (cur_end - cur_start).total_seconds()
            cur_start, cur_end = start, end
        elif end > cur_end:
            cur_end = end
    if cur_start is not None and cur_end is not None:
        total += (cur_end - cur_start).total_seconds()
    return total


def _seconds_at_or_above(intervals: list[tuple[datetime, datetime]], level: int) -> float:
    """Seconds during which at least ``level`` intervals overlap."""
    events: list[tuple[datetime, int]] = []
    for start, end in intervals:
        if end > start:
            events.append((start, 1))
            events.append((end, -1))
    events.sort(key=lambda e: (e[0], e[1]))  # ends before starts at the same moment
    total = 0.0
    active = 0
    last: datetime | None = None
    for at, delta in events:
        if last is not None and active >= level:
            total += (at - last).total_seconds()
        active += delta
        last = at
    return total


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = max(0, math.ceil(pct / 100 * len(sorted_values)) - 1)
    return sorted_values[idx]


def impact_summary(
    db: Database,
    settings: Settings,
    *,
    days: int,
    slot_count: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    if days not in IMPACT_WINDOW_CHOICES_DAYS:
        days = DEFAULT_IMPACT_WINDOW_DAYS
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    since_iso = _iso(since)

    with db.connection(write=False) as conn:
        # Runs that may have been queued or running inside the window.
        rows = conn.execute(
            """
            SELECT id, status, created_at, started_at, finished_at, replaced_by_run_id,
                   reused_from_run_id
            FROM runs
            WHERE created_at >= ? OR finished_at IS NULL OR finished_at >= ?
            """,
            (since_iso, since_iso),
        ).fetchall()

    waits: list[float] = []
    queued_intervals: list[tuple[datetime, datetime]] = []
    running_intervals: list[tuple[datetime, datetime]] = []
    replaced = 0
    reused = 0
    for r in rows:
        created = _parse_ts(r["created_at"])
        started = _parse_ts(r["started_at"])
        finished = _parse_ts(r["finished_at"])
        if created is None:
            continue
        in_window = created >= since
        if in_window and r["replaced_by_run_id"]:
            replaced += 1
        if in_window and r["reused_from_run_id"]:  # ACT-8: a recent pass was reused
            reused += 1
        if in_window and started is not None:
            waits.append(max(0.0, (started - created).total_seconds()))
        queue_end = started or finished or (now if r["status"] == "queued" else None)
        if queue_end is not None:
            queued_intervals.append((max(created, since), min(queue_end, now)))
        if started is not None:
            run_end = finished or (now if r["status"] == "running" else started)
            running_intervals.append((max(started, since), min(run_end, now)))

    waits.sort()
    wait_stats = {
        "runs": len(waits),
        "average_seconds": statistics.fmean(waits) if waits else 0.0,
        "median_seconds": statistics.median(waits) if waits else 0.0,
        "p95_seconds": _percentile(waits, 95),
        "max_seconds": waits[-1] if waits else 0.0,
        "waited_over_minute": sum(1 for w in waits if w > 60),
    }
    window_seconds = days * 86400.0
    full_seconds = _seconds_at_or_above(running_intervals, max(1, slot_count))
    waiting_seconds = _union_seconds(queued_intervals)

    return {
        "days": days,
        "since": since_iso,
        "slot_count": max(1, slot_count),
        "waits": wait_stats,
        "full_capacity_seconds": full_seconds,
        "full_capacity_share": full_seconds / window_seconds if window_seconds else 0.0,
        "waiting_seconds": waiting_seconds,
        "replaced_runs": replaced,
        "reused_runs": reused,
        "cost": estimated_cost_avoided(db, since_iso=since_iso),
    }


def estimated_cost_avoided(db: Database, *, since_iso: str) -> dict[str, Any]:
    """GitHub-hosted minutes these runs would have used, for the chosen repositories only.

    Only completed work counts: jobs of runs that passed or failed, where every step finished.
    Each job is rounded up to a whole minute, as GitHub bills it. Act-CI's own clone and
    cleanup steps aren't jobs and don't count.
    """
    cfg = get_impact_settings(db)
    rate = cfg["rate_per_minute"]
    repo_ids = cfg["repo_ids"]
    per_repo: dict[str, dict[str, Any]] = {}
    if repo_ids:
        repo_marks = ",".join("?" for _ in repo_ids)
        status_marks = ",".join("?" for _ in COMPLETED_RUN_STATUSES)
        step_marks = ",".join("?" for _ in COMPLETED_STEP_STATUSES)
        with db.connection(write=False) as conn:
            jobs = conn.execute(
                f"""
                SELECT r.repo_name AS repo, rs.run_id AS run_id, rs.job_id AS job_id,
                       MIN(rs.started_at) AS started_at, MAX(rs.finished_at) AS finished_at,
                       SUM(CASE WHEN rs.finished_at IS NULL OR rs.started_at IS NULL
                                  OR rs.status NOT IN ({step_marks}) THEN 1 ELSE 0 END)
                           AS unfinished
                FROM runs r JOIN run_steps rs ON rs.run_id = r.id
                WHERE r.repo_id IN ({repo_marks})
                  AND r.status IN ({status_marks})
                  AND r.finished_at >= ?
                  AND rs.job_id != ?
                GROUP BY rs.run_id, rs.job_id
                """,
                (
                    *COMPLETED_STEP_STATUSES,
                    *repo_ids,
                    *COMPLETED_RUN_STATUSES,
                    since_iso,
                    SYSTEM_JOB_ID,
                ),
            ).fetchall()
        for job in jobs:
            if job["unfinished"]:
                continue
            start = _parse_ts(job["started_at"])
            end = _parse_ts(job["finished_at"])
            if start is None or end is None:
                continue
            seconds = max(0.0, (end - start).total_seconds())
            minutes = max(1, math.ceil(seconds / 60))
            entry = per_repo.setdefault(
                job["repo"], {"repo": job["repo"], "runs": set(), "jobs": 0, "minutes": 0}
            )
            entry["runs"].add(job["run_id"])
            entry["jobs"] += 1
            entry["minutes"] += minutes

    repos = []
    for entry in sorted(per_repo.values(), key=lambda e: e["repo"]):
        repos.append(
            {
                "repo": entry["repo"],
                "runs": len(entry["runs"]),
                "jobs": entry["jobs"],
                "minutes": entry["minutes"],
                "cost": entry["minutes"] * rate if rate is not None else None,
            }
        )
    total_minutes = sum(r["minutes"] for r in repos)
    return {
        "configured": rate is not None and bool(repo_ids),
        "rate_per_minute": rate,
        "repo_ids": repo_ids,
        "repos": repos,
        "runs": sum(r["runs"] for r in repos),
        "jobs": sum(r["jobs"] for r in repos),
        "minutes": total_minutes,
        "cost": total_minutes * rate if rate is not None else None,
    }
