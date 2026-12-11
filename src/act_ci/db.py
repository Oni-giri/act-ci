"""SQLite persistence layer, automatic migrations, and append-only audit log."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from act_ci.queue_policy import ActiveRunLimits, order_queued_runs

logger = logging.getLogger("act_ci.db")

VALID_ROLES = ("operator", "viewer")
VALID_CREDENTIAL_TYPES = ("global", "none", "token", "deploy_key")
VALID_GLOBAL_CREDENTIAL_TYPES = ("none", "token", "deploy_key")
VALID_RUN_STATUSES = (
    "queued",
    "running",
    "passed",
    "failed",
    "cancelled",
    "timed_out",
)
TERMINAL_RUN_STATUSES = ("passed", "failed", "cancelled", "timed_out")
MAX_STEP_LOG_CHARS = 2 * 1024 * 1024  # 2 MiB per step log cap
STEP_LOG_TRUNCATION_MARKER = "\n...[step log truncated at 2 MiB limit]...\n"
LOG_CLEARED_PREFIX = "[Log cleared"
# Step logs are stored in pieces of at most this many characters (see run_step_log_chunks).
LOG_CHUNK_CHARS = 16 * 1024


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    git_url TEXT NOT NULL,
    credential_type TEXT NOT NULL DEFAULT 'global'
        CHECK (credential_type IN ('global', 'none', 'token', 'deploy_key')),
    encrypted_credential TEXT NOT NULL DEFAULT '',
    default_image TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL DEFAULT 1800 CHECK (timeout_seconds >= 1),
    allow_dind INTEGER NOT NULL DEFAULT 0 CHECK (allow_dind IN (0, 1)),
    default_ram_mb INTEGER,
    default_cpus REAL,
    reuse_max_age_hours INTEGER NOT NULL DEFAULT 0,
    encrypted_secrets TEXT NOT NULL DEFAULT '',
    secret_keys_json TEXT NOT NULL DEFAULT '[]',
    default_branch_secret_keys_json TEXT NOT NULL DEFAULT '[]',
    job_allowed_networks TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    max_active_runs INTEGER,
    queue_priority INTEGER NOT NULL DEFAULT 0,
    cancel_outdated_branches INTEGER NOT NULL DEFAULT 0 CHECK (cancel_outdated_branches IN (0, 1)),
    default_branch TEXT NOT NULL DEFAULT '',
    runner_build TEXT NOT NULL DEFAULT 'off' CHECK (runner_build IN ('off', 'fallback', 'fail'))
);

CREATE TABLE IF NOT EXISTS global_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    git_credential_type TEXT NOT NULL DEFAULT 'none'
        CHECK (git_credential_type IN ('none', 'token', 'deploy_key')),
    encrypted_git_credential TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('operator', 'viewer')),
    token_hash TEXT NOT NULL UNIQUE,
    token_prefix TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at TEXT,
    max_active_runs INTEGER,
    queue_priority INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    repo_name TEXT NOT NULL,
    requested_ref TEXT NOT NULL,
    commit_sha TEXT,
    workflow_path TEXT,
    event_name TEXT,
    is_private INTEGER NOT NULL DEFAULT 0 CHECK (is_private IN (0, 1)),
    has_overlay INTEGER NOT NULL DEFAULT 0 CHECK (has_overlay IN (0, 1)),
    has_replacement_workflow INTEGER NOT NULL DEFAULT 0 CHECK (has_replacement_workflow IN (0, 1)),
    encrypted_payload TEXT NOT NULL DEFAULT '',
    callback_url TEXT,
    callback_status TEXT,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'passed', 'failed', 'cancelled', 'timed_out')),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
    exit_code INTEGER,
    error_message TEXT,
    triggered_by TEXT NOT NULL,
    run_group TEXT,
    replaced_by_run_id TEXT,
    job_filter TEXT,
    reuse_key TEXT,
    reused_from_run_id TEXT,
    skip_reuse INTEGER NOT NULL DEFAULT 0 CHECK (skip_reuse IN (0, 1)),
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    token_id INTEGER,
    rerun_of_run_id TEXT,
    schedule_id INTEGER
);

CREATE INDEX IF NOT EXISTS idx_runs_status_created ON runs(status, created_at ASC);
-- A repo's newest runs (ascending, like idx_runs_created: read backwards it gives created_at DESC,
-- rowid DESC with no sort). It replaces idx_runs_repo_created, a DESC index that needed a sort.
CREATE INDEX IF NOT EXISTS idx_runs_repo_newest ON runs(repo_name, created_at);
DROP INDEX IF EXISTS idx_runs_repo_created;
-- A repo's runs by status: the Runs tabs count them from this index alone, and a repo and status
-- page reads it backwards (created_at DESC, rowid DESC) at any offset. Existing databases get it
-- when they next start, as with every index here.
CREATE INDEX IF NOT EXISTS idx_runs_repo_status_created ON runs(repo_name, status, created_at);
CREATE INDEX IF NOT EXISTS idx_runs_repo_id_created ON runs(repo_id, created_at);
-- The newest runs (the sidebar, the runs list): read backwards, it gives created_at DESC,
-- rowid DESC (the rowid ends every index) with no sort. A DESC index would sort the rowids.
CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at);

CREATE TABLE IF NOT EXISTS run_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    job_id TEXT NOT NULL,
    job_name TEXT NOT NULL,
    step_id TEXT NOT NULL,
    step_name TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'Main',
    status TEXT NOT NULL DEFAULT 'running',
    exit_code INTEGER,
    started_at TEXT,
    finished_at TEXT,
    log_text TEXT NOT NULL DEFAULT '',
    log_chars INTEGER NOT NULL DEFAULT 0,
    UNIQUE(run_id, job_id, step_id)
);

CREATE INDEX IF NOT EXISTS idx_run_steps_run_seq ON run_steps(run_id, seq ASC);

-- A step's log text, in order of chunk_no. run_steps.log_text is always '' since migration 15:
-- appending to one long value rewrote the whole log on every write. run_steps.log_chars is the
-- step log's length in characters, and text_chars is each chunk's.
CREATE TABLE IF NOT EXISTS run_step_log_chunks (
    step_row_id INTEGER NOT NULL REFERENCES run_steps(id) ON DELETE CASCADE,
    chunk_no INTEGER NOT NULL,
    text_chars INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (step_row_id, chunk_no)
);

-- UTF-8 bytes of clearable log text per run, so log totals never read run_steps.log_text.
-- A separate table, because a run_steps column stored after log_text would sit behind its
-- overflow pages. Runs without clearable logs have no row.
CREATE TABLE IF NOT EXISTS run_log_sizes (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    log_bytes INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_resource_limits (
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    workflow_path TEXT NOT NULL,
    ram_mb INTEGER,
    cpus REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, workflow_path)
);

CREATE TABLE IF NOT EXISTS run_resources (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    slot_id TEXT,
    queue_seconds REAL,
    run_seconds REAL,
    peak_ram_bytes INTEGER,
    peak_cpu_percent REAL,
    cpu_seconds REAL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    measurement_source TEXT NOT NULL DEFAULT 'sampled_docker_stats',
    oom_killed INTEGER NOT NULL DEFAULT 0 CHECK (oom_killed IN (0, 1)),
    requested_ram_mb INTEGER,
    requested_cpus REAL,
    ram_limit_source TEXT,
    cpu_limit_source TEXT,
    reservation_active INTEGER NOT NULL DEFAULT 0 CHECK (reservation_active IN (0, 1)),
    allow_dind INTEGER NOT NULL DEFAULT 0 CHECK (allow_dind IN (0, 1)),
    updated_at TEXT NOT NULL,
    sampled_peak_ram_bytes INTEGER
);

-- Sampled peak RAM and CPU of each container that ran during a run (Docker's working-set RAM).
CREATE TABLE IF NOT EXISTS run_container_peaks (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    container_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    peak_ram_bytes INTEGER NOT NULL DEFAULT 0,
    peak_cpu_percent REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, container_id)
);

CREATE TABLE IF NOT EXISTS impact_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    github_rate_per_minute REAL,
    updated_at TEXT NOT NULL
);

-- Repositories whose runs count towards the estimated GitHub cost avoided.
CREATE TABLE IF NOT EXISTS impact_repos (
    repo_id INTEGER PRIMARY KEY REFERENCES repos(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('api', 'mcp')),
    token_id INTEGER,
    token_name TEXT NOT NULL,
    role TEXT,
    action TEXT NOT NULL,
    repo_name TEXT,
    run_id TEXT,
    result TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(id DESC);

CREATE TRIGGER IF NOT EXISTS prevent_audit_logs_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only: UPDATE is forbidden');
END;

CREATE TRIGGER IF NOT EXISTS prevent_audit_logs_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only: DELETE is forbidden');
END;

-- GitHub integration (migration 14). Everything here is off by default.
CREATE TABLE IF NOT EXISTS github_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    encrypted_read_token TEXT NOT NULL DEFAULT '',
    encrypted_status_token TEXT NOT NULL DEFAULT '',
    webhook_enabled INTEGER NOT NULL DEFAULT 0 CHECK (webhook_enabled IN (0, 1)),
    encrypted_webhook_secret TEXT NOT NULL DEFAULT '',
    public_base_url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS github_repo_settings (
    repo_id INTEGER PRIMARY KEY REFERENCES repos(id) ON DELETE CASCADE,
    pr_auto_run INTEGER NOT NULL DEFAULT 0 CHECK (pr_auto_run IN (0, 1)),
    pr_baseline_done INTEGER NOT NULL DEFAULT 0 CHECK (pr_baseline_done IN (0, 1)),
    post_statuses INTEGER NOT NULL DEFAULT 0 CHECK (post_statuses IN (0, 1)),
    statuses_since TEXT,
    updated_at TEXT NOT NULL
);

-- One row per PR head commit Act-CI has seen. The UNIQUE key makes each commit start once.
CREATE TABLE IF NOT EXISTS github_pr_commits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    head_ref TEXT NOT NULL DEFAULT '',
    base_ref TEXT NOT NULL DEFAULT '',
    head_repo TEXT NOT NULL DEFAULT '',
    is_fork INTEGER NOT NULL CHECK (is_fork IN (0, 1)),
    state TEXT NOT NULL CHECK (state IN
        ('started', 'awaiting_approval', 'approved', 'superseded', 'closed', 'skipped')),
    run_id TEXT,
    source TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (repo_id, pr_number, head_sha)
);

CREATE INDEX IF NOT EXISTS idx_github_pr_commits_run ON github_pr_commits(run_id);
CREATE INDEX IF NOT EXISTS idx_github_pr_commits_state ON github_pr_commits(state, repo_id);

CREATE TABLE IF NOT EXISTS github_commit_statuses (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    repo_id INTEGER NOT NULL,
    commit_sha TEXT NOT NULL DEFAULT '',
    context TEXT NOT NULL DEFAULT '',
    run_created_at TEXT NOT NULL,
    posted_state TEXT,
    done INTEGER NOT NULL DEFAULT 0 CHECK (done IN (0, 1)),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_github_commit_statuses_commit
    ON github_commit_statuses(repo_id, commit_sha, context);

CREATE TABLE IF NOT EXISTS github_webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    cron TEXT NOT NULL,
    ref TEXT NOT NULL,
    workflow_path TEXT,
    event_name TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    next_run_at TEXT,
    last_run_at TEXT,
    last_run_id TEXT,
    last_result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_run_schedules_repo ON run_schedules(repo_id);
CREATE INDEX IF NOT EXISTS idx_run_schedules_next ON run_schedules(enabled, next_run_at);

-- Files kept from a run's actions/upload-artifact uploads (ACT-36). The files are in
-- <data dir>/artifacts/<run id>/<stored_name>; see artifacts.py.
CREATE TABLE IF NOT EXISTS run_artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    artifact_name TEXT NOT NULL,
    path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    stored_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (run_id, artifact_name, path)
);

-- One row per run whose artifacts were kept: totals, and whether a limit cut them.
CREATE TABLE IF NOT EXISTS run_artifact_sets (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    total_bytes INTEGER NOT NULL,
    file_count INTEGER NOT NULL,
    truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
    note TEXT NOT NULL DEFAULT '',
    kept_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_run_artifact_sets_kept ON run_artifact_sets(kept_at);
"""


# Columns the scheduler reads for limits and priorities (repos AS rp, tokens AS tk).
QUEUE_RULE_COLUMNS_SQL = """
                       rp.max_active_runs AS repo_max_active_runs,
                       rp.queue_priority AS repo_priority,
                       tk.max_active_runs AS token_max_active_runs,
                       tk.queue_priority AS token_priority
"""

# (table, column, definition) added by migration 8.
MIGRATION_8_COLUMNS = (
    ("runs", "token_id", "INTEGER"),
    ("tokens", "max_active_runs", "INTEGER"),
    ("tokens", "queue_priority", "INTEGER NOT NULL DEFAULT 0"),
    ("repos", "max_active_runs", "INTEGER"),
    ("repos", "queue_priority", "INTEGER NOT NULL DEFAULT 0"),
    (
        "repos",
        "cancel_outdated_branches",
        "INTEGER NOT NULL DEFAULT 0 CHECK (cancel_outdated_branches IN (0, 1))",
    ),
    ("repos", "default_branch", "TEXT NOT NULL DEFAULT ''"),
)


def run_filter(repo_name: str | None, status: str | None) -> tuple[list[str], list[Any]]:
    """The WHERE terms (and their values) for runs of a repo and a status."""
    clauses: list[str] = []
    params: list[Any] = []
    if repo_name:
        clauses.append("repo_name = ?")
        params.append(repo_name)
    if status:
        clauses.append("status = ?")
        params.append(status)
    return clauses, params


class Database:
    """Thread-safe SQLite repository with automatic migrations and WAL concurrency."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        # Called with a run's ID after finish_run commits, to wake callers waiting for it.
        self.on_run_finished: Callable[[str], None] | None = None
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    @contextmanager
    def connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            with self._write_lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    yield conn
                    conn.execute("COMMIT;")
                except Exception:
                    try:
                        conn.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    conn.close()
        else:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    def _migrate(self) -> None:
        with self._write_lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
                now = utc_now_iso()
                cur1 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 1"
                ).fetchone()
                if not cur1:
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)",
                        (now,),
                    )

                # Migration 2: widen repos.credential_type CHECK to include 'global' on v1 databases
                # and seed singleton global_settings row.
                cur2 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 2"
                ).fetchone()
                if not cur2:
                    table_sql_row = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='repos'"
                    ).fetchone()
                    if table_sql_row and "'global'" not in (table_sql_row["sql"] or ""):
                        conn.execute("PRAGMA foreign_keys=OFF;")
                        conn.execute("BEGIN IMMEDIATE;")
                        try:
                            conn.execute(
                                """
                                CREATE TABLE repos_v2 (
                                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                                    name TEXT NOT NULL UNIQUE,
                                    git_url TEXT NOT NULL,
                                    credential_type TEXT NOT NULL DEFAULT 'global'
                                        CHECK (credential_type IN ('global', 'none', 'token', 'deploy_key')),
                                    encrypted_credential TEXT NOT NULL DEFAULT '',
                                    default_image TEXT NOT NULL,
                                    timeout_seconds INTEGER NOT NULL DEFAULT 1800 CHECK (timeout_seconds >= 1),
                                    encrypted_secrets TEXT NOT NULL DEFAULT '',
                                    secret_keys_json TEXT NOT NULL DEFAULT '[]',
                                    created_at TEXT NOT NULL,
                                    updated_at TEXT NOT NULL
                                );
                                """
                            )
                            conn.execute(
                                """
                                INSERT INTO repos_v2 (
                                    id, name, git_url, credential_type, encrypted_credential,
                                    default_image, timeout_seconds, encrypted_secrets, secret_keys_json,
                                    created_at, updated_at
                                )
                                SELECT
                                    id, name, git_url, credential_type, encrypted_credential,
                                    default_image, timeout_seconds, encrypted_secrets, secret_keys_json,
                                    created_at, updated_at
                                FROM repos;
                                """
                            )
                            conn.execute("DROP TABLE repos;")
                            conn.execute("ALTER TABLE repos_v2 RENAME TO repos;")
                            seq_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM repos").fetchone()
                            if seq_row and int(seq_row["m"]) > 0:
                                conn.execute("DELETE FROM sqlite_sequence WHERE name = 'repos';")
                                conn.execute(
                                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('repos', ?);",
                                    (int(seq_row["m"]),),
                                )
                            conn.execute("COMMIT;")
                        except Exception:
                            conn.execute("ROLLBACK;")
                            raise
                        finally:
                            conn.execute("PRAGMA foreign_keys=ON;")

                    conn.execute(
                        """
                        INSERT OR IGNORE INTO global_settings (
                            id, git_credential_type, encrypted_git_credential, updated_at
                        ) VALUES (1, 'none', '', ?)
                        """,
                        (now,),
                    )
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (2, ?)",
                        (now,),
                    )
                else:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO global_settings (
                            id, git_credential_type, encrypted_git_credential, updated_at
                        ) VALUES (1, 'none', '', ?)
                        """,
                        (now,),
                    )

                # Migration 3: add per-repo allow_dind column for optional DinD job access
                cur3 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 3"
                ).fetchone()
                if not cur3:
                    cols = {
                        r["name"]
                        for r in conn.execute("PRAGMA table_info(repos)").fetchall()
                    }
                    if "allow_dind" not in cols:
                        conn.execute(
                            "ALTER TABLE repos ADD COLUMN allow_dind INTEGER NOT NULL DEFAULT 0 CHECK (allow_dind IN (0, 1))"
                        )
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (3, ?)",
                        (now,),
                    )

                # Migration 4: fill run_log_sizes from logs stored before it existed
                # (one read of the stored logs; run_steps itself is not rewritten).
                cur4 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 4"
                ).fetchone()
                if not cur4:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        conn.execute(
                            f"""
                            INSERT OR REPLACE INTO run_log_sizes (run_id, log_bytes)
                            SELECT run_id, SUM(LENGTH(CAST(log_text AS BLOB)))
                            FROM run_steps
                            WHERE log_text NOT LIKE '{LOG_CLEARED_PREFIX}%' AND log_text != ''
                              AND run_id IN (SELECT id FROM runs)
                            GROUP BY run_id
                            """
                        )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (4, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                # Migration 5: add run_group and replaced_by_run_id for opt-in outdated run cancellation
                cur5 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 5"
                ).fetchone()
                if not cur5:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        run_cols = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(runs)").fetchall()
                        }
                        if "run_group" not in run_cols:
                            conn.execute("ALTER TABLE runs ADD COLUMN run_group TEXT")
                        if "replaced_by_run_id" not in run_cols:
                            conn.execute(
                                "ALTER TABLE runs ADD COLUMN replaced_by_run_id TEXT"
                            )
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_runs_repo_group_status "
                            "ON runs(repo_id, run_group, status)"
                        )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (5, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise
                else:
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_runs_repo_group_status "
                        "ON runs(repo_id, run_group, status)"
                    )

                # Migration 6: ensure run_resources table exists for timing and sampled RAM/CPU metrics
                cur6 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 6"
                ).fetchone()
                if not cur6:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS run_resources (
                                run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
                                slot_id TEXT,
                                queue_seconds REAL,
                                run_seconds REAL,
                                peak_ram_bytes INTEGER,
                                peak_cpu_percent REAL,
                                cpu_seconds REAL,
                                sample_count INTEGER NOT NULL DEFAULT 0,
                                measurement_source TEXT NOT NULL DEFAULT 'sampled_docker_stats',
                                oom_killed INTEGER NOT NULL DEFAULT 0 CHECK (oom_killed IN (0, 1)),
                                updated_at TEXT NOT NULL
                            )
                            """
                        )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (6, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                # Migration 7: resource-aware scheduler columns & workflow_resource_limits
                cur7 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 7"
                ).fetchone()
                if not cur7:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        repo_cols = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(repos)").fetchall()
                        }
                        if "default_ram_mb" not in repo_cols:
                            conn.execute("ALTER TABLE repos ADD COLUMN default_ram_mb INTEGER")
                        if "default_cpus" not in repo_cols:
                            conn.execute("ALTER TABLE repos ADD COLUMN default_cpus REAL")

                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS workflow_resource_limits (
                                repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
                                workflow_path TEXT NOT NULL,
                                ram_mb INTEGER,
                                cpus REAL,
                                updated_at TEXT NOT NULL,
                                PRIMARY KEY (repo_id, workflow_path)
                            )
                            """
                        )

                        rr_cols = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(run_resources)").fetchall()
                        }
                        if "requested_ram_mb" not in rr_cols:
                            conn.execute(
                                "ALTER TABLE run_resources ADD COLUMN requested_ram_mb INTEGER"
                            )
                        if "requested_cpus" not in rr_cols:
                            conn.execute(
                                "ALTER TABLE run_resources ADD COLUMN requested_cpus REAL"
                            )
                        if "ram_limit_source" not in rr_cols:
                            conn.execute(
                                "ALTER TABLE run_resources ADD COLUMN ram_limit_source TEXT"
                            )
                        if "cpu_limit_source" not in rr_cols:
                            conn.execute(
                                "ALTER TABLE run_resources ADD COLUMN cpu_limit_source TEXT"
                            )
                        if "reservation_active" not in rr_cols:
                            conn.execute(
                                "ALTER TABLE run_resources ADD COLUMN reservation_active "
                                "INTEGER NOT NULL DEFAULT 0 CHECK (reservation_active IN (0, 1))"
                            )
                        if "allow_dind" not in rr_cols:
                            conn.execute(
                                "ALTER TABLE run_resources ADD COLUMN allow_dind "
                                "INTEGER NOT NULL DEFAULT 0 CHECK (allow_dind IN (0, 1))"
                            )
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_run_resources_reservation "
                            "ON run_resources(reservation_active, slot_id)"
                        )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (7, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise
                else:
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_run_resources_reservation "
                        "ON run_resources(reservation_active, slot_id)"
                    )

                # Migration 8: fair queue (active run limits, priorities, the token of each run)
                # and cancelling outdated branch runs by default
                cur8 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 8"
                ).fetchone()
                if not cur8:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        for table, column, definition in MIGRATION_8_COLUMNS:
                            cols = {
                                r["name"]
                                for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
                            }
                            if column not in cols:
                                conn.execute(
                                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                                )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (8, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                self._migrate_run_options(conn, now)

                # Migration 10: sampled peak RAM kept apart from the cgroup peak, and per container
                cur10 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 10"
                ).fetchone()
                if not cur10:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        rr_cols10 = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(run_resources)").fetchall()
                        }
                        if "sampled_peak_ram_bytes" not in rr_cols10:
                            conn.execute(
                                "ALTER TABLE run_resources ADD COLUMN sampled_peak_ram_bytes INTEGER"
                            )
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS run_container_peaks (
                                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                                container_id TEXT NOT NULL,
                                name TEXT NOT NULL DEFAULT '',
                                image TEXT NOT NULL DEFAULT '',
                                peak_ram_bytes INTEGER NOT NULL DEFAULT 0,
                                peak_cpu_percent REAL NOT NULL DEFAULT 0,
                                PRIMARY KEY (run_id, container_id)
                            )
                            """
                        )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (10, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                # Migration 11: settings for the Impact page (estimated GitHub cost avoided)
                cur11 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 11"
                ).fetchone()
                if not cur11:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS impact_settings (
                                id INTEGER PRIMARY KEY CHECK (id = 1),
                                github_rate_per_minute REAL,
                                updated_at TEXT NOT NULL
                            )
                            """
                        )
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS impact_repos (
                                repo_id INTEGER PRIMARY KEY REFERENCES repos(id) ON DELETE CASCADE,
                                added_at TEXT NOT NULL
                            )
                            """
                        )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (11, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                # Migration 12: secrets only for the default branch (ACT-32), and the private
                # networks each repository's jobs may reach (ACT-30).
                cur12 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 12"
                ).fetchone()
                if not cur12:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        repo_cols = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(repos)").fetchall()
                        }
                        if "default_branch_secret_keys_json" not in repo_cols:
                            conn.execute(
                                "ALTER TABLE repos ADD COLUMN default_branch_secret_keys_json "
                                "TEXT NOT NULL DEFAULT '[]'"
                            )
                        if "job_allowed_networks" not in repo_cols:
                            conn.execute(
                                "ALTER TABLE repos ADD COLUMN job_allowed_networks "
                                "TEXT NOT NULL DEFAULT ''"
                            )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (12, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                # Migration 14: GitHub integration tables (PR runs, approvals, webhooks,
                # commit statuses). SCHEMA_SQL creates them; only new tables, no ALTERs.
                cur14 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 14"
                ).fetchone()
                if not cur14:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        tables = {
                            r["name"]
                            for r in conn.execute(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            ).fetchall()
                        }
                        missing = {
                            "github_settings",
                            "github_repo_settings",
                            "github_pr_commits",
                            "github_commit_statuses",
                            "github_webhook_deliveries",
                        } - tables
                        if missing:
                            raise RuntimeError(f"Migration 14: tables missing: {sorted(missing)}")
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (14, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                # Migration 15: move step logs into run_step_log_chunks (ACT-7)
                cur15 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 15"
                ).fetchone()
                if not cur15:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        step_cols = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(run_steps)").fetchall()
                        }
                        if "log_chars" not in step_cols:
                            conn.execute(
                                "ALTER TABLE run_steps ADD COLUMN log_chars INTEGER NOT NULL DEFAULT 0"
                            )
                        self._move_step_logs_to_chunks(conn)
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (15, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                # Migration 17: kept run artifacts (ACT-36). SCHEMA_SQL creates the tables.
                cur17 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 17"
                ).fetchone()
                if not cur17:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        tables = {
                            r["name"]
                            for r in conn.execute(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            ).fetchall()
                        }
                        missing = {"run_artifacts", "run_artifact_sets"} - tables
                        if missing:
                            raise RuntimeError(f"Migration 17: tables missing: {sorted(missing)}")
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (17, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                self._migrate_rerun_link(conn, now)

                # Migration 20: scheduled runs (ACT-39). SCHEMA_SQL creates run_schedules;
                # runs remember which schedule started them.
                cur20 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 20"
                ).fetchone()
                if not cur20:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        run_cols = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(runs)").fetchall()
                        }
                        if "schedule_id" not in run_cols:
                            conn.execute("ALTER TABLE runs ADD COLUMN schedule_id INTEGER")
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (20, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise

                # Migration 22: build a repository's runner image from its Dockerfile (ACT-41)
                cur22 = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = 22"
                ).fetchone()
                if not cur22:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        repo_cols = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(repos)").fetchall()
                        }
                        if "runner_build" not in repo_cols:
                            conn.execute(
                                "ALTER TABLE repos ADD COLUMN runner_build TEXT NOT NULL "
                                "DEFAULT 'off' CHECK (runner_build IN ('off', 'fallback', 'fail'))"
                            )
                        conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (22, ?)",
                            (now,),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise
            finally:
                conn.close()

    @staticmethod
    def _migrate_rerun_link(conn: sqlite3.Connection, now: str) -> None:
        """Migration 18: link a rerun of failed jobs to the run it reruns (ACT-37)."""
        index_sql = (
            "CREATE INDEX IF NOT EXISTS idx_runs_rerun_of ON runs(rerun_of_run_id)"
        )
        if conn.execute("SELECT 1 FROM schema_migrations WHERE version = 18").fetchone():
            conn.execute(index_sql)
            return
        conn.execute("BEGIN IMMEDIATE;")
        try:
            run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "rerun_of_run_id" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN rerun_of_run_id TEXT")
            conn.execute(index_sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (18, ?)", (now,)
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    @staticmethod
    def _migrate_run_options(conn: sqlite3.Connection, now: str) -> None:
        """Migration 9: run only chosen jobs (ACT-26) and reuse passing results (ACT-8)."""
        cur9 = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 9"
        ).fetchone()
        if cur9:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_reuse ON runs(repo_id, reuse_key)"
            )
            return
        conn.execute("BEGIN IMMEDIATE;")
        try:
            run_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()
            }
            if "job_filter" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN job_filter TEXT")
            if "reuse_key" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN reuse_key TEXT")
            if "reused_from_run_id" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN reused_from_run_id TEXT")
            if "skip_reuse" not in run_cols:
                conn.execute(
                    "ALTER TABLE runs ADD COLUMN skip_reuse "
                    "INTEGER NOT NULL DEFAULT 0 CHECK (skip_reuse IN (0, 1))"
                )
            repo_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(repos)").fetchall()
            }
            if "reuse_max_age_hours" not in repo_cols:
                conn.execute(
                    "ALTER TABLE repos ADD COLUMN reuse_max_age_hours INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_reuse ON runs(repo_id, reuse_key)"
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (9, ?)",
                (now,),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    # ---- Global Git Credential ----

    def get_global_git_credential(self) -> dict[str, Any]:
        with self.connection(write=False) as conn:
            row = conn.execute(
                "SELECT git_credential_type, encrypted_git_credential, updated_at FROM global_settings WHERE id = 1"
            ).fetchone()
            if not row:
                return {
                    "git_credential_type": "none",
                    "encrypted_git_credential": "",
                    "updated_at": utc_now_iso(),
                }
            return dict(row)

    def set_global_git_credential(
        self,
        *,
        git_credential_type: str,
        encrypted_git_credential: str,
    ) -> dict[str, Any]:
        if git_credential_type not in VALID_GLOBAL_CREDENTIAL_TYPES:
            raise ValueError(f"Invalid global git_credential_type: {git_credential_type}")
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO global_settings (id, git_credential_type, encrypted_git_credential, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    git_credential_type = excluded.git_credential_type,
                    encrypted_git_credential = excluded.encrypted_git_credential,
                    updated_at = excluded.updated_at
                """,
                (git_credential_type, encrypted_git_credential, now),
            )
            row = conn.execute(
                "SELECT git_credential_type, encrypted_git_credential, updated_at FROM global_settings WHERE id = 1"
            ).fetchone()
            return dict(row)

    # ---- Tokens ----

    def insert_token(
        self,
        *,
        name: str,
        role: str,
        token_hash: str,
        token_prefix: str,
    ) -> dict[str, Any]:
        if role not in VALID_ROLES:
            raise ValueError(f"Invalid role: {role}")
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO tokens (name, role, token_hash, token_prefix, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, role, token_hash, token_prefix, now),
            )
            row = conn.execute(
                "SELECT id, name, role, token_prefix, created_at, last_used_at, revoked_at FROM tokens WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)

    def get_token_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        with self.connection(write=False) as conn:
            row = conn.execute(
                "SELECT id, name, role, token_prefix, created_at, last_used_at, revoked_at FROM tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            return dict(row) if row else None

    def touch_token_last_used(self, token_id: int) -> str:
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            conn.execute(
                "UPDATE tokens SET last_used_at = ? WHERE id = ?",
                (now, token_id),
            )
        return now

    def list_tokens(self) -> list[dict[str, Any]]:
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT id, name, role, token_prefix, created_at, last_used_at, revoked_at
                FROM tokens
                ORDER BY id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def revoke_token(self, token_id: int) -> bool:
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE tokens SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ?",
                (now, token_id),
            )
            return cur.rowcount > 0

    # ---- Audit Log (Append-Only) ----

    def append_audit(
        self,
        *,
        source: str,
        token_id: int | None,
        token_name: str,
        role: str | None,
        action: str,
        repo_name: str | None = None,
        run_id: str | None = None,
        result: str,
    ) -> int:
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_logs (
                    created_at, source, token_id, token_name, role, action, repo_name, run_id, result
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    source,
                    token_id,
                    token_name,
                    role,
                    action,
                    repo_name,
                    run_id,
                    result,
                ),
            )
            return int(cur.lastrowid)

    def list_audit_logs(self, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, source, token_id, token_name, role, action, repo_name, run_id, result
                FROM audit_logs
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_audit_logs(self) -> int:
        with self.connection(write=False) as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM audit_logs").fetchone()
            return int(row["cnt"])

    # ---- Repos ----

    def create_repo(
        self,
        *,
        name: str,
        git_url: str,
        credential_type: str,
        encrypted_credential: str,
        default_image: str,
        timeout_seconds: int,
        encrypted_secrets: str,
        secret_keys_json: str,
        allow_dind: bool = False,
        default_ram_mb: int | None = None,
        default_cpus: float | None = None,
        default_branch_secret_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO repos (
                    name, git_url, credential_type, encrypted_credential,
                    default_image, timeout_seconds, allow_dind,
                    default_ram_mb, default_cpus,
                    encrypted_secrets, secret_keys_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    git_url,
                    credential_type,
                    encrypted_credential,
                    default_image,
                    timeout_seconds,
                    1 if allow_dind else 0,
                    default_ram_mb,
                    default_cpus,
                    encrypted_secrets,
                    secret_keys_json,
                    now,
                    now,
                ),
            )
            if default_branch_secret_keys is not None:
                # Same transaction: a secret is never saved without its mark (ACT-32).
                self._set_default_branch_secret_keys(
                    conn, int(cur.lastrowid), default_branch_secret_keys
                )
            row = conn.execute(
                "SELECT * FROM repos WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def update_repo(
        self,
        repo_id: int,
        *,
        name: str,
        git_url: str,
        credential_type: str,
        encrypted_credential: str,
        default_image: str,
        timeout_seconds: int,
        encrypted_secrets: str,
        secret_keys_json: str,
        allow_dind: bool = False,
        default_ram_mb: int | None = None,
        default_cpus: float | None = None,
        default_branch_secret_keys: list[str] | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE repos
                SET name = ?,
                    git_url = ?,
                    credential_type = ?,
                    encrypted_credential = ?,
                    default_image = ?,
                    timeout_seconds = ?,
                    allow_dind = ?,
                    default_ram_mb = ?,
                    default_cpus = ?,
                    encrypted_secrets = ?,
                    secret_keys_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    git_url,
                    credential_type,
                    encrypted_credential,
                    default_image,
                    timeout_seconds,
                    1 if allow_dind else 0,
                    default_ram_mb,
                    default_cpus,
                    encrypted_secrets,
                    secret_keys_json,
                    now,
                    repo_id,
                ),
            )
            if cur.rowcount == 0:
                return None
            if default_branch_secret_keys is not None:
                # Same transaction: a secret is never saved without its mark (ACT-32).
                self._set_default_branch_secret_keys(conn, repo_id, default_branch_secret_keys)
            # Keep denormalized repo_name on existing runs consistent
            conn.execute(
                "UPDATE runs SET repo_name = ? WHERE repo_id = ?",
                (name, repo_id),
            )
            row = conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
            return dict(row)

    def set_repo_resource_limits(
        self,
        repo_id: int,
        *,
        default_ram_mb: int | None,
        default_cpus: float | None,
    ) -> dict[str, Any] | None:
        """Change only a repository's default limits, leaving its other settings alone."""
        with self.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE repos SET default_ram_mb = ?, default_cpus = ?, updated_at = ? WHERE id = ?",
                (default_ram_mb, default_cpus, utc_now_iso(), repo_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
            return dict(row)

    def set_repo_default_branch_secret_keys(self, repo_id: int, keys: list[str]) -> bool:
        """Store which of a repository's secrets only default branch runs get."""
        with self.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE repos SET default_branch_secret_keys_json = ?, updated_at = ? "
                "WHERE id = ?",
                (json.dumps(sorted(set(keys))), utc_now_iso(), repo_id),
            )
            return cur.rowcount > 0

    @staticmethod
    def _set_default_branch_secret_keys(
        conn: sqlite3.Connection, repo_id: int, keys: list[str]
    ) -> None:
        conn.execute(
            "UPDATE repos SET default_branch_secret_keys_json = ? WHERE id = ?",
            (json.dumps(sorted(set(keys))), repo_id),
        )

    def set_repo_job_allowed_networks(self, repo_id: int, networks: list[str]) -> bool:
        """Store the private networks this repository's jobs may reach, one per line."""
        with self.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE repos SET job_allowed_networks = ?, updated_at = ? WHERE id = ?",
                ("\n".join(networks), utc_now_iso(), repo_id),
            )
            return cur.rowcount > 0

    # ---- Workflow Resource Limits ----

    def set_workflow_resource_limit(
        self,
        repo_id: int,
        workflow_path: str,
        *,
        ram_mb: int | None = None,
        cpus: float | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO workflow_resource_limits (repo_id, workflow_path, ram_mb, cpus, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(repo_id, workflow_path) DO UPDATE SET
                    ram_mb = excluded.ram_mb,
                    cpus = excluded.cpus,
                    updated_at = excluded.updated_at
                """,
                (repo_id, workflow_path, ram_mb, cpus, now),
            )
            row = conn.execute(
                "SELECT * FROM workflow_resource_limits WHERE repo_id = ? AND workflow_path = ?",
                (repo_id, workflow_path),
            ).fetchone()
            return dict(row)

    def get_workflow_resource_limit(
        self, repo_id: int, workflow_path: str
    ) -> dict[str, Any] | None:
        with self.connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM workflow_resource_limits WHERE repo_id = ? AND workflow_path = ?",
                (repo_id, workflow_path),
            ).fetchone()
            return dict(row) if row else None

    def list_workflow_resource_limits(self, repo_id: int) -> list[dict[str, Any]]:
        with self.connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM workflow_resource_limits WHERE repo_id = ? ORDER BY workflow_path ASC",
                (repo_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_workflow_resource_limit(self, repo_id: int, workflow_path: str) -> bool:
        with self.connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM workflow_resource_limits WHERE repo_id = ? AND workflow_path = ?",
                (repo_id, workflow_path),
            )
            return cur.rowcount > 0

    def delete_repo(self, repo_id: int) -> bool:
        with self.connection(write=True) as conn:
            cur = conn.execute("DELETE FROM repos WHERE id = ?", (repo_id,))
            return cur.rowcount > 0

    def get_repo_by_id(self, repo_id: int) -> dict[str, Any] | None:
        with self.connection(write=False) as conn:
            row = conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
            return dict(row) if row else None

    def get_repo_by_name(self, name: str) -> dict[str, Any] | None:
        with self.connection(write=False) as conn:
            row = conn.execute("SELECT * FROM repos WHERE name = ?", (name,)).fetchone()
            return dict(row) if row else None

    def list_repos(self) -> list[dict[str, Any]]:
        with self.connection(write=False) as conn:
            rows = conn.execute("SELECT * FROM repos ORDER BY name ASC").fetchall()
            return [dict(r) for r in rows]

    # ---- Runs & Steps ----

    def create_run(
        self,
        *,
        repo_id: int,
        repo_name: str,
        requested_ref: str,
        workflow_path: str | None,
        event_name: str | None,
        is_private: bool,
        has_overlay: bool,
        has_replacement_workflow: bool,
        encrypted_payload: str,
        callback_url: str | None,
        triggered_by: str,
        run_group: str | None = None,
    ) -> dict[str, Any]:
        run_row, _ = self.create_run_and_cancel_outdated(
            repo_id=repo_id,
            repo_name=repo_name,
            requested_ref=requested_ref,
            workflow_path=workflow_path,
            event_name=event_name,
            is_private=is_private,
            has_overlay=has_overlay,
            has_replacement_workflow=has_replacement_workflow,
            encrypted_payload=encrypted_payload,
            callback_url=callback_url,
            triggered_by=triggered_by,
            run_group=run_group,
            cancel_outdated=False,
        )
        return run_row

    def create_run_and_cancel_outdated(
        self,
        *,
        repo_id: int,
        repo_name: str,
        requested_ref: str,
        workflow_path: str | None,
        event_name: str | None,
        is_private: bool,
        has_overlay: bool,
        has_replacement_workflow: bool,
        encrypted_payload: str,
        callback_url: str | None,
        triggered_by: str,
        run_group: str | None = None,
        cancel_outdated: bool = False,
        requested_ram_mb: int | None = None,
        requested_cpus: float | None = None,
        ram_limit_source: str | None = None,
        cpu_limit_source: str | None = None,
        allow_dind: bool = False,
        job_filter: str | None = None,
        skip_reuse: bool = False,
        token_id: int | None = None,
        may_cancel: Callable[[dict[str, Any]], bool] | None = None,
        merge_identical: bool = False,
        in_transaction: Callable[[sqlite3.Connection, dict[str, Any]], None] | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Queue a new run and optionally cancel older runs in the same (repo, group) atomically.

        ``may_cancel`` limits which older runs in the group are cancelled. With
        ``merge_identical``, an identical queued run is returned instead of a new one; its
        row then has ``merged_into_existing`` set.

        ``in_transaction`` runs inside the same transaction with the new run row. If it raises,
        nothing is saved and the error is passed on.

        ``connection`` is a write transaction the caller already holds, to queue several runs
        all at once or not at all; it's then the caller's to commit.
        """
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        replaced_rows: list[dict[str, Any]] = []
        with (
            nullcontext(connection) if connection is not None else self.connection(write=True)
        ) as conn:
            if merge_identical and not has_overlay and not has_replacement_workflow:
                twin = self._find_identical_queued_run(
                    conn,
                    repo_id=repo_id,
                    requested_ref=requested_ref,
                    workflow_path=workflow_path,
                    event_name=event_name,
                    is_private=is_private,
                    callback_url=callback_url,
                    run_group=run_group,
                    requested_ram_mb=requested_ram_mb,
                    requested_cpus=requested_cpus,
                    allow_dind=allow_dind,
                    job_filter=job_filter,
                    skip_reuse=skip_reuse,
                )
                if twin is not None:
                    return {**twin, "merged_into_existing": True}, []
            conn.execute(
                """
                INSERT INTO runs (
                    id, repo_id, repo_name, requested_ref, workflow_path, event_name,
                    is_private, has_overlay, has_replacement_workflow, encrypted_payload,
                    callback_url, status, triggered_by, run_group, job_filter, skip_reuse,
                    created_at, token_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    repo_name,
                    requested_ref,
                    workflow_path,
                    event_name,
                    1 if is_private else 0,
                    1 if has_overlay else 0,
                    1 if has_replacement_workflow else 0,
                    encrypted_payload,
                    callback_url,
                    triggered_by,
                    run_group,
                    job_filter,
                    1 if skip_reuse else 0,
                    now,
                    token_id,
                ),
            )
            if (
                requested_ram_mb is not None
                or requested_cpus is not None
                or ram_limit_source is not None
                or cpu_limit_source is not None
                or allow_dind
            ):
                conn.execute(
                    """
                    INSERT INTO run_resources (
                        run_id, requested_ram_mb, requested_cpus,
                        ram_limit_source, cpu_limit_source,
                        reservation_active, allow_dind, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        run_id,
                        requested_ram_mb,
                        requested_cpus,
                        ram_limit_source,
                        cpu_limit_source,
                        1 if allow_dind else 0,
                        now,
                    ),
                )
            if cancel_outdated and run_group:
                older = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE repo_id = ?
                      AND run_group = ?
                      AND id != ?
                      AND status IN ('queued', 'running')
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (repo_id, run_group, run_id),
                ).fetchall()
                replacement_msg = f"Replaced by {run_id}"
                for old in older:
                    if may_cancel is not None and not may_cancel(dict(old)):
                        continue
                    old_id = old["id"]
                    if old["status"] == "queued":
                        conn.execute(
                            """
                            UPDATE runs
                            SET status = 'cancelled',
                                cancel_requested = 1,
                                replaced_by_run_id = ?,
                                error_message = ?,
                                finished_at = ?
                            WHERE id = ? AND status = 'queued'
                            """,
                            (run_id, replacement_msg, now, old_id),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE runs
                            SET cancel_requested = 1,
                                replaced_by_run_id = ?,
                                error_message = ?
                            WHERE id = ? AND status = 'running'
                            """,
                            (run_id, replacement_msg, old_id),
                        )
                    updated_old = conn.execute(
                        "SELECT * FROM runs WHERE id = ?", (old_id,)
                    ).fetchone()
                    if updated_old:
                        replaced_rows.append(dict(updated_old))
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if in_transaction is not None:
                in_transaction(conn, dict(row))
        # Wake callers waiting for a replaced run (ACT-38), whoever replaced it: a new run
        # request, a newer pull request commit (ACT-2), or a rerun of failed jobs (ACT-37).
        self._notify_run_changed(r["id"] for r in replaced_rows)
        return dict(row), replaced_rows

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connection(write=False) as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return dict(row) if row else None

    def failed_job_ids(self, run_id: str, *, include_cancelled: bool = False) -> list[str]:
        """Job IDs with a failed step, in the order they first appear in the logs (ACT-37).

        ``include_cancelled`` also counts steps that ended ``cancelled``: in a timed-out run,
        those are the steps that were still running when it timed out.
        """
        statuses = "('failed', 'cancelled')" if include_cancelled else "('failed')"
        with self.connection(write=False) as conn:
            rows = conn.execute(
                f"""
                SELECT job_id, MIN(seq) AS first_seq FROM run_steps
                WHERE run_id = ? AND status IN {statuses}
                GROUP BY job_id ORDER BY first_seq ASC
                """,
                (run_id,),
            ).fetchall()
        return [str(r["job_id"]) for r in rows]

    def list_reruns_of(self, run_id: str) -> list[dict[str, Any]]:
        """Runs that rerun failed jobs of ``run_id``, oldest first (ACT-37)."""
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT id, status, job_filter, created_at FROM runs
                WHERE rerun_of_run_id = ? ORDER BY created_at ASC, rowid ASC
                """,
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_runs(
        self,
        *,
        repo_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
        before: tuple[str, int] | None = None,
        after: tuple[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """The newest runs, newest first; with ``before`` (a run's created_at and rowid) the
        newest older than it, with ``after`` the oldest newer than it (still newest first)."""
        clauses, params = run_filter(repo_name, status)
        order = "DESC"
        if before is not None:
            clauses.append("created_at <= ? AND (created_at < ? OR rowid < ?)")
            params += [before[0], before[0], before[1]]
        elif after is not None:
            clauses.append("created_at >= ? AND (created_at > ? OR rowid > ?)")
            params += [after[0], after[0], after[1]]
            order = "ASC"
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self.connection(write=False) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM runs
                {where_sql}
                ORDER BY created_at {order}, rowid {order}
                LIMIT ?
                """,
                params,
            ).fetchall()
        out = [dict(r) for r in rows]
        return out[::-1] if order == "ASC" else out

    def run_place(self, run_id: str) -> tuple[str, int] | None:
        """Where a run is in the newest-first order: its created_at and rowid."""
        with self.connection(write=False) as conn:
            row = conn.execute("SELECT created_at, rowid FROM runs WHERE id = ?", (run_id,)).fetchone()
        return (str(row[0]), int(row[1])) if row else None

    def count_runs_newer(
        self, place: tuple[str, int], *, repo_name: str | None = None, status: str | None = None
    ) -> int:
        """How many runs (of a repo, with a status) come before this place, newest first."""
        clauses, params = run_filter(repo_name, status)
        clauses.append("created_at >= ? AND (created_at > ? OR rowid > ?)")
        params += [place[0], place[0], place[1]]
        with self.connection(write=False) as conn:
            return int(
                conn.execute(
                    f"SELECT COUNT(*) FROM runs WHERE {' AND '.join(clauses)}", params
                ).fetchone()[0]
            )

    @staticmethod
    def _normalize_utc_dt(dt: datetime | None) -> datetime:
        if dt is None:
            return datetime.now(timezone.utc)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _parse_iso_dt(ts: str | None) -> datetime | None:
        if not ts:
            return None
        try:
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            return None

    def claim_next_queued_run(self) -> dict[str, Any] | None:
        """Legacy single-slot FIFO claim (limits off)."""
        return self.claim_next_run(
            healthy_slots=("slot-0",),
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
        )

    def claim_next_run(
        self,
        *,
        healthy_slots: Sequence[str],
        ram_budget_mb: int | None,
        cpu_budget: float | None,
        default_run_ram_mb: int,
        default_run_cpus: float,
        max_skip_wait_seconds: int,
        live_available_ram_mb: int | None = None,
        allow_dind_jobs_enabled: bool = False,
        now_dt: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Atomically pick the next runnable queued run and reserve its slot & budget."""
        now_obj = self._normalize_utc_dt(now_dt)
        now = now_obj.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        budgets_enabled = ram_budget_mb is not None and cpu_budget is not None
        healthy_list = list(healthy_slots)
        if not healthy_list:
            return None

        with self.connection(write=True) as conn:
            active_rows = conn.execute(
                """
                SELECT run_id, slot_id, requested_ram_mb, requested_cpus, allow_dind
                FROM run_resources
                WHERE reservation_active = 1
                """
            ).fetchall()

            busy_slots = {str(r["slot_id"]) for r in active_rows if r["slot_id"]}
            free_slots = [s for s in healthy_list if s not in busy_slots]
            if not free_slots:
                return None

            # A Docker-enabled run holds the entire server until its cleanup finishes.
            if any(bool(r["allow_dind"]) for r in active_rows):
                return None

            used_ram = sum(
                int(r["requested_ram_mb"])
                if r["requested_ram_mb"] is not None
                else int(default_run_ram_mb)
                for r in active_rows
            )
            used_cpu = sum(
                float(r["requested_cpus"])
                if r["requested_cpus"] is not None
                else float(default_run_cpus)
                for r in active_rows
            )
            free_ram = (int(ram_budget_mb) - used_ram) if budgets_enabled else None
            free_cpu = (float(cpu_budget) - used_cpu) if budgets_enabled else None

            queued_rows = conn.execute(
                f"""
                SELECT r.*,
                       rr.requested_ram_mb AS rr_ram_mb,
                       rr.requested_cpus AS rr_cpus,
                       rr.ram_limit_source AS rr_ram_source,
                       rr.cpu_limit_source AS rr_cpu_source,
                       rr.allow_dind AS rr_allow_dind,
                       rp.allow_dind AS repo_allow_dind,
                       {QUEUE_RULE_COLUMNS_SQL}
                FROM runs r
                LEFT JOIN run_resources rr ON rr.run_id = r.id
                LEFT JOIN repos rp ON rp.id = r.repo_id
                LEFT JOIN tokens tk ON tk.id = r.token_id
                WHERE r.status = 'queued'
                ORDER BY r.created_at ASC, r.rowid ASC
                """
            ).fetchall()
            queued_rows = order_queued_runs(
                queued_rows, now=now_obj, parse_ts=self._parse_iso_dt
            )
            limits = ActiveRunLimits(
                conn.execute(
                    "SELECT repo_id, token_id FROM runs WHERE status = 'running'"
                ).fetchall()
            )

            for row in queued_rows:
                run_id = row["id"]
                if row["cancel_requested"]:
                    conn.execute(
                        """
                        UPDATE runs
                        SET status = 'cancelled',
                            started_at = COALESCE(started_at, ?),
                            finished_at = COALESCE(finished_at, ?)
                        WHERE id = ? AND status = 'queued'
                        """,
                        (now, now, run_id),
                    )
                    continue
                if limits.blocked_reason(row) is not None:
                    # Over its repository's or token's limit: let other runs go first,
                    # and don't save space for it.
                    continue

                req_ram = (
                    int(row["rr_ram_mb"])
                    if row["rr_ram_mb"] is not None
                    else int(default_run_ram_mb)
                )
                req_cpu = (
                    float(row["rr_cpus"])
                    if row["rr_cpus"] is not None
                    else float(default_run_cpus)
                )
                ram_src = row["rr_ram_source"] or "default"
                cpu_src = row["rr_cpu_source"] or "default"
                run_is_dind = (
                    bool(row["rr_allow_dind"]) or bool(row["repo_allow_dind"])
                ) and allow_dind_jobs_enabled

                fits_dind = (not run_is_dind) or (len(active_rows) == 0)
                fits_budget = True
                exceeds_total_budget = False
                if budgets_enabled:
                    assert (
                        free_ram is not None
                        and free_cpu is not None
                        and ram_budget_mb is not None
                        and cpu_budget is not None
                    )
                    exceeds_total_budget = (
                        req_ram > int(ram_budget_mb)
                        or req_cpu > float(cpu_budget) + 1e-9
                    )
                    fits_budget = (req_ram <= free_ram) and (req_cpu <= free_cpu + 1e-9)
                fits_live_ram = True
                if budgets_enabled and live_available_ram_mb is not None:
                    fits_live_ram = req_ram <= live_available_ram_mb

                if fits_dind and fits_budget and fits_live_ram:
                    chosen_slot = free_slots[0]
                    cur = conn.execute(
                        """
                        UPDATE runs
                        SET status = 'running', started_at = ?
                        WHERE id = ? AND status = 'queued'
                        """,
                        (now, run_id),
                    )
                    if cur.rowcount != 1:
                        continue
                    conn.execute(
                        """
                        INSERT INTO run_resources (
                            run_id, slot_id, requested_ram_mb, requested_cpus,
                            ram_limit_source, cpu_limit_source,
                            reservation_active, allow_dind, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(run_id) DO UPDATE SET
                            slot_id = excluded.slot_id,
                            requested_ram_mb = COALESCE(run_resources.requested_ram_mb, excluded.requested_ram_mb),
                            requested_cpus = COALESCE(run_resources.requested_cpus, excluded.requested_cpus),
                            ram_limit_source = COALESCE(run_resources.ram_limit_source, excluded.ram_limit_source),
                            cpu_limit_source = COALESCE(run_resources.cpu_limit_source, excluded.cpu_limit_source),
                            reservation_active = 1,
                            allow_dind = excluded.allow_dind,
                            updated_at = excluded.updated_at
                        """,
                        (
                            run_id,
                            chosen_slot,
                            req_ram if budgets_enabled else row["rr_ram_mb"],
                            req_cpu if budgets_enabled else row["rr_cpus"],
                            ram_src if budgets_enabled else row["rr_ram_source"],
                            cpu_src if budgets_enabled else row["rr_cpu_source"],
                            1 if run_is_dind else 0,
                            now,
                        ),
                    )
                    updated = conn.execute(
                        "SELECT * FROM runs WHERE id = ?", (run_id,)
                    ).fetchone()
                    if updated:
                        result = dict(updated)
                        result["assigned_slot"] = chosen_slot
                        result["requested_ram_mb"] = req_ram if budgets_enabled else row["rr_ram_mb"]
                        result["requested_cpus"] = req_cpu if budgets_enabled else row["rr_cpus"]
                        result["allow_dind"] = 1 if run_is_dind else 0
                        return result
                    return None

                if not budgets_enabled:
                    # Legacy single-slot FIFO never skips ahead of the oldest queued run.
                    return None

                # Only trigger anti-starvation drain when active runs exist to drain AND
                # the blocked run can actually fit once the server is idle.
                if len(active_rows) > 0 and not exceeds_total_budget:
                    created_dt = self._parse_iso_dt(row["created_at"])
                    waited = (
                        (now_obj - created_dt).total_seconds()
                        if created_dt is not None
                        else 0.0
                    )
                    if waited >= max_skip_wait_seconds:
                        # Save space for the oldest blocked run so newer small runs cannot starve it.
                        return None

            return None

    def release_run_reservation(self, run_id: str) -> None:
        """Release a run's slot & resource reservation after cleanup succeeds."""
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            conn.execute(
                """
                UPDATE run_resources
                SET reservation_active = 0, updated_at = ?
                WHERE run_id = ? AND reservation_active = 1
                """,
                (now, run_id),
            )

    def release_slot_reservations(self, slot_id: str) -> int:
        """Release all active reservations bound to a slot after clean recovery/startup."""
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE run_resources
                SET reservation_active = 0, updated_at = ?
                WHERE slot_id = ? AND reservation_active = 1
                """,
                (now, slot_id),
            )
            return cur.rowcount

    def release_orphan_reservations(self, configured_slots: Sequence[str]) -> int:
        """Clear reservations for slots no longer configured (e.g., after scaling down)."""
        now = utc_now_iso()
        slots = list(configured_slots)
        with self.connection(write=True) as conn:
            if not slots:
                cur = conn.execute(
                    "UPDATE run_resources SET reservation_active = 0, updated_at = ? WHERE reservation_active = 1",
                    (now,),
                )
                return cur.rowcount
            placeholders = ", ".join("?" for _ in slots)
            cur = conn.execute(
                f"""
                UPDATE run_resources
                SET reservation_active = 0, updated_at = ?
                WHERE reservation_active = 1
                  AND (slot_id IS NULL OR slot_id NOT IN ({placeholders}))
                """,
                [now, *slots],
            )
            return cur.rowcount

    def list_active_reservations(self) -> list[dict[str, Any]]:
        with self.connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM run_resources WHERE reservation_active = 1 ORDER BY updated_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def explain_queued_runs(
        self,
        *,
        healthy_slots: Sequence[str],
        ram_budget_mb: int | None,
        cpu_budget: float | None,
        default_run_ram_mb: int,
        default_run_cpus: float,
        max_skip_wait_seconds: int,
        live_available_ram_mb: int | None = None,
        allow_dind_jobs_enabled: bool = False,
        now_dt: datetime | None = None,
        redact_private_blockers: bool = False,
    ) -> dict[str, str]:
        """Compute human-readable waiting reasons for all currently queued runs."""
        now_obj = self._normalize_utc_dt(now_dt)
        budgets_enabled = ram_budget_mb is not None and cpu_budget is not None
        healthy_list = list(healthy_slots)

        with self.connection(write=False) as conn:
            active_rows = conn.execute(
                """
                SELECT rr.run_id, rr.slot_id, rr.requested_ram_mb, rr.requested_cpus,
                       rr.allow_dind, COALESCE(r.is_private, 0) AS is_private
                FROM run_resources rr
                LEFT JOIN runs r ON r.id = rr.run_id
                WHERE rr.reservation_active = 1
                """
            ).fetchall()
            queued_rows = conn.execute(
                f"""
                SELECT r.id, r.created_at, r.is_private, r.repo_id, r.token_id,
                       rr.requested_ram_mb AS rr_ram_mb,
                       rr.requested_cpus AS rr_cpus,
                       rr.allow_dind AS rr_allow_dind,
                       rp.allow_dind AS repo_allow_dind,
                       {QUEUE_RULE_COLUMNS_SQL}
                FROM runs r
                LEFT JOIN run_resources rr ON rr.run_id = r.id
                LEFT JOIN repos rp ON rp.id = r.repo_id
                LEFT JOIN tokens tk ON tk.id = r.token_id
                WHERE r.status = 'queued' AND r.cancel_requested = 0
                ORDER BY r.created_at ASC, r.rowid ASC
                """
            ).fetchall()
            limits = ActiveRunLimits(
                conn.execute(
                    "SELECT repo_id, token_id FROM runs WHERE status = 'running'"
                ).fetchall()
            )

        if not queued_rows:
            return {}
        queued_rows = order_queued_runs(
            queued_rows, now=now_obj, parse_ts=self._parse_iso_dt
        )

        busy_slots = {str(r["slot_id"]) for r in active_rows if r["slot_id"]}
        free_slots = [s for s in healthy_list if s not in busy_slots]
        dind_holder_row = next((r for r in active_rows if bool(r["allow_dind"])), None)
        used_ram = sum(
            int(r["requested_ram_mb"])
            if r["requested_ram_mb"] is not None
            else int(default_run_ram_mb)
            for r in active_rows
        )
        used_cpu = sum(
            float(r["requested_cpus"])
            if r["requested_cpus"] is not None
            else float(default_run_cpus)
            for r in active_rows
        )
        free_ram = max(0, int(ram_budget_mb) - used_ram) if budgets_enabled else None
        free_cpu = max(0.0, float(cpu_budget) - used_cpu) if budgets_enabled else None

        reasons: dict[str, str] = {}
        saving_for_run_id: str | None = None
        saving_for_private = False
        fifo_blocked = False

        for row in queued_rows:
            run_id = str(row["id"])
            limit_reason = limits.blocked_reason(row)
            if limit_reason is not None:
                reasons[run_id] = limit_reason
                continue
            if not free_slots:
                reasons[run_id] = "No free slot"
                continue
            if dind_holder_row is not None:
                if redact_private_blockers and bool(dind_holder_row["is_private"]):
                    reasons[run_id] = "Waiting for an active Docker-enabled run to finish"
                else:
                    reasons[run_id] = (
                        f"Waiting for Docker-enabled {dind_holder_row['run_id']} to finish"
                    )
                continue
            if saving_for_run_id is not None:
                if redact_private_blockers and saving_for_private:
                    reasons[run_id] = "Space is being saved for an older queued run"
                else:
                    reasons[run_id] = f"Space is being saved for {saving_for_run_id}"
                continue
            if not budgets_enabled and fifo_blocked:
                reasons[run_id] = "Waiting for earlier queued runs"
                continue

            req_ram = (
                int(row["rr_ram_mb"])
                if row["rr_ram_mb"] is not None
                else int(default_run_ram_mb)
            )
            req_cpu = (
                float(row["rr_cpus"])
                if row["rr_cpus"] is not None
                else float(default_run_cpus)
            )
            run_is_dind = (
                bool(row["rr_allow_dind"]) or bool(row["repo_allow_dind"])
            ) and allow_dind_jobs_enabled

            blocked_reason: str | None = None
            exceeds_total_budget = False
            if run_is_dind and len(active_rows) > 0:
                blocked_reason = (
                    "Waiting for active runs to finish (Docker-enabled run needs the whole server)"
                )
            elif budgets_enabled:
                assert (
                    free_ram is not None
                    and free_cpu is not None
                    and ram_budget_mb is not None
                    and cpu_budget is not None
                )
                exceeds_total_budget = (
                    req_ram > int(ram_budget_mb)
                    or req_cpu > float(cpu_budget) + 1e-9
                )
                if req_ram > int(ram_budget_mb):
                    blocked_reason = (
                        f"Needs {req_ram} MB RAM (exceeds {int(ram_budget_mb)} MB server budget)"
                    )
                elif req_cpu > float(cpu_budget) + 1e-9:
                    blocked_reason = (
                        f"Needs {req_cpu:g} CPUs (exceeds {float(cpu_budget):g} CPU server budget)"
                    )
                elif req_ram > free_ram:
                    blocked_reason = f"Needs {req_ram} MB RAM; {free_ram} MB available"
                elif req_cpu > free_cpu + 1e-9:
                    shown_free_cpu = round(free_cpu, 2)
                    blocked_reason = f"Needs {req_cpu:g} CPUs; {shown_free_cpu:g} CPUs available"
                elif live_available_ram_mb is not None and req_ram > live_available_ram_mb:
                    blocked_reason = (
                        f"Waiting for host RAM (needs {req_ram} MB; {live_available_ram_mb} MB free)"
                    )

            if blocked_reason is not None:
                reasons[run_id] = blocked_reason
                if not budgets_enabled:
                    fifo_blocked = True
                elif len(active_rows) > 0 and not exceeds_total_budget:
                    created_dt = self._parse_iso_dt(row["created_at"])
                    waited = (
                        (now_obj - created_dt).total_seconds()
                        if created_dt is not None
                        else 0.0
                    )
                    if waited >= max_skip_wait_seconds:
                        saving_for_run_id = run_id
                        saving_for_private = bool(row["is_private"])
            else:
                reasons[run_id] = "Ready to start"

        return reasons

    def recover_interrupted_runs(self) -> list[str]:
        """Mark runs left in 'running' state from an unclean shutdown as failed."""
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            rows = conn.execute(
                "SELECT id FROM runs WHERE status = 'running'"
            ).fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                conn.execute(
                    """
                    UPDATE runs
                    SET status = 'failed',
                        error_message = 'Run interrupted by service restart',
                        finished_at = ?
                    WHERE status = 'running'
                    """,
                    (now,),
                )
            return ids

    def set_run_commit_sha(self, run_id: str, commit_sha: str) -> None:
        with self.connection(write=True) as conn:
            conn.execute(
                "UPDATE runs SET commit_sha = ? WHERE id = ?",
                (commit_sha, run_id),
            )

    # ---- Reusing passing results (ACT-8) ----

    def set_repo_reuse_max_age_hours(self, repo_id: int, hours: int) -> None:
        with self.connection(write=True) as conn:
            conn.execute(
                "UPDATE repos SET reuse_max_age_hours = ? WHERE id = ?",
                (hours, repo_id),
            )

    def set_run_reuse_key(self, run_id: str, reuse_key: str) -> None:
        with self.connection(write=True) as conn:
            conn.execute(
                "UPDATE runs SET reuse_key = ? WHERE id = ?",
                (reuse_key, run_id),
            )

    def set_run_reused_from(self, run_id: str, original_run_id: str) -> None:
        with self.connection(write=True) as conn:
            conn.execute(
                "UPDATE runs SET reused_from_run_id = ? WHERE id = ?",
                (original_run_id, run_id),
            )

    def find_reusable_run(
        self,
        *,
        repo_id: int,
        reuse_key: str,
        is_private: bool,
        finished_since: str,
        exclude_run_id: str,
    ) -> dict[str, Any] | None:
        """Newest run that really ran and passed with the same key, privacy and repository."""
        with self.connection(write=False) as conn:
            row = conn.execute(
                """
                SELECT * FROM runs
                WHERE repo_id = ?
                  AND reuse_key = ?
                  AND status = 'passed'
                  AND exit_code = 0
                  AND reused_from_run_id IS NULL
                  AND is_private = ?
                  AND finished_at >= ?
                  AND id != ?
                ORDER BY finished_at DESC, rowid DESC
                LIMIT 1
                """,
                (repo_id, reuse_key, 1 if is_private else 0, finished_since, exclude_run_id),
            ).fetchone()
            return dict(row) if row else None

    def request_cancel_run(self, run_id: str) -> tuple[dict[str, Any] | None, bool]:
        """Request cancellation. If queued, transitions immediately to cancelled."""
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None, False
            status = row["status"]
            if status in TERMINAL_RUN_STATUSES:
                return dict(row), False
            if status == "queued":
                conn.execute(
                    """
                    UPDATE runs
                    SET status = 'cancelled',
                        cancel_requested = 1,
                        finished_at = ?
                    WHERE id = ?
                    """,
                    (now, run_id),
                )
            else:
                conn.execute(
                    "UPDATE runs SET cancel_requested = 1 WHERE id = ?",
                    (run_id,),
                )
            updated = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        self._notify_run_changed([run_id])
        return dict(updated), True

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        exit_code: int | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any] | None:
        if status not in TERMINAL_RUN_STATUSES:
            raise ValueError(f"Not a terminal status: {status}")
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            # Finalize any still-running step rows
            step_final = "cancelled" if status in ("cancelled", "timed_out") else status
            conn.execute(
                """
                UPDATE run_steps
                SET status = CASE WHEN status = 'running' THEN ? ELSE status END,
                    finished_at = COALESCE(finished_at, ?)
                WHERE run_id = ?
                """,
                (step_final, now, run_id),
            )
            conn.execute(
                """
                UPDATE runs
                SET status = ?,
                    exit_code = ?,
                    error_message = ?,
                    finished_at = COALESCE(finished_at, ?),
                    -- A replacement that arrived after act had finished didn't stop this run.
                    replaced_by_run_id = CASE WHEN ? = 'cancelled'
                        THEN replaced_by_run_id ELSE NULL END
                WHERE id = ?
                """,
                (status, exit_code, error_message, now, status, run_id),
            )
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        self._notify_run_changed([run_id])
        return dict(row) if row else None

    def _notify_run_changed(self, run_ids: Iterable[str]) -> None:
        """Tell ``on_run_finished`` (callers waiting for a run, ACT-38) after a commit."""
        hook = self.on_run_finished
        if hook is None:
            return
        for run_id in run_ids:
            try:
                hook(run_id)
            except Exception:  # noqa: BLE001 - waking waiters must never undo a run change
                logger.exception("Could not wake callers waiting for %s", run_id)

    def claim_callback_delivery(self, run_id: str) -> bool:
        """Atomically claim callback delivery so each run's callback is sent at most once."""
        with self.connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE runs
                SET callback_status = 'sending'
                WHERE id = ? AND callback_url IS NOT NULL AND callback_status IS NULL
                """,
                (run_id,),
            )
            return cur.rowcount == 1

    def list_runs_needing_callback(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return finished runs with a callback_url whose callback has not yet been claimed."""
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT id, callback_url, status
                FROM runs
                WHERE status IN ('passed', 'failed', 'cancelled', 'timed_out')
                  AND callback_url IS NOT NULL
                  AND callback_status IS NULL
                ORDER BY finished_at ASC, rowid ASC
                LIMIT ?
                """,
                (max(1, min(limit, 500)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def set_callback_status(self, run_id: str, callback_status: str | None) -> None:
        with self.connection(write=True) as conn:
            conn.execute(
                "UPDATE runs SET callback_status = ? WHERE id = ?",
                (callback_status, run_id),
            )

    # ---- Run resource metrics (3A sampled, later 3B/3C whole-run) ----

    def upsert_run_resources(
        self,
        run_id: str,
        *,
        slot_id: str | None = None,
        queue_seconds: float | None = None,
        run_seconds: float | None = None,
        peak_ram_bytes: int | None = None,
        peak_cpu_percent: float | None = None,
        cpu_seconds: float | None = None,
        sample_count: int = 0,
        measurement_source: str = "sampled_docker_stats",
        oom_killed: bool = False,
        requested_ram_mb: int | None = None,
        requested_cpus: float | None = None,
        ram_limit_source: str | None = None,
        cpu_limit_source: str | None = None,
        allow_dind: bool | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO run_resources (
                    run_id, slot_id, queue_seconds, run_seconds,
                    peak_ram_bytes, peak_cpu_percent, cpu_seconds,
                    sample_count, measurement_source, oom_killed,
                    requested_ram_mb, requested_cpus, ram_limit_source, cpu_limit_source,
                    allow_dind, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    slot_id = COALESCE(excluded.slot_id, run_resources.slot_id),
                    queue_seconds = COALESCE(excluded.queue_seconds, run_resources.queue_seconds),
                    run_seconds = COALESCE(excluded.run_seconds, run_resources.run_seconds),
                    peak_ram_bytes = COALESCE(excluded.peak_ram_bytes, run_resources.peak_ram_bytes),
                    peak_cpu_percent = COALESCE(excluded.peak_cpu_percent, run_resources.peak_cpu_percent),
                    cpu_seconds = COALESCE(excluded.cpu_seconds, run_resources.cpu_seconds),
                    sample_count = CASE
                        WHEN excluded.sample_count > run_resources.sample_count THEN excluded.sample_count
                        ELSE run_resources.sample_count
                    END,
                    measurement_source = CASE
                        WHEN run_resources.measurement_source = 'cgroup_v2'
                             AND excluded.measurement_source != 'cgroup_v2'
                        THEN run_resources.measurement_source
                        ELSE excluded.measurement_source
                    END,
                    oom_killed = CASE
                        WHEN excluded.oom_killed = 1 THEN 1
                        ELSE run_resources.oom_killed
                    END,
                    requested_ram_mb = COALESCE(excluded.requested_ram_mb, run_resources.requested_ram_mb),
                    requested_cpus = COALESCE(excluded.requested_cpus, run_resources.requested_cpus),
                    ram_limit_source = COALESCE(excluded.ram_limit_source, run_resources.ram_limit_source),
                    cpu_limit_source = COALESCE(excluded.cpu_limit_source, run_resources.cpu_limit_source),
                    allow_dind = CASE
                        WHEN ? IS NOT NULL THEN excluded.allow_dind
                        ELSE run_resources.allow_dind
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    run_id,
                    slot_id,
                    queue_seconds,
                    run_seconds,
                    peak_ram_bytes,
                    peak_cpu_percent,
                    cpu_seconds,
                    max(0, int(sample_count)),
                    measurement_source,
                    1 if oom_killed else 0,
                    requested_ram_mb,
                    requested_cpus,
                    ram_limit_source,
                    cpu_limit_source,
                    1 if allow_dind else 0,
                    now,
                    allow_dind,
                ),
            )
            row = conn.execute(
                "SELECT * FROM run_resources WHERE run_id = ?", (run_id,)
            ).fetchone()
            return dict(row)

    def get_run_resources(self, run_id: str) -> dict[str, Any] | None:
        with self.connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM run_resources WHERE run_id = ?", (run_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_run_resources_map(self, run_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not run_ids:
            return {}
        placeholders = ", ".join("?" for _ in run_ids)
        with self.connection(write=False) as conn:
            rows = conn.execute(
                f"SELECT * FROM run_resources WHERE run_id IN ({placeholders})",
                run_ids,
            ).fetchall()
        return {r["run_id"]: dict(r) for r in rows}

    def record_sampled_peaks(
        self,
        run_id: str,
        *,
        sampled_peak_ram_bytes: int | None,
        containers: Sequence[dict[str, Any]] = (),
    ) -> None:
        """Keep the highest sampled RAM for the run and for each container.

        ``containers`` items have ``container_id``, ``name``, ``image``, ``peak_ram_bytes`` and
        ``peak_cpu_percent``. The run must already have a ``run_resources`` row.
        """
        with self.connection(write=True) as conn:
            if sampled_peak_ram_bytes is not None:
                conn.execute(
                    """
                    UPDATE run_resources
                    SET sampled_peak_ram_bytes = MAX(COALESCE(sampled_peak_ram_bytes, 0), ?)
                    WHERE run_id = ?
                    """,
                    (int(sampled_peak_ram_bytes), run_id),
                )
            for c in containers:
                conn.execute(
                    """
                    INSERT INTO run_container_peaks (
                        run_id, container_id, name, image, peak_ram_bytes, peak_cpu_percent
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, container_id) DO UPDATE SET
                        name = CASE WHEN excluded.name != '' THEN excluded.name
                                    ELSE run_container_peaks.name END,
                        image = CASE WHEN excluded.image != '' THEN excluded.image
                                     ELSE run_container_peaks.image END,
                        peak_ram_bytes = MAX(run_container_peaks.peak_ram_bytes,
                                             excluded.peak_ram_bytes),
                        peak_cpu_percent = MAX(run_container_peaks.peak_cpu_percent,
                                               excluded.peak_cpu_percent)
                    """,
                    (
                        run_id,
                        str(c["container_id"]),
                        str(c.get("name") or ""),
                        str(c.get("image") or ""),
                        max(0, int(c.get("peak_ram_bytes") or 0)),
                        max(0.0, float(c.get("peak_cpu_percent") or 0.0)),
                    ),
                )

    def list_run_container_peaks(self, run_id: str) -> list[dict[str, Any]]:
        """Containers sampled during a run, highest peak RAM first."""
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT container_id, name, image, peak_ram_bytes, peak_cpu_percent
                FROM run_container_peaks
                WHERE run_id = ?
                ORDER BY peak_ram_bytes DESC, name ASC
                """,
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_step_log(
        self,
        run_id: str,
        *,
        job_id: str,
        job_name: str,
        step_id: str,
        step_name: str,
        stage: str = "Main",
        status: str | None = None,
        exit_code: int | None = None,
        append_text: str = "",
        timestamp: str | None = None,
        max_log_chars: int = MAX_STEP_LOG_CHARS,
    ) -> None:
        ts = timestamp or utc_now_iso()
        with self.connection(write=True) as conn:
            existing = conn.execute(
                """
                SELECT id, status, exit_code, started_at, finished_at, log_chars AS log_len
                FROM run_steps
                WHERE run_id = ? AND job_id = ? AND step_id = ?
                """,
                (run_id, job_id, step_id),
            ).fetchone()
            if not existing:
                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM run_steps WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                next_seq = int(seq_row["next_seq"])
                new_status = status or "running"
                finished = ts if new_status in ("passed", "failed", "skipped", "cancelled") else None
                initial_log = append_text
                if len(initial_log) > max_log_chars:
                    initial_log = initial_log[:max_log_chars] + STEP_LOG_TRUNCATION_MARKER
                cur = conn.execute(
                    """
                    INSERT INTO run_steps (
                        run_id, seq, job_id, job_name, step_id, step_name, stage,
                        status, exit_code, started_at, finished_at, log_chars
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        next_seq,
                        job_id,
                        job_name,
                        step_id,
                        step_name,
                        stage,
                        new_status,
                        exit_code,
                        ts,
                        finished,
                        len(initial_log),
                    ),
                )
                self._append_log_chunks(conn, int(cur.lastrowid), initial_log)
                self._add_run_log_bytes(conn, run_id, initial_log)
            else:
                cur_len = int(existing["log_len"] or 0)
                chunk_to_append = ""
                if append_text and cur_len < max_log_chars:
                    remaining = max_log_chars - cur_len
                    if len(append_text) <= remaining:
                        chunk_to_append = append_text
                    else:
                        chunk_to_append = (
                            append_text[:remaining] + STEP_LOG_TRUNCATION_MARKER
                        )

                new_status = status or existing["status"]
                new_exit = exit_code if exit_code is not None else existing["exit_code"]
                finished = existing["finished_at"]
                if new_status in ("passed", "failed", "skipped", "cancelled") and not finished:
                    finished = ts
                if chunk_to_append:
                    conn.execute(
                        """
                        UPDATE run_steps
                        SET job_name = ?,
                            step_name = ?,
                            status = ?,
                            exit_code = ?,
                            finished_at = ?,
                            log_chars = log_chars + ?
                        WHERE id = ?
                        """,
                        (
                            job_name or job_id,
                            step_name or step_id,
                            new_status,
                            new_exit,
                            finished,
                            len(chunk_to_append),
                            existing["id"],
                        ),
                    )
                    self._append_log_chunks(conn, int(existing["id"]), chunk_to_append)
                    self._add_run_log_bytes(conn, run_id, chunk_to_append)
                else:
                    conn.execute(
                        """
                        UPDATE run_steps
                        SET job_name = ?,
                            step_name = ?,
                            status = ?,
                            exit_code = ?,
                            finished_at = ?
                        WHERE id = ?
                        """,
                        (
                            job_name or job_id,
                            step_name or step_id,
                            new_status,
                            new_exit,
                            finished,
                            existing["id"],
                        ),
                    )

    @staticmethod
    def _append_log_chunks(conn: sqlite3.Connection, step_row_id: int, text: str) -> None:
        """Add text to the end of a step's log; call in the transaction that writes it.

        Fills the last chunk up to ``LOG_CHUNK_CHARS``, then adds new chunks, so a write
        never rewrites more than one chunk, however long the log is.
        """
        if not text:
            return
        last = conn.execute(
            """
            SELECT chunk_no, text_chars FROM run_step_log_chunks
            WHERE step_row_id = ? ORDER BY chunk_no DESC LIMIT 1
            """,
            (step_row_id,),
        ).fetchone()
        pos = 0
        next_no = 0
        if last is not None:
            next_no = int(last["chunk_no"]) + 1
            room = LOG_CHUNK_CHARS - int(last["text_chars"])
            if room > 0:
                piece = text[:room]
                conn.execute(
                    """
                    UPDATE run_step_log_chunks
                    SET text = text || ?, text_chars = text_chars + ?
                    WHERE step_row_id = ? AND chunk_no = ?
                    """,
                    (piece, len(piece), step_row_id, last["chunk_no"]),
                )
                pos = len(piece)
        while pos < len(text):
            piece = text[pos : pos + LOG_CHUNK_CHARS]
            conn.execute(
                """
                INSERT INTO run_step_log_chunks (step_row_id, chunk_no, text_chars, text)
                VALUES (?, ?, ?, ?)
                """,
                (step_row_id, next_no, len(piece), piece),
            )
            pos += len(piece)
            next_no += 1

    @classmethod
    def _move_step_logs_to_chunks(cls, conn: sqlite3.Connection) -> None:
        """Migration 15: move each step's run_steps.log_text into chunks, one step at a time."""
        step_ids = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM run_steps WHERE log_text != '' ORDER BY id"
            ).fetchall()
        ]
        for step_row_id in step_ids:
            row = conn.execute(
                "SELECT log_text FROM run_steps WHERE id = ?", (step_row_id,)
            ).fetchone()
            text = row["log_text"]
            cls._append_log_chunks(conn, step_row_id, text)
            conn.execute(
                "UPDATE run_steps SET log_text = '', log_chars = ? WHERE id = ?",
                (len(text), step_row_id),
            )

    def list_run_steps(self, run_id: str) -> list[dict[str, Any]]:
        with self.connection(write=False) as conn:
            conn.execute("BEGIN;")  # one snapshot for the steps and their logs
            try:
                rows = conn.execute(
                    """
                    SELECT id, run_id, seq, job_id, job_name, step_id, step_name, stage,
                           status, exit_code, started_at, finished_at
                    FROM run_steps
                    WHERE run_id = ?
                    ORDER BY seq ASC
                    """,
                    (run_id,),
                ).fetchall()
                pieces: dict[int, list[str]] = {}
                for chunk in conn.execute(
                    """
                    SELECT step_row_id, text FROM run_step_log_chunks
                    WHERE step_row_id IN (SELECT id FROM run_steps WHERE run_id = ?)
                    ORDER BY step_row_id, chunk_no
                    """,
                    (run_id,),
                ):
                    pieces.setdefault(int(chunk["step_row_id"]), []).append(chunk["text"])
            finally:
                conn.execute("COMMIT;")
            steps = []
            for r in rows:
                step = dict(r)
                step["log_text"] = "".join(pieces.get(int(r["id"]), ()))
                steps.append(step)
            return steps

    def run_steps_fingerprint(self, run_id: str) -> tuple[int, int, int]:
        """(steps, total log characters, last step row) of a run, without reading any log.
        Changes when a step is added, its log grows, or its log is cleared."""
        with self.connection(write=False) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n, COALESCE(SUM(log_chars), 0) AS chars,
                       COALESCE(MAX(id), 0) AS last
                FROM run_steps WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        return int(row["n"]), int(row["chars"]), int(row["last"])

    def list_run_step_meta(self, run_id: str) -> list[dict[str, Any]]:
        """A run's steps in order, with each log's length (``log_chars``) but not its text.

        Reads no log chunks, so polling a run's details costs the same however long its logs are.
        """
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT id, run_id, seq, job_id, job_name, step_id, step_name, stage,
                       status, exit_code, started_at, finished_at, log_chars
                FROM run_steps
                WHERE run_id = ?
                ORDER BY seq ASC
                """,
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_step_log(self, run_id: str, job_id: str, step_id: str) -> dict[str, Any] | None:
        """One step and its whole log text (``log_text``), read in one snapshot, so
        ``log_chars`` is the length of that text. ``None`` if the run has no such step."""
        with self.connection(write=False) as conn:
            conn.execute("BEGIN;")  # one snapshot for the step and its log
            try:
                row = conn.execute(
                    """
                    SELECT id, run_id, seq, job_id, job_name, step_id, step_name, stage,
                           status, exit_code, started_at, finished_at, log_chars
                    FROM run_steps
                    WHERE run_id = ? AND job_id = ? AND step_id = ?
                    """,
                    (run_id, job_id, step_id),
                ).fetchone()
                pieces: list[str] = []
                if row is not None:
                    pieces = [
                        chunk["text"]
                        for chunk in conn.execute(
                            """
                            SELECT text FROM run_step_log_chunks
                            WHERE step_row_id = ? ORDER BY chunk_no
                            """,
                            (row["id"],),
                        )
                    ]
            finally:
                conn.execute("COMMIT;")
        if row is None:
            return None
        step = dict(row)
        step["log_text"] = "".join(pieces)
        return step

    def step_logs_starting_with(self, step_row_ids: list[int], prefix: str) -> set[int]:
        """The steps among ``step_row_ids`` whose log starts with ``prefix``, such as
        ``LOG_CLEARED_PREFIX``. Reads only the start of each log's first chunk."""
        if not step_row_ids or not prefix:
            return set()
        found: set[int] = set()
        with self.connection(write=False) as conn:
            for start in range(0, len(step_row_ids), 500):
                batch = step_row_ids[start : start + 500]
                placeholders = ", ".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT step_row_id FROM run_step_log_chunks
                    WHERE chunk_no = 0 AND step_row_id IN ({placeholders})
                      AND substr(text, 1, ?) = ?
                    """,
                    (*batch, len(prefix), prefix),
                ).fetchall()
                found.update(int(r["step_row_id"]) for r in rows)
        return found

    def count_run_steps_by_status(self, run_ids: list[str]) -> dict[str, dict[str, int]]:
        """Return ``{run_id: {step_status: count}}`` without loading any log text."""
        counts: dict[str, dict[str, int]] = {run_id: {} for run_id in run_ids}
        if not run_ids:
            return counts
        placeholders = ", ".join("?" for _ in run_ids)
        with self.connection(write=False) as conn:
            rows = conn.execute(
                f"""
                SELECT run_id, status, COUNT(*) AS n
                FROM run_steps
                WHERE run_id IN ({placeholders})
                GROUP BY run_id, status
                """,
                run_ids,
            ).fetchall()
        for row in rows:
            counts[row["run_id"]][row["status"]] = int(row["n"])
        return counts

    # ---- Log retention ----

    @staticmethod
    def _add_run_log_bytes(conn: sqlite3.Connection, run_id: str, text: str) -> None:
        """Count newly stored log text; call in the transaction that writes it."""
        if not text:
            return
        conn.execute(
            """
            INSERT INTO run_log_sizes (run_id, log_bytes) VALUES (?, ?)
            ON CONFLICT(run_id) DO UPDATE SET log_bytes = log_bytes + excluded.log_bytes
            """,
            (run_id, len(text.encode("utf-8"))),
        )

    _FINISHED_RUN_OLDER_THAN_SQL = (
        "SELECT id FROM runs WHERE status IN ('passed', 'failed', 'cancelled', 'timed_out') "
        "AND COALESCE(finished_at, created_at) < ?"
    )

    def run_log_stats(self, older_than_iso: str | None = None) -> dict[str, int]:
        """Count runs that still hold log text, and the bytes it takes.

        With ``older_than_iso``, only finished runs that ended before that UTC
        timestamp are counted; queued and running runs are never included.
        Reads the sizes in ``run_log_sizes``, never the log text.
        """
        with self.connection(write=False) as conn:
            return self._run_log_stats(conn, older_than_iso)

    def _run_log_stats(
        self, conn: sqlite3.Connection, older_than_iso: str | None
    ) -> dict[str, int]:
        where = ""
        params: tuple[Any, ...] = ()
        if older_than_iso is not None:
            where = f"WHERE run_id IN ({self._FINISHED_RUN_OLDER_THAN_SQL})"
            params = (older_than_iso,)
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS runs, COALESCE(SUM(log_bytes), 0) AS bytes
            FROM run_log_sizes
            {where}
            """,
            params,
        ).fetchone()
        return {"runs": int(row["runs"]), "bytes": int(row["bytes"])}

    def clear_run_logs_older_than(self, older_than_iso: str, marker: str) -> dict[str, int]:
        """Replace step log text of finished runs that ended before the cutoff.

        Runs, their status and their step results are kept; only the log text is
        swapped for ``marker`` (which must start with ``LOG_CLEARED_PREFIX``).
        """
        if not marker.startswith(LOG_CLEARED_PREFIX):
            raise ValueError("marker must start with LOG_CLEARED_PREFIX")
        with self.connection(write=True) as conn:
            stats = self._run_log_stats(conn, older_than_iso)
            step_row_ids = [
                (int(r["id"]),)
                for r in conn.execute(
                    f"""
                    SELECT s.id FROM run_steps s
                    WHERE s.log_chars > 0
                      AND s.run_id IN ({self._FINISHED_RUN_OLDER_THAN_SQL})
                      AND NOT EXISTS (
                          SELECT 1 FROM run_step_log_chunks c
                          WHERE c.step_row_id = s.id AND c.chunk_no = 0
                            AND c.text LIKE '{LOG_CLEARED_PREFIX}%'
                      )
                    """,
                    (older_than_iso,),
                ).fetchall()
            ]
            conn.executemany(
                "DELETE FROM run_step_log_chunks WHERE step_row_id = ?", step_row_ids
            )
            for (step_row_id,) in step_row_ids:
                self._append_log_chunks(conn, step_row_id, marker)
                conn.execute(
                    "UPDATE run_steps SET log_chars = ? WHERE id = ?",
                    (len(marker), step_row_id),
                )
            conn.execute(
                f"DELETE FROM run_log_sizes WHERE run_id IN ({self._FINISHED_RUN_OLDER_THAN_SQL})",
                (older_than_iso,),
            )
        return stats

    def vacuum(self) -> None:
        """Give freed pages back to the filesystem (SQLite keeps them otherwise)."""
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.execute("VACUUM;")
            finally:
                conn.close()

    # ---- Fair queue settings (active run limits and priorities) ----

    def set_repo_queue_limits(
        self, repo_id: int, *, max_active_runs: int | None, queue_priority: int
    ) -> bool:
        with self.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE repos SET max_active_runs = ?, queue_priority = ?, updated_at = ? WHERE id = ?",
                (max_active_runs, queue_priority, utc_now_iso(), repo_id),
            )
            return cur.rowcount > 0

    def set_token_queue_limits(
        self, token_id: int, *, max_active_runs: int | None, queue_priority: int
    ) -> bool:
        with self.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE tokens SET max_active_runs = ?, queue_priority = ? WHERE id = ?",
                (max_active_runs, queue_priority, token_id),
            )
            return cur.rowcount > 0

    def list_token_queue_limits(self) -> dict[int, dict[str, Any]]:
        with self.connection(write=False) as conn:
            rows = conn.execute(
                "SELECT id, max_active_runs, queue_priority FROM tokens"
            ).fetchall()
        return {
            int(r["id"]): {
                "max_active_runs": r["max_active_runs"],
                "queue_priority": int(r["queue_priority"] or 0),
            }
            for r in rows
        }

    @staticmethod
    def _find_identical_queued_run(
        conn: sqlite3.Connection,
        *,
        repo_id: int,
        requested_ref: str,
        workflow_path: str | None,
        event_name: str | None,
        is_private: bool,
        callback_url: str | None,
        run_group: str | None,
        requested_ram_mb: int | None,
        requested_cpus: float | None,
        allow_dind: bool,
        job_filter: str | None = None,
        skip_reuse: bool = False,
    ) -> dict[str, Any] | None:
        """An older queued run that would do exactly the same work as a new request."""
        row = conn.execute(
            """
            SELECT r.* FROM runs r
            LEFT JOIN run_resources rr ON rr.run_id = r.id
            WHERE r.repo_id = ? AND r.status = 'queued' AND r.cancel_requested = 0
              AND r.requested_ref = ? AND r.workflow_path IS ? AND r.event_name IS ?
              AND r.is_private = ? AND r.has_overlay = 0 AND r.has_replacement_workflow = 0
              AND r.callback_url IS ? AND r.run_group IS ?
              AND rr.requested_ram_mb IS ? AND rr.requested_cpus IS ?
              AND COALESCE(rr.allow_dind, 0) = ?
              AND r.job_filter IS ? AND r.skip_reuse = ?
              -- Pull request runs (ACT-2) follow their own rules, and a fork's need approval.
              AND NOT EXISTS (SELECT 1 FROM github_pr_commits g WHERE g.run_id = r.id)
            ORDER BY r.created_at ASC, r.rowid ASC
            LIMIT 1
            """,
            (
                repo_id,
                requested_ref,
                workflow_path,
                event_name,
                1 if is_private else 0,
                callback_url,
                run_group,
                requested_ram_mb,
                requested_cpus,
                1 if allow_dind else 0,
                job_filter,
                1 if skip_reuse else 0,
            ),
        ).fetchone()
        return dict(row) if row else None

    def set_repo_runner_build(self, repo_id: int, mode: str) -> bool:
        """Off, or build the runner image and fall back or fail if the build fails (ACT-41)."""
        with self.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE repos SET runner_build = ?, updated_at = ? WHERE id = ?",
                (mode, utc_now_iso(), repo_id),
            )
            return cur.rowcount > 0

    def set_repo_branch_rules(
        self, repo_id: int, *, cancel_outdated_branches: bool, default_branch: str
    ) -> bool:
        with self.connection(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE repos SET cancel_outdated_branches = ?, default_branch = ?, updated_at = ?
                WHERE id = ?
                """,
                (1 if cancel_outdated_branches else 0, default_branch, utc_now_iso(), repo_id),
            )
            return cur.rowcount > 0

    # ---- Queue status (drain mode) ----

    def count_active_and_queued_runs(self) -> dict[str, int]:
        """Number of running and queued runs."""
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT status, COUNT(*) AS cnt FROM runs
                WHERE status IN ('running', 'queued')
                GROUP BY status
                """
            ).fetchall()
        counts = {"running": 0, "queued": 0}
        for r in rows:
            counts[str(r["status"])] = int(r["cnt"])
        return counts
