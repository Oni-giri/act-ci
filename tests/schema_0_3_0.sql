-- The database schema Act-CI 0.3.0 (schema version 15) creates, from sqlite_master.

CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE repos (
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
    default_branch TEXT NOT NULL DEFAULT ''
);

CREATE TABLE global_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    git_credential_type TEXT NOT NULL DEFAULT 'none'
        CHECK (git_credential_type IN ('none', 'token', 'deploy_key')),
    encrypted_git_credential TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE tokens (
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

CREATE TABLE runs (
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
    token_id INTEGER
);

CREATE TABLE run_steps (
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

CREATE TABLE run_step_log_chunks (
    step_row_id INTEGER NOT NULL REFERENCES run_steps(id) ON DELETE CASCADE,
    chunk_no INTEGER NOT NULL,
    text_chars INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (step_row_id, chunk_no)
);

CREATE TABLE run_log_sizes (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    log_bytes INTEGER NOT NULL
);

CREATE TABLE workflow_resource_limits (
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    workflow_path TEXT NOT NULL,
    ram_mb INTEGER,
    cpus REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, workflow_path)
);

CREATE TABLE run_resources (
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

CREATE TABLE run_container_peaks (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    container_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    peak_ram_bytes INTEGER NOT NULL DEFAULT 0,
    peak_cpu_percent REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, container_id)
);

CREATE TABLE impact_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    github_rate_per_minute REAL,
    updated_at TEXT NOT NULL
);

CREATE TABLE impact_repos (
    repo_id INTEGER PRIMARY KEY REFERENCES repos(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL
);

CREATE TABLE audit_logs (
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

CREATE TABLE github_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    encrypted_read_token TEXT NOT NULL DEFAULT '',
    encrypted_status_token TEXT NOT NULL DEFAULT '',
    webhook_enabled INTEGER NOT NULL DEFAULT 0 CHECK (webhook_enabled IN (0, 1)),
    encrypted_webhook_secret TEXT NOT NULL DEFAULT '',
    public_base_url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE github_repo_settings (
    repo_id INTEGER PRIMARY KEY REFERENCES repos(id) ON DELETE CASCADE,
    pr_auto_run INTEGER NOT NULL DEFAULT 0 CHECK (pr_auto_run IN (0, 1)),
    pr_baseline_done INTEGER NOT NULL DEFAULT 0 CHECK (pr_baseline_done IN (0, 1)),
    post_statuses INTEGER NOT NULL DEFAULT 0 CHECK (post_statuses IN (0, 1)),
    statuses_since TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE github_pr_commits (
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

CREATE TABLE github_commit_statuses (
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

CREATE TABLE github_webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
);

CREATE INDEX idx_runs_status_created ON runs(status, created_at ASC);

CREATE INDEX idx_runs_repo_created ON runs(repo_name, created_at DESC);

CREATE INDEX idx_runs_repo_id_created ON runs(repo_id, created_at);

CREATE INDEX idx_run_steps_run_seq ON run_steps(run_id, seq ASC);

CREATE INDEX idx_audit_logs_created ON audit_logs(id DESC);

CREATE TRIGGER prevent_audit_logs_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only: UPDATE is forbidden');
END;

CREATE TRIGGER prevent_audit_logs_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only: DELETE is forbidden');
END;

CREATE INDEX idx_github_pr_commits_run ON github_pr_commits(run_id);

CREATE INDEX idx_github_pr_commits_state ON github_pr_commits(state, repo_id);

CREATE INDEX idx_github_commit_statuses_commit
    ON github_commit_statuses(repo_id, commit_sha, context);

CREATE INDEX idx_runs_repo_group_status ON runs(repo_id, run_group, status);

CREATE INDEX idx_run_resources_reservation ON run_resources(reservation_active, slot_id);

CREATE INDEX idx_runs_reuse ON runs(repo_id, reuse_key);
