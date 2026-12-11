"""Page data for ``/admin/api``, kept apart from request handling.

The admin API's routes call these functions, so pages that show the same numbers agree. Keep them
free of HTML and of request handling.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from act_ci.db import VALID_RUN_STATUSES, Database

# Needs you looks at the newest runs only (the Runs page's Needs you tab too). Run counts count
# every run, as the Runs page's tabs do, so each count is what its list can reach.
SIDEBAR_RUN_LIMIT = 500
# "Activity log" shows how many of the newest audit entries were blocked.
SIDEBAR_AUDIT_LIMIT = 200
BLOCKED_AUDIT_PREFIXES = ("denied", "unauthorized")

# Repo colours, in sidebar order. The CSS variable for each is ``--project-<name>``.
ProjectColor = Literal["sky", "pink", "amber"]
PROJECT_COLORS: tuple[ProjectColor, ...] = ("sky", "pink", "amber")


def project_color(index: int) -> ProjectColor:
    """The colour of the repo at this position in the sidebar (sorted by name)."""
    return PROJECT_COLORS[index % len(PROJECT_COLORS)]


def _is_partial_run(r: Any) -> bool:
    if isinstance(r, dict):
        return bool(r.get("job_filter"))
    return bool(getattr(r, "partial", False))


def filter_attention_runs(runs: list[Any]) -> list[Any]:
    """Return unresolved failures that need human attention ("Needs you").

    Assuming ``runs`` is ordered newest-first, a ``failed`` or ``timed_out`` run
    needs attention only when no newer run on the same repository has ``passed``
    and no newer active or completed run on the same ``(repo, ref)`` supersedes it.
    Accepts DB rows (dicts) or ``RunPublicView`` objects.
    """
    attention: list[Any] = []
    passed_repos: set[str] = set()
    seen_refs: set[tuple[str, str]] = set()
    for r in runs:
        repo_name = r["repo_name"] if isinstance(r, dict) else r.repo
        ref = r["requested_ref"] if isinstance(r, dict) else r.ref
        st = r["status"] if isinstance(r, dict) else r.status
        key = (repo_name, ref)
        if st in ("running", "queued"):
            seen_refs.add(key)
        elif st == "passed":
            if _is_partial_run(r):
                # Only some jobs ran, so this pass doesn't show a failure was fixed.
                continue
            passed_repos.add(repo_name)
            seen_refs.add(key)
        elif st in ("failed", "timed_out"):
            if repo_name not in passed_repos and key not in seen_refs:
                attention.append(r)
            seen_refs.add(key)
    return attention


@dataclass(frozen=True)
class SidebarRepo:
    id: int
    name: str
    color: ProjectColor
    run_count: int


@dataclass(frozen=True)
class ShellSummary:
    """Everything the sidebar shows, on every admin page."""

    repos: list[SidebarRepo]
    # Every run.
    runs: int
    needs_you: int
    # True when "Needs you" has an unresolved failure, so its count shows (in red).
    needs_you_failed: bool
    repo_count: int
    active_tokens: int
    # Blocked or unauthorized requests among the newest SIDEBAR_AUDIT_LIMIT audit entries.
    blocked_requests: int
    status_counts: dict[str, int]


def shell_summary(db: Database) -> ShellSummary:
    """The sidebar's repos and counts: five small queries on one connection, no logs."""
    with db.connection(write=False) as conn:
        repo_rows = conn.execute("SELECT id, name FROM repos ORDER BY name ASC").fetchall()
        # Only the columns "Needs you" and the counts use; the same rows and order as
        # list_runs(limit=SIDEBAR_RUN_LIMIT).
        run_rows = conn.execute(
            """
            SELECT repo_name, requested_ref, status, job_filter FROM runs
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (SIDEBAR_RUN_LIMIT,),
        ).fetchall()
        # From idx_runs_repo_created alone (a covering index), without reading the runs.
        count_rows = conn.execute(
            "SELECT repo_name, COUNT(*) FROM runs GROUP BY repo_name"
        ).fetchall()
        active_tokens = conn.execute(
            "SELECT COUNT(*) FROM tokens WHERE revoked_at IS NULL OR revoked_at = ''"
        ).fetchone()[0]
        audit_results = conn.execute(
            "SELECT result FROM audit_logs ORDER BY id DESC LIMIT ?", (SIDEBAR_AUDIT_LIMIT,)
        ).fetchall()

    runs = [dict(r) for r in run_rows]
    run_counts_by_repo = {str(name): int(n) for name, n in count_rows}
    status_counts: dict[str, int] = {s: 0 for s in VALID_RUN_STATUSES}
    for r in runs:
        if r["status"] in status_counts:
            status_counts[r["status"]] += 1
    attention = filter_attention_runs(runs)
    return ShellSummary(
        repos=[
            SidebarRepo(
                id=int(row["id"]),
                name=row["name"],
                color=project_color(idx),
                run_count=run_counts_by_repo.get(row["name"], 0),
            )
            for idx, row in enumerate(repo_rows)
        ],
        runs=sum(run_counts_by_repo.values()),
        needs_you=len(attention),
        needs_you_failed=any(r["status"] in ("failed", "timed_out") for r in attention),
        repo_count=len(repo_rows),
        active_tokens=int(active_tokens),
        blocked_requests=sum(
            1 for (result,) in audit_results if str(result).startswith(BLOCKED_AUDIT_PREFIXES)
        ),
        status_counts=status_counts,
    )
