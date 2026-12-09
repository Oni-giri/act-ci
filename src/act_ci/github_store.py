"""SQLite access for the GitHub integration tables (created by migration 14 in db.py)."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from act_ci.db import Database, utc_now_iso

SETTINGS_DEFAULTS: dict[str, Any] = {
    "encrypted_read_token": "",
    "encrypted_status_token": "",
    "webhook_enabled": 0,
    "encrypted_webhook_secret": "",
    "public_base_url": "",
}
REPO_SETTINGS_DEFAULTS: dict[str, Any] = {
    "pr_auto_run": 0,
    "pr_baseline_done": 0,
    "post_statuses": 0,
    "statuses_since": None,
}
DELIVERY_RETENTION_DAYS = 7


def _iso_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )


# ---- Global settings ----


def get_settings(db: Database) -> dict[str, Any]:
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM github_settings WHERE id = 1").fetchone()
    return {**SETTINGS_DEFAULTS, **(dict(row) if row else {})}


def update_settings(db: Database, **fields: Any) -> dict[str, Any]:
    unknown = set(fields) - set(SETTINGS_DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown GitHub settings: {sorted(unknown)}")
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO github_settings (id, updated_at) VALUES (1, ?)", (now,)
        )
        for key, value in fields.items():
            conn.execute(
                f"UPDATE github_settings SET {key} = ?, updated_at = ? WHERE id = 1",
                (value, now),
            )
    return get_settings(db)


# ---- Per-repository settings ----


def get_repo_settings(db: Database, repo_id: int) -> dict[str, Any]:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT * FROM github_repo_settings WHERE repo_id = ?", (repo_id,)
        ).fetchone()
    return {**REPO_SETTINGS_DEFAULTS, "repo_id": repo_id, **(dict(row) if row else {})}


def list_repo_settings(db: Database) -> dict[int, dict[str, Any]]:
    with db.connection() as conn:
        rows = conn.execute("SELECT * FROM github_repo_settings").fetchall()
    return {int(r["repo_id"]): dict(r) for r in rows}


def set_repo_settings(
    db: Database, repo_id: int, *, pr_auto_run: bool, post_statuses: bool
) -> dict[str, Any]:
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        old = conn.execute(
            "SELECT * FROM github_repo_settings WHERE repo_id = ?", (repo_id,)
        ).fetchone()
        old_auto = bool(old and old["pr_auto_run"])
        old_status = bool(old and old["post_statuses"])
        # Turning auto-runs on (again) records the PRs already open without running them.
        baseline_done = int(old["pr_baseline_done"]) if (old and old_auto and pr_auto_run) else 0
        # Statuses are only posted for runs created after they were turned on.
        statuses_since = old["statuses_since"] if (old and old_status and post_statuses) else (
            now if post_statuses else None
        )
        conn.execute(
            """
            INSERT INTO github_repo_settings
                (repo_id, pr_auto_run, pr_baseline_done, post_statuses, statuses_since, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_id) DO UPDATE SET
                pr_auto_run = excluded.pr_auto_run,
                pr_baseline_done = excluded.pr_baseline_done,
                post_statuses = excluded.post_statuses,
                statuses_since = excluded.statuses_since,
                updated_at = excluded.updated_at
            """,
            (
                repo_id,
                1 if pr_auto_run else 0,
                baseline_done,
                1 if post_statuses else 0,
                statuses_since,
                now,
            ),
        )
    return get_repo_settings(db, repo_id)


def list_auto_run_repos(db: Database) -> list[dict[str, Any]]:
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.*, s.pr_baseline_done AS pr_baseline_done
            FROM repos r
            JOIN github_repo_settings s ON s.repo_id = r.id
            WHERE s.pr_auto_run = 1
            ORDER BY r.name ASC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def mark_baseline_done(db: Database, repo_id: int) -> None:
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE github_repo_settings SET pr_baseline_done = 1 WHERE repo_id = ? AND pr_auto_run = 1",
            (repo_id,),
        )


# ---- PR head commits ----


def pr_commit_exists(db: Database, repo_id: int, pr_number: int, head_sha: str) -> bool:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM github_pr_commits WHERE repo_id = ? AND pr_number = ? AND head_sha = ?",
            (repo_id, pr_number, head_sha),
        ).fetchone()
    return row is not None


def pr_was_fork(db: Database, repo_id: int, pr_number: int) -> bool:
    """Once a PR has been seen as coming from a fork, it always counts as one."""
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM github_pr_commits WHERE repo_id = ? AND pr_number = ? AND is_fork = 1 LIMIT 1",
            (repo_id, pr_number),
        ).fetchone()
    return row is not None


_HEX_REF_RE = re.compile(r"[0-9a-f]{7,64}")
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")  # a whole SHA-1 or SHA-256
# pull/<n> anywhere in a ref, such as refs/pull/9/head or refs/remotes/origin/pull/9/merge.
_PULL_REF_RE = re.compile(r"(?:^|/)pull/([0-9]+)(?:/|$)")


def is_fork_head_sha(db: Database, repo_id: int, commit_sha: str) -> bool:
    """True if ``commit_sha`` is a fork pull request commit Act-CI has seen for this repo."""
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM github_pr_commits WHERE repo_id = ? AND lower(head_sha) = ? AND is_fork = 1 "
            "LIMIT 1",
            (repo_id, commit_sha.strip().lower()),
        ).fetchone()
    return row is not None


def fork_ref_reason(db: Database, repo_id: int, ref: str) -> str | None:
    """Why a run asked for by hand can't use ``ref``, or None.

    Fork pull request code only runs through the approval flow (ACT-3), which links the run to
    the approved commit so the runner treats it as untrusted. A run asked for by hand isn't
    linked, so it would get secrets. This refuses the fork commits Act-CI knows (by SHA or SHA
    prefix) and GitHub's pull request refs, which fetch fork code from the base repository.
    """
    text = ref.strip()
    lowered = text.lower()
    if _HEX_REF_RE.fullmatch(lowered):
        with db.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM github_pr_commits WHERE repo_id = ? AND is_fork = 1 "
                "AND substr(lower(head_sha), 1, ?) = ? LIMIT 1",
                (repo_id, len(lowered), lowered),
            ).fetchone()
        if row is not None:
            return "That commit is from a fork pull request"
    pull = _PULL_REF_RE.search(text.lstrip("+"))
    if pull:
        settings = get_repo_settings(db, repo_id)
        if settings.get("pr_auto_run") or pr_was_fork(db, repo_id, int(pull.group(1))):
            return "Pull request refs may hold fork code"
    return None


def insert_pr_commit(
    conn: sqlite3.Connection,
    *,
    repo_id: int,
    pr_number: int,
    head_sha: str,
    head_ref: str,
    base_ref: str,
    head_repo: str,
    is_fork: bool,
    state: str,
    source: str,
    run_id: str | None = None,
    ignore_duplicate: bool = False,
) -> bool:
    """Insert a PR commit row on an open write connection. Returns False for a duplicate
    when ``ignore_duplicate`` is set; otherwise a duplicate raises ``sqlite3.IntegrityError``."""
    now = utc_now_iso()
    verb = "INSERT OR IGNORE" if ignore_duplicate else "INSERT"
    cur = conn.execute(
        f"""
        {verb} INTO github_pr_commits (
            repo_id, pr_number, head_sha, head_ref, base_ref, head_repo, is_fork,
            state, run_id, source, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            repo_id,
            pr_number,
            head_sha,
            head_ref,
            base_ref,
            head_repo,
            1 if is_fork else 0,
            state,
            run_id,
            source,
            now,
            now,
        ),
    )
    return cur.rowcount == 1


def add_pr_commit(db: Database, **kwargs: Any) -> bool:
    with db.connection(write=True) as conn:
        return insert_pr_commit(conn, ignore_duplicate=True, **kwargs)


def supersede_older_commits(db: Database, repo_id: int, pr_number: int, head_sha: str) -> int:
    """A new head commit means older commits of the PR can no longer be approved."""
    with db.connection(write=True) as conn:
        cur = conn.execute(
            """
            UPDATE github_pr_commits SET state = 'superseded', updated_at = ?
            WHERE repo_id = ? AND pr_number = ? AND head_sha != ? AND state = 'awaiting_approval'
            """,
            (utc_now_iso(), repo_id, pr_number, head_sha),
        )
        return cur.rowcount


def close_prs(db: Database, repo_id: int, *, keep_open: Iterable[int] | None = None,
              pr_number: int | None = None) -> int:
    """Mark commits waiting for approval as closed, for one PR or for every PR not still open."""
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        if pr_number is not None:
            cur = conn.execute(
                """
                UPDATE github_pr_commits SET state = 'closed', updated_at = ?
                WHERE repo_id = ? AND pr_number = ? AND state = 'awaiting_approval'
                """,
                (now, repo_id, pr_number),
            )
            return cur.rowcount
        open_numbers = sorted(set(keep_open or ()))
        still_open = (
            f"AND pr_number NOT IN ({','.join('?' for _ in open_numbers)})" if open_numbers else ""
        )
        cur = conn.execute(
            f"""
            UPDATE github_pr_commits SET state = 'closed', updated_at = ?
            WHERE repo_id = ? AND state = 'awaiting_approval' {still_open}
            """,
            (now, repo_id, *open_numbers),
        )
        return cur.rowcount


def get_pr_commit(db: Database, commit_id: int) -> dict[str, Any] | None:
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM github_pr_commits WHERE id = ?", (commit_id,)).fetchone()
    return dict(row) if row else None


def pr_commit_for_run(db: Database, run_id: str) -> dict[str, Any] | None:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT * FROM github_pr_commits WHERE run_id = ?", (run_id,)
        ).fetchone()
    return dict(row) if row else None


def pr_commit_for_run_or_original(db: Database, run_id: str) -> dict[str, Any] | None:
    """The pull request commit of a run, or of the run it reruns failed jobs of (ACT-37).

    A rerun of failed jobs runs the same commit with the same trust as the original: a rerun
    of a fork pull request run stays untrusted, and a pull request run keeps its event.
    """
    seen: set[str] = set()
    current: str | None = run_id
    while current and current not in seen:
        seen.add(current)
        commit = pr_commit_for_run(db, current)
        if commit is not None:
            return commit
        with db.connection() as conn:
            row = conn.execute(
                "SELECT rerun_of_run_id FROM runs WHERE id = ?", (current,)
            ).fetchone()
        current = row["rerun_of_run_id"] if row else None
    return None


def list_pr_commits(
    db: Database, *, states: tuple[str, ...] | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    clauses = ""
    params: list[Any] = []
    if states:
        clauses = f"WHERE c.state IN ({','.join('?' for _ in states)})"
        params.extend(states)
    params.append(max(1, min(limit, 500)))
    with db.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, r.name AS repo_name
            FROM github_pr_commits c JOIN repos r ON r.id = c.repo_id
            {clauses}
            ORDER BY c.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [dict(r) for r in rows]


# ---- Webhook deliveries ----


def delivery_seen(db: Database, delivery_id: str) -> bool:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM github_webhook_deliveries WHERE delivery_id = ?", (delivery_id,)
        ).fetchone()
    return row is not None


def record_delivery(db: Database, delivery_id: str) -> None:
    with db.connection(write=True) as conn:
        conn.execute(
            "DELETE FROM github_webhook_deliveries WHERE received_at < ?",
            (_iso_ago(DELIVERY_RETENTION_DAYS),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO github_webhook_deliveries (delivery_id, received_at) VALUES (?, ?)",
            (delivery_id, utc_now_iso()),
        )


# ---- Commit statuses ----


STATUS_WINDOW_DAYS = 7
_STATUS_COLUMNS = """
    r.id, r.repo_id, r.status, r.commit_sha, r.workflow_path, r.job_filter, r.created_at,
    r.started_at, r.finished_at, r.exit_code, r.replaced_by_run_id,
    p.head_sha AS pr_head_sha, p.pr_number AS pr_number,
    cs.posted_state AS posted_state, cs.attempts AS attempts,
    cs.next_attempt_at AS next_attempt_at, cs.context AS cs_context,
    cs.commit_sha AS cs_commit_sha, r.rerun_of_run_id AS rerun_of_run_id,
    r.requested_ref AS requested_ref
"""
_STATUS_FILTER = """
    s.post_statuses = 1 AND s.statuses_since IS NOT NULL
    AND r.created_at >= s.statuses_since
    AND r.is_private = 0 AND r.has_overlay = 0 AND r.has_replacement_workflow = 0
    AND COALESCE(cs.done, 0) = 0
"""


def list_status_candidates(db: Database, limit: int = 100) -> list[dict[str, Any]]:
    """Runs of repos posting statuses whose status on GitHub may still need updating.

    Private runs and runs with overlay files or a replacement workflow never post: they don't
    test the commit as it is.

    This runs every few seconds, so it only looks at runs created in the last
    ``STATUS_WINDOW_DAYS`` days (through the runs(repo_id, created_at) index) and at runs
    still queued or running (through the runs(status, created_at) index), and returns at once
    when no repository posts statuses.
    """
    limit = max(1, min(limit, 500))
    with db.connection() as conn:
        posting = conn.execute(
            "SELECT 1 FROM github_repo_settings WHERE post_statuses = 1 "
            "AND statuses_since IS NOT NULL LIMIT 1"
        ).fetchone()
        if posting is None:
            return []
        recent = conn.execute(
            f"""
            SELECT {_STATUS_COLUMNS}, r.rowid AS _rowid
            FROM github_repo_settings s
            JOIN runs r ON r.repo_id = s.repo_id AND r.created_at >= ?
            LEFT JOIN github_pr_commits p ON p.run_id = r.id
            LEFT JOIN github_commit_statuses cs ON cs.run_id = r.id
            WHERE {_STATUS_FILTER}
            ORDER BY r.created_at ASC, r.rowid ASC
            LIMIT ?
            """,
            (_iso_ago(STATUS_WINDOW_DAYS), limit),
        ).fetchall()
        active = conn.execute(
            f"""
            SELECT {_STATUS_COLUMNS}, r.rowid AS _rowid
            FROM runs r
            JOIN github_repo_settings s ON s.repo_id = r.repo_id
            LEFT JOIN github_pr_commits p ON p.run_id = r.id
            LEFT JOIN github_commit_statuses cs ON cs.run_id = r.id
            WHERE r.status IN ('queued', 'running') AND {_STATUS_FILTER}
            ORDER BY r.created_at ASC, r.rowid ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    found: dict[str, dict[str, Any]] = {}
    for row in [*recent, *active]:
        found.setdefault(row["id"], dict(row))
    ordered = sorted(found.values(), key=lambda r: (r["created_at"], r["_rowid"]))[:limit]
    for row in ordered:
        del row["_rowid"]
        if row.get("rerun_of_run_id"):
            _fill_rerun_status_fields(db, row)
    return ordered


def _fill_rerun_status_fields(db: Database, row: dict[str, Any]) -> None:
    """A rerun of failed jobs (ACT-37) reports like the run it reruns: under the pull request's
    context when that was a pull request run, and on its commit, known before it starts (it's
    the SHA the rerun asks for)."""
    if row.get("pr_number") is None:
        commit = pr_commit_for_run_or_original(db, str(row["rerun_of_run_id"]))
        if commit is not None:
            row["pr_number"] = commit["pr_number"]
            row["pr_head_sha"] = commit["head_sha"]
    ref = str(row.get("requested_ref") or "").lower()
    if not row.get("commit_sha") and _FULL_SHA_RE.fullmatch(ref):
        row["commit_sha"] = ref


def upsert_commit_status(
    db: Database,
    run_id: str,
    *,
    repo_id: int,
    commit_sha: str,
    context: str,
    run_created_at: str,
    **fields: Any,
) -> None:
    allowed = {"posted_state", "done", "attempts", "next_attempt_at", "last_error"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"Unknown status fields: {sorted(unknown)}")
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO github_commit_statuses
                (run_id, repo_id, commit_sha, context, run_created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, repo_id, commit_sha, context, run_created_at, now),
        )
        conn.execute(
            "UPDATE github_commit_statuses SET commit_sha = ?, context = ?, updated_at = ? WHERE run_id = ?",
            (commit_sha, context, now, run_id),
        )
        for key, value in fields.items():
            conn.execute(
                f"UPDATE github_commit_statuses SET {key} = ? WHERE run_id = ?",
                (value, run_id),
            )


def newer_status_exists(
    db: Database, *, run_id: str, repo_id: int, commit_sha: str, context: str, run_created_at: str
) -> bool:
    """True if a newer run reports to the same commit and context, so this one mustn't."""
    with db.connection() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM github_commit_statuses
            WHERE repo_id = ? AND commit_sha = ? AND context = ? AND run_id != ?
              AND run_created_at > ?
            LIMIT 1
            """,
            (repo_id, commit_sha, context, run_id, run_created_at),
        ).fetchone()
    return row is not None


def get_commit_status(db: Database, run_id: str) -> dict[str, Any] | None:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT * FROM github_commit_statuses WHERE run_id = ?", (run_id,)
        ).fetchone()
    return dict(row) if row else None
