-- An Act-CI 0.4.1 (4cf534f, schema version 22) database with realistic data.
-- Made by tests/make_upgrade_0_4_1_fixture.py; don't edit by hand.
BEGIN TRANSACTION;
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
INSERT INTO "audit_logs" VALUES(1,'2026-12-10T07:36:31.517313Z','api',1,'ci-bot','operator','repos.list',NULL,NULL,'ok');
INSERT INTO "audit_logs" VALUES(2,'2026-12-10T07:36:31.524488Z','api',1,'ci-bot','operator','runs.get','webapp','run_00793b30e09a4108','ok');
INSERT INTO "audit_logs" VALUES(3,'2026-12-10T07:36:31.530651Z','api',1,'ci-bot','operator','runs.trigger','webapp','run_0addf3867cd44701','ok');
INSERT INTO "audit_logs" VALUES(4,'2026-12-10T07:36:31.537429Z','api',2,'dashboard','viewer','repos.list',NULL,NULL,'ok');
INSERT INTO "audit_logs" VALUES(5,'2026-12-10T07:36:31.540973Z','api',3,'old-laptop','operator','repos.list',NULL,NULL,'unauthorized:revoked_token');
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
INSERT INTO "github_commit_statuses" VALUES('run_8887ceac47b54491',1,'ffffffffffffffffffffffffffffffffffffffff','act-ci/webapp','2026-12-10T07:36:31.545157Z','success',1,1,NULL,NULL,'2026-12-10T07:36:31.549917Z');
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
INSERT INTO "github_pr_commits" VALUES(1,1,7,'ffffffffffffffffffffffffffffffffffffffff','feature/x','main','example/webapp',0,'started','run_8887ceac47b54491','webhook',NULL,NULL,'2026-12-10T07:36:31.549291Z','2026-12-10T07:36:31.549291Z');
INSERT INTO "github_pr_commits" VALUES(2,1,8,'1111111111111111111111111111111111111111','patch-1','main','stranger/webapp',1,'awaiting_approval',NULL,'webhook',NULL,NULL,'2026-12-10T07:36:31.549335Z','2026-12-10T07:36:31.549335Z');
INSERT INTO "github_pr_commits" VALUES(3,1,9,'2222222222222222222222222222222222222222','patch-2','main','friend/webapp',1,'approved',NULL,'webhook','admin','2026-12-10T07:36:31.549352Z','2026-12-10T07:36:31.549352Z','2026-12-10T07:36:31.549352Z');
INSERT INTO "github_pr_commits" VALUES(4,1,7,'3333333333333333333333333333333333333333','feature/x','main','example/webapp',0,'superseded',NULL,'webhook',NULL,NULL,'2026-12-10T07:36:31.549378Z','2026-12-10T07:36:31.549378Z');
INSERT INTO "github_pr_commits" VALUES(5,1,5,'4444444444444444444444444444444444444444','old','main','example/webapp',0,'closed',NULL,'webhook',NULL,NULL,'2026-12-10T07:36:31.549392Z','2026-12-10T07:36:31.549392Z');
CREATE TABLE github_repo_settings (
    repo_id INTEGER PRIMARY KEY REFERENCES repos(id) ON DELETE CASCADE,
    pr_auto_run INTEGER NOT NULL DEFAULT 0 CHECK (pr_auto_run IN (0, 1)),
    pr_baseline_done INTEGER NOT NULL DEFAULT 0 CHECK (pr_baseline_done IN (0, 1)),
    post_statuses INTEGER NOT NULL DEFAULT 0 CHECK (post_statuses IN (0, 1)),
    statuses_since TEXT,
    updated_at TEXT NOT NULL
);
INSERT INTO "github_repo_settings" VALUES(1,1,0,1,'2026-12-10T07:36:31.543494Z','2026-12-10T07:36:31.543494Z');
CREATE TABLE github_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    encrypted_read_token TEXT NOT NULL DEFAULT '',
    encrypted_status_token TEXT NOT NULL DEFAULT '',
    webhook_enabled INTEGER NOT NULL DEFAULT 0 CHECK (webhook_enabled IN (0, 1)),
    encrypted_webhook_secret TEXT NOT NULL DEFAULT '',
    public_base_url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
INSERT INTO "github_settings" VALUES(1,'gAAAAABrGlZ_7eE2DuI_twhdUwONxj60rnzMiffkkTf6i-CJ1kK_o6fCyFo-7-u6xrKhW6dUMxKZEjm3q3ZRehS96ChPRERyQJHzFgmabGhY8xU6sS-Yr5j7il_SkZNw3YFqyoI9J1HA','gAAAAABrGlZ_RIiWRqUH9jep0Q8JX1pC8aChZhg_i6DVQQ5W0lVPvEDOI9Wrjoppl6Uw9SpdP4Fwe0imwlJsBWJJrsoFmWttLrqC2LYhk_xENDOmbqXXlNWPV-5LqI8jX_Fb17emLW7k',1,'gAAAAABrGlZ_u7RCkq_u0m_wUlFMfarAMPwfLxYJzpwM0u5qBaPXojmMHLpE5nyjuraMGhjUvgQ9ER7sPN6oslS_wXXbYEg5dCF3PwLdS5x8tJ4mzNhPDZUDT8zf49k_uA8YIZGGWZZk','https://ci.example.org','2026-12-10T07:36:31.542540Z');
CREATE TABLE github_webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
);
INSERT INTO "github_webhook_deliveries" VALUES('delivery-0001','2026-12-10T07:36:31.550679Z');
CREATE TABLE global_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    git_credential_type TEXT NOT NULL DEFAULT 'none'
        CHECK (git_credential_type IN ('none', 'token', 'deploy_key')),
    encrypted_git_credential TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
INSERT INTO "global_settings" VALUES(1,'token','gAAAAABrGlZ_fpL7qyJNH6sccEAQMCEz3n7VYuoLY2ACHDxd-hQZMIPSMgNxtobenIF9Hrc6mdyPfw4UHx6lLs4o6ROVHW8wVZo6kSm5bXxoOOu-ErP2CZyDrb6tuaP16g1Hzon3wACM','2026-12-10T07:36:31.445982Z');
CREATE TABLE impact_repos (
    repo_id INTEGER PRIMARY KEY REFERENCES repos(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL
);
INSERT INTO "impact_repos" VALUES(1,'2026-12-10T07:36:31.551185Z');
CREATE TABLE impact_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    github_rate_per_minute REAL,
    updated_at TEXT NOT NULL
);
INSERT INTO "impact_settings" VALUES(1,0.008,'2026-12-10T07:36:31.551185Z');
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
    default_branch TEXT NOT NULL DEFAULT '',
    runner_build TEXT NOT NULL DEFAULT 'off' CHECK (runner_build IN ('off', 'fallback', 'fail'))
);
INSERT INTO "repos" VALUES(1,'webapp','https://github.com/example/webapp.git','global','','catthehacker/ubuntu:act-22.04',1200,0,2048,1.5,12,'gAAAAABrGlZ_NwPu9-42JHqu0KejzdytOoUqlUkUO5pmj79mmh0wwOyQ0u2XW46mThp0wIupvRxgLkH0kFBFphkLnZuUVbMFG0LVd3ZymmGY4x__uUWiMf5RgAZbJoQszUjdSRVtHabzsJC8uZ7TA3a6vKOKXbMWUkKIpRhEFM-VT7CnE8iAS0SBMMAuufiFWGBtaVeHhMXk','["API_TOKEN", "DEPLOY_KEY"]','["API_TOKEN"]','10.20.0.0/16','2026-12-10T07:36:31.447310Z','2026-12-10T07:36:31.451532Z',2,5,1,'main','off');
INSERT INTO "repos" VALUES(2,'private-lib','https://github.com/example/private-lib.git','token','gAAAAABrGlZ_3JJcpYvIasuoLmokUusXVqDGyxj1d3uLnRjhGX0MZijxHchxkNtsCBW3UGBfflPOkQknN_BnSUDjWSDAHJV7S9oEYfJGT2sE7jl9WVNa5HkXKxkWy_hizWZosqoo3fKo','catthehacker/ubuntu:act-22.04',1800,0,NULL,NULL,0,'','[]','[]','','2026-12-10T07:36:31.449041Z','2026-12-10T07:36:31.451968Z',NULL,0,0,'','fallback');
CREATE TABLE run_artifact_sets (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    total_bytes INTEGER NOT NULL,
    file_count INTEGER NOT NULL,
    truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
    note TEXT NOT NULL DEFAULT '',
    kept_at TEXT NOT NULL
);
INSERT INTO "run_artifact_sets" VALUES('run_de99b0179127407c',2168,2,0,'','2026-12-10T07:36:31.470Z');
CREATE TABLE run_artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    artifact_name TEXT NOT NULL,
    path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    stored_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (run_id, artifact_name, path)
);
INSERT INTO "run_artifacts" VALUES(1,'run_de99b0179127407c','test-report','junit.xml',120,'0','2026-12-10T07:36:31.470Z');
INSERT INTO "run_artifacts" VALUES(2,'run_de99b0179127407c','screenshots','login.png',2048,'1','2026-12-10T07:36:31.470Z');
CREATE TABLE run_container_peaks (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    container_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    peak_ram_bytes INTEGER NOT NULL DEFAULT 0,
    peak_cpu_percent REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, container_id)
);
INSERT INTO "run_container_peaks" VALUES('run_00793b30e09a4108','c-9a4108','act-CI-test','node:20',536870912,87.5);
INSERT INTO "run_container_peaks" VALUES('run_de99b0179127407c','c-27407c','act-CI-test','node:20',1992294400,87.5);
CREATE TABLE run_log_sizes (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    log_bytes INTEGER NOT NULL
);
INSERT INTO "run_log_sizes" VALUES('run_00793b30e09a4108',33);
INSERT INTO "run_log_sizes" VALUES('run_de99b0179127407c',743);
INSERT INTO "run_log_sizes" VALUES('run_cd77842b15f7457b',9);
INSERT INTO "run_log_sizes" VALUES('run_b3e23760c07c49b6',13);
INSERT INTO "run_log_sizes" VALUES('run_e85b4706c0474330',18);
INSERT INTO "run_log_sizes" VALUES('run_e8e9d0531be04ac8',41);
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
INSERT INTO "run_resources" VALUES('run_00793b30e09a4108','docker-0',1.5,42.0,536870912,87.5,30.2,21,'sampled_docker_stats',0,2048,1.5,'repo','repo',0,0,'2026-12-10T07:36:31.461730Z',536870912);
INSERT INTO "run_resources" VALUES('run_de99b0179127407c','docker-0',1.5,42.0,1992294400,87.5,30.2,21,'sampled_docker_stats',1,2048,1.5,'repo','repo',0,0,'2026-12-10T07:36:31.468668Z',1992294400);
INSERT INTO "run_resources" VALUES('run_cd77842b15f7457b',NULL,NULL,NULL,NULL,NULL,NULL,0,'sampled_docker_stats',0,2048,1.5,'repo','repo',0,0,'2026-12-10T07:36:31.471343Z',NULL);
INSERT INTO "run_resources" VALUES('run_e8e9d0531be04ac8',NULL,NULL,NULL,NULL,NULL,NULL,0,'sampled_docker_stats',0,2048,1.5,'repo','repo',0,0,'2026-12-10T07:36:31.487846Z',NULL);
INSERT INTO "run_resources" VALUES('run_5614597dfcb848d8',NULL,NULL,NULL,NULL,NULL,NULL,0,'sampled_docker_stats',0,2048,1.5,'repo','repo',0,0,'2026-12-10T07:36:31.492864Z',NULL);
INSERT INTO "run_resources" VALUES('run_0addf3867cd44701',NULL,NULL,NULL,NULL,NULL,NULL,0,'sampled_docker_stats',0,2048,1.5,'repo','repo',0,0,'2026-12-10T07:36:31.529873Z',NULL);
INSERT INTO "run_resources" VALUES('run_8887ceac47b54491',NULL,NULL,NULL,NULL,NULL,NULL,0,'sampled_docker_stats',0,2048,1.5,'repo','repo',0,0,'2026-12-10T07:36:31.545157Z',NULL);
CREATE TABLE run_schedules (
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
INSERT INTO "run_schedules" VALUES(1,1,'0 3 * * *','main','.github/workflows/ci.yml',NULL,1,'2026-12-11T03:00:00.000000Z','2026-12-10T07:36:31.490Z','run_e8e9d0531be04ac8','started','2026-12-10T07:36:31.452545Z','2026-12-10T07:36:31.452545Z');
INSERT INTO "run_schedules" VALUES(2,2,'30 * * * *','main',NULL,NULL,0,NULL,NULL,NULL,NULL,'2026-12-10T07:36:31.453485Z','2026-12-10T07:36:31.453485Z');
CREATE TABLE run_step_log_chunks (
    step_row_id INTEGER NOT NULL REFERENCES run_steps(id) ON DELETE CASCADE,
    chunk_no INTEGER NOT NULL,
    text_chars INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (step_row_id, chunk_no)
);
INSERT INTO "run_step_log_chunks" VALUES(1,0,15,'Cloning webapp
');
INSERT INTO "run_step_log_chunks" VALUES(2,0,18,'3 passed in 0.10s
');
INSERT INTO "run_step_log_chunks" VALUES(3,0,15,'Cloning webapp
');
INSERT INTO "run_step_log_chunks" VALUES(4,0,728,'Deploying with key s3cr3t-deploy-value-4c1f
============================= test session starts ==============================
collected 3 items

tests/test_api.py .F.                                                    [100%]

=================================== FAILURES ===================================
_________________________________ test_login __________________________________

    def test_login():
>       assert login(''admin'') == 200
E       assert 500 == 200

tests/test_api.py:12: AssertionError
=========================== short test summary info ============================
FAILED tests/test_api.py::test_login - assert 500 == 200
========================= 1 failed, 2 passed in 0.12s =========================
');
INSERT INTO "run_step_log_chunks" VALUES(5,0,9,'3 passed
');
INSERT INTO "run_step_log_chunks" VALUES(6,0,13,'Compiling...
');
INSERT INTO "run_step_log_chunks" VALUES(7,0,18,'still building...
');
INSERT INTO "run_step_log_chunks" VALUES(8,0,41,'token=branch-only-api-token-77e2
running
');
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
INSERT INTO "run_steps" VALUES(1,'run_00793b30e09a4108',1,'build','Build','1','Checkout','Main','passed',NULL,'2026-12-10T07:36:31.459893Z','2026-12-10T07:36:31.460402Z','',15);
INSERT INTO "run_steps" VALUES(2,'run_00793b30e09a4108',2,'build','Build','2','Run tests','Main','passed',0,'2026-12-10T07:36:31.460828Z','2026-12-10T07:36:31.461318Z','',18);
INSERT INTO "run_steps" VALUES(3,'run_de99b0179127407c',1,'build','Build','1','Checkout','Main','passed',NULL,'2026-12-10T07:36:31.466842Z','2026-12-10T07:36:31.467341Z','',15);
INSERT INTO "run_steps" VALUES(4,'run_de99b0179127407c',2,'test','Test','2','Run tests','Main','failed',1,'2026-12-10T07:36:31.467749Z','2026-12-10T07:36:31.468262Z','',728);
INSERT INTO "run_steps" VALUES(5,'run_cd77842b15f7457b',1,'test','Test','2','Run tests','Main','passed',0,'2026-12-10T07:36:31.475212Z','2026-12-10T07:36:31.475805Z','',9);
INSERT INTO "run_steps" VALUES(6,'run_b3e23760c07c49b6',1,'build','Build','1','Compile','Main','cancelled',NULL,'2026-12-10T07:36:31.480498Z','2026-12-10T07:36:31.481023Z','',13);
INSERT INTO "run_steps" VALUES(7,'run_e85b4706c0474330',1,'build','Build','1','Long build','Main','failed',124,'2026-12-10T07:36:31.485943Z','2026-12-10T07:36:31.486454Z','',18);
INSERT INTO "run_steps" VALUES(8,'run_e8e9d0531be04ac8',1,'build','Build','1','Run tests','Main','running',NULL,'2026-12-10T07:36:31.491453Z',NULL,'',41);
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
    token_id INTEGER,
    rerun_of_run_id TEXT,
    schedule_id INTEGER
);
INSERT INTO "runs" VALUES('run_00793b30e09a4108',1,'webapp','main','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',NULL,NULL,0,0,0,'',NULL,NULL,'passed',0,0,NULL,'admin-ui',NULL,NULL,NULL,NULL,NULL,0,'2026-12-10T07:36:31.456577Z','2026-12-10T07:36:31.456577Z','2026-12-10T07:36:31.462652Z',NULL,NULL,NULL);
INSERT INTO "runs" VALUES('run_de99b0179127407c',1,'webapp','feature/login','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',NULL,NULL,0,0,0,'',NULL,NULL,'failed',0,1,'Job ''test'' failed','admin-ui','feature/login',NULL,NULL,NULL,NULL,0,'2026-12-10T07:36:31.463564Z','2026-12-10T07:36:31.463564Z','2026-12-10T07:36:31.469587Z',NULL,NULL,NULL);
INSERT INTO "runs" VALUES('run_cd77842b15f7457b',1,'webapp','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',NULL,NULL,0,0,0,'',NULL,NULL,'passed',0,0,NULL,'admin-ui',NULL,NULL,'test',NULL,NULL,0,'2026-12-10T07:36:31.471343Z','2026-12-10T07:36:31.471343Z','2026-12-10T07:36:31.476234Z',NULL,'run_de99b0179127407c',NULL);
INSERT INTO "runs" VALUES('run_b3e23760c07c49b6',2,'private-lib','main','cccccccccccccccccccccccccccccccccccccccc',NULL,NULL,1,0,0,'',NULL,NULL,'cancelled',1,NULL,'Cancelled by admin','admin-ui',NULL,NULL,NULL,NULL,NULL,0,'2026-12-10T07:36:31.477184Z','2026-12-10T07:36:31.477184Z','2026-12-10T07:36:31.481885Z',NULL,NULL,NULL);
INSERT INTO "runs" VALUES('run_e85b4706c0474330',2,'private-lib','main','dddddddddddddddddddddddddddddddddddddddd',NULL,NULL,0,0,0,'',NULL,NULL,'timed_out',0,NULL,'Run timed out after 1800s','admin-ui',NULL,NULL,NULL,NULL,NULL,0,'2026-12-10T07:36:31.482789Z','2026-12-10T07:36:31.482789Z','2026-12-10T07:36:31.486881Z',NULL,NULL,NULL);
INSERT INTO "runs" VALUES('run_e8e9d0531be04ac8',1,'webapp','main','eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',NULL,NULL,0,0,0,'',NULL,NULL,'running',0,NULL,NULL,'schedule:1',NULL,NULL,NULL,NULL,NULL,0,'2026-12-10T07:36:31.487846Z','2026-12-10T07:36:31.487846Z',NULL,NULL,NULL,1);
INSERT INTO "runs" VALUES('run_5614597dfcb848d8',1,'webapp','feature/queued',NULL,NULL,NULL,0,0,0,'',NULL,NULL,'queued',0,NULL,NULL,'admin-ui','feature/queued',NULL,NULL,NULL,NULL,0,'2026-12-10T07:36:31.492864Z',NULL,NULL,NULL,NULL,NULL);
INSERT INTO "runs" VALUES('run_0addf3867cd44701',1,'webapp','api-ref',NULL,NULL,NULL,0,0,0,'',NULL,NULL,'failed',0,2,NULL,'ci-bot','api-ref',NULL,NULL,NULL,NULL,0,'2026-12-10T07:36:31.529873Z','2026-12-10T07:36:31.529873Z','2026-12-10T07:36:31.529873Z',1,NULL,NULL);
INSERT INTO "runs" VALUES('run_8887ceac47b54491',1,'webapp','ffffffffffffffffffffffffffffffffffffffff','ffffffffffffffffffffffffffffffffffffffff',NULL,NULL,0,0,0,'',NULL,NULL,'passed',0,0,NULL,'admin-ui',NULL,NULL,NULL,NULL,NULL,0,'2026-12-10T07:36:31.545157Z','2026-12-10T07:36:31.545157Z','2026-12-10T07:36:31.548499Z',NULL,NULL,NULL);
CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
INSERT INTO "schema_migrations" VALUES(1,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(2,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(3,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(4,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(5,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(6,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(7,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(8,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(9,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(10,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(11,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(12,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(14,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(15,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(17,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(18,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(20,'2026-12-10T07:36:31.443222Z');
INSERT INTO "schema_migrations" VALUES(22,'2026-12-10T07:36:31.443222Z');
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
INSERT INTO "tokens" VALUES(1,'ci-bot','operator','f65092a84f78e53126cf1a1999ca71f5f934aa87023587ec00014c8e6586e86e','actci_upgrad','2026-12-10T07:36:31.453987Z','2026-12-10T07:36:31.528963Z',NULL,3,-2);
INSERT INTO "tokens" VALUES(2,'dashboard','viewer','3b98952d57d581fc9ff506897deb0735862c2736b06a87526419fee6eb794d05','actci_upgrad','2026-12-10T07:36:31.454420Z','2026-12-10T07:36:31.536521Z',NULL,NULL,0);
INSERT INTO "tokens" VALUES(3,'old-laptop','operator','109fc53d26f52f0fa2515f11ef31f92ae8dc82b0baceaa2c56d281c090c42ac7','actci_upgrad','2026-12-10T07:36:31.454860Z',NULL,'2026-12-10T07:36:31.455280Z',NULL,0);
CREATE TABLE workflow_resource_limits (
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    workflow_path TEXT NOT NULL,
    ram_mb INTEGER,
    cpus REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, workflow_path)
);
INSERT INTO "workflow_resource_limits" VALUES(1,'.github/workflows/e2e.yml',4096,2.0,'2026-12-10T07:36:31.450761Z');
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
CREATE INDEX idx_run_schedules_repo ON run_schedules(repo_id);
CREATE INDEX idx_run_schedules_next ON run_schedules(enabled, next_run_at);
CREATE INDEX idx_run_artifact_sets_kept ON run_artifact_sets(kept_at);
CREATE INDEX idx_runs_repo_group_status ON runs(repo_id, run_group, status);
CREATE INDEX idx_run_resources_reservation ON run_resources(reservation_active, slot_id);
CREATE INDEX idx_runs_reuse ON runs(repo_id, reuse_key);
CREATE INDEX idx_runs_rerun_of ON runs(rerun_of_run_id);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('repos',2);
INSERT INTO "sqlite_sequence" VALUES('run_schedules',2);
INSERT INTO "sqlite_sequence" VALUES('tokens',3);
INSERT INTO "sqlite_sequence" VALUES('run_steps',8);
INSERT INTO "sqlite_sequence" VALUES('run_artifacts',2);
INSERT INTO "sqlite_sequence" VALUES('audit_logs',5);
INSERT INTO "sqlite_sequence" VALUES('github_pr_commits',5);
COMMIT;
