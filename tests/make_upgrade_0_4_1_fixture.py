"""Rebuild tests/upgrade_0_4_1.sql: a small database made by the real Act-CI 0.4.1 code.

The fixture is what an install of the last release holds, for tests/test_upgrade_from_0_4_1.py.
This script runs against the 0.4.1 source, never the current one:

    mkdir /tmp/act041 && git archive 4cf534f | tar -x -C /tmp/act041
    cd /tmp/act041 && env -u DOCKER_HOST PYTHONPATH=src python \
        <worktree>/tests/make_upgrade_0_4_1_fixture.py <worktree>/tests/upgrade_0_4_1.sql

It starts no server and no worker, and never talks to Docker: it calls the 0.4.1 service and
database code directly, in a temporary data folder.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

import act_ci
from act_ci import github_store, insights, schedules
from act_ci import service as service_module
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.models import TriggerRunRequest
from act_ci.security import hash_api_token
from act_ci.ui_routes import ADMIN_PRINCIPAL

# The script's folder (tests/) is first on sys.path, so this is tests/upgrade_0_4_1_values.py.
from upgrade_0_4_1_values import (  # noqa: E402
    BRANCH_SECRET,
    DEPLOY_SECRET,
    GH_READ_TOKEN,
    GH_STATUS_TOKEN,
    GIT_CREDENTIAL,
    MASTER_KEY,
    OPERATOR_TOKEN,
    REPO_CREDENTIAL,
    REVOKED_TOKEN,
    VIEWER_TOKEN,
    WEBHOOK_SECRET,
)

FAILED_LOG = (
    f"Deploying with key {DEPLOY_SECRET}\n"
    "============================= test session starts ==============================\n"
    "collected 3 items\n\n"
    "tests/test_api.py .F.                                                    [100%]\n\n"
    "=================================== FAILURES ===================================\n"
    "_________________________________ test_login __________________________________\n\n"
    "    def test_login():\n"
    ">       assert login('admin') == 200\n"
    "E       assert 500 == 200\n\n"
    "tests/test_api.py:12: AssertionError\n"
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_api.py::test_login - assert 500 == 200\n"
    "========================= 1 failed, 2 passed in 0.12s =========================\n"
)


def _settings(data_dir: Path) -> Settings:
    return Settings(
        data_dir=data_dir,
        host="127.0.0.1",
        port=8080,
        docker_host="unix:///nonexistent/docker.sock",
        act_binary="act",
        git_binary="git",
        docker_binary="docker",
        master_key_env=MASTER_KEY,
        csrf_secret_env=None,
        allow_local_repos=False,
        prune_interval_seconds=0,
        prune_until="168h",
        enable_worker=False,
        artifacts_max_mb=100,
    )


def _fixed_tokens():
    values = iter([OPERATOR_TOKEN, VIEWER_TOKEN, REVOKED_TOKEN])

    def generate() -> tuple[str, str, str]:
        raw = next(values)
        return raw, hash_api_token(raw), raw[:12]

    return generate


def seed(data_dir: Path) -> Path:
    service_module.generate_api_token = _fixed_tokens()
    app = create_app(_settings(data_dir))
    svc = app.state.service
    db = svc.db
    box = svc.secret_box

    # ---- Git connection, repositories, limits, schedules ----
    svc.set_global_git_credential_admin(credential_type="token", credential_value=GIT_CREDENTIAL)
    web = svc.create_repo_admin(
        name="webapp",
        git_url="https://github.com/example/webapp.git",
        timeout_seconds=1200,
        secrets_dict={"DEPLOY_KEY": DEPLOY_SECRET, "API_TOKEN": BRANCH_SECRET},
        default_branch_secret_keys=["API_TOKEN"],
        reuse_max_age_hours=12,
    )
    lib = svc.create_repo_admin(
        name="private-lib",
        git_url="https://github.com/example/private-lib.git",
        credential_type="token",
        credential_value=REPO_CREDENTIAL,
    )
    svc.set_repo_branch_rules_admin(web["id"], cancel_outdated_branches=True, default_branch="main")
    svc.set_repo_queue_limits_admin(web["id"], max_active_runs=2, queue_priority=5)
    db.set_repo_resource_limits(web["id"], default_ram_mb=2048, default_cpus=1.5)
    db.set_workflow_resource_limit(web["id"], ".github/workflows/e2e.yml", ram_mb=4096, cpus=2.0)
    svc.set_job_allowed_networks_admin(web["id"], "10.20.0.0/16")
    svc.set_runner_build_admin(lib["id"], "fallback")
    nightly = schedules.create_schedule_admin(
        svc, web["id"], cron="0 3 * * *", ref="main", workflow=".github/workflows/ci.yml"
    )
    schedules.create_schedule_admin(svc, lib["id"], cron="30 * * * *", ref="main", enabled=False)

    # ---- Tokens ----
    operator, _ = svc.create_token(name="ci-bot", role="operator")
    viewer, _ = svc.create_token(name="dashboard", role="viewer")
    revoked, _ = svc.create_token(name="old-laptop", role="operator")
    svc.revoke_token(revoked["id"])
    svc.set_token_queue_limits_admin(operator["id"], max_active_runs=3, queue_priority=-2)

    # ---- Runs in every status ----
    def trigger(repo: str, ref: str = "main", **kw) -> str:
        return svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo, ref=ref, **kw)).id

    def step(run_id: str, job: str, sid: str, name: str, status: str, text: str, code=None):
        db.upsert_step_log(run_id, job_id=job, job_name=job.title(), step_id=sid, step_name=name,
                           status="running", append_text=text)
        db.upsert_step_log(run_id, job_id=job, job_name=job.title(), step_id=sid, step_name=name,
                           status=status, exit_code=code)

    def start(run_id: str, sha: str) -> None:
        db.set_run_commit_sha(run_id, sha)
        with db.connection(write=True) as conn:
            conn.execute(
                "UPDATE runs SET status = 'running', started_at = created_at WHERE id = ?", (run_id,)
            )

    def metrics(run_id: str, peak_mb: int, oom: bool = False) -> None:
        db.upsert_run_resources(
            run_id, slot_id="docker-0", queue_seconds=1.5, run_seconds=42.0,
            peak_ram_bytes=peak_mb * 2**20, peak_cpu_percent=87.5, cpu_seconds=30.2,
            sample_count=21, oom_killed=oom, requested_ram_mb=2048, requested_cpus=1.5,
            ram_limit_source="repo", cpu_limit_source="repo",
        )
        db.record_sampled_peaks(run_id, sampled_peak_ram_bytes=peak_mb * 2**20, containers=[
            {"container_id": f"c-{run_id[-6:]}", "name": "act-CI-test", "image": "node:20",
             "peak_ram_bytes": peak_mb * 2**20, "peak_cpu_percent": 87.5},
        ])

    passed = trigger("webapp")
    start(passed, "a" * 40)
    step(passed, "build", "1", "Checkout", "passed", "Cloning webapp\n")
    step(passed, "build", "2", "Run tests", "passed", "3 passed in 0.10s\n", 0)
    metrics(passed, 512)
    db.finish_run(passed, status="passed", exit_code=0)

    failed = trigger("webapp", ref="feature/login")
    start(failed, "b" * 40)
    step(failed, "build", "1", "Checkout", "passed", "Cloning webapp\n")
    step(failed, "test", "2", "Run tests", "failed", FAILED_LOG, 1)
    metrics(failed, 1900, oom=True)
    db.finish_run(failed, status="failed", exit_code=1, error_message="Job 'test' failed")
    with db.connection(write=True) as conn:
        conn.executemany(
            "INSERT INTO run_artifacts (run_id, artifact_name, path, size_bytes, stored_name, "
            "created_at) VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
            [(failed, "test-report", "junit.xml", 120, "0"),
             (failed, "screenshots", "login.png", 2048, "1")],
        )
        conn.execute(
            "INSERT INTO run_artifact_sets (run_id, total_bytes, file_count, truncated, note, "
            "kept_at) VALUES (?, 2168, 2, 0, '', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
            (failed,),
        )

    rerun = trigger("webapp", ref="b" * 40, job="test")
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (failed, rerun))
    start(rerun, "b" * 40)
    step(rerun, "test", "2", "Run tests", "passed", "3 passed\n", 0)
    db.finish_run(rerun, status="passed", exit_code=0)

    cancelled = trigger("private-lib", private=True)
    start(cancelled, "c" * 40)
    step(cancelled, "build", "1", "Compile", "cancelled", "Compiling...\n")
    db.request_cancel_run(cancelled)
    db.finish_run(cancelled, status="cancelled", error_message="Cancelled by admin")

    timed_out = trigger("private-lib")
    start(timed_out, "d" * 40)
    step(timed_out, "build", "1", "Long build", "failed", "still building...\n", 124)
    db.finish_run(timed_out, status="timed_out", error_message="Run timed out after 1800s")

    scheduled = trigger("webapp")
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET schedule_id = ?, triggered_by = ? WHERE id = ?",
                     (nightly["id"], f"schedule:{nightly['id']}", scheduled))
        conn.execute("UPDATE run_schedules SET last_run_id = ?, last_run_at = "
                     "strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), last_result = 'started' WHERE id = ?",
                     (scheduled, nightly["id"]))
    start(scheduled, "e" * 40)
    step(scheduled, "build", "1", "Run tests", "running", f"token={BRANCH_SECRET}\nrunning\n")

    trigger("webapp", ref="feature/queued")  # stays queued

    # ---- API use with the old tokens (audit entries, last used) ----
    client = TestClient(app)
    bearer = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
    assert client.get("/api/v1/repos", headers=bearer).status_code == 200
    assert client.get(f"/api/v1/runs/{passed}", headers=bearer).status_code == 200
    resp = client.post("/api/v1/runs", headers=bearer, json={"repo": "webapp", "ref": "api-ref"})
    assert resp.status_code in (200, 201, 202), resp.text
    token_run = resp.json()["id"]
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET status = 'failed', started_at = created_at, finished_at = "
                     "created_at, exit_code = 2 WHERE id = ?", (token_run,))
    assert client.get("/api/v1/repos", headers={"Authorization": f"Bearer {VIEWER_TOKEN}"}
                      ).status_code == 200
    assert client.get("/api/v1/repos", headers={"Authorization": f"Bearer {REVOKED_TOKEN}"}
                      ).status_code == 401

    # ---- GitHub ----
    github_store.update_settings(
        db,
        encrypted_read_token=box.encrypt_str(GH_READ_TOKEN),
        encrypted_status_token=box.encrypt_str(GH_STATUS_TOKEN),
        webhook_enabled=1,
        encrypted_webhook_secret=box.encrypt_str(WEBHOOK_SECRET),
        public_base_url="https://ci.example.org",
    )
    github_store.set_repo_settings(db, web["id"], pr_auto_run=True, post_statuses=True)
    pr_run = trigger("webapp", ref="f" * 40)
    start(pr_run, "f" * 40)
    db.finish_run(pr_run, status="passed", exit_code=0)
    common = {"repo_id": web["id"], "base_ref": "main", "source": "webhook"}
    with db.connection(write=True) as conn:
        github_store.insert_pr_commit(conn, pr_number=7, head_sha="f" * 40, head_ref="feature/x",
                                      head_repo="example/webapp", is_fork=False, state="started",
                                      run_id=pr_run, **common)
        github_store.insert_pr_commit(conn, pr_number=8, head_sha="1" * 40, head_ref="patch-1",
                                      head_repo="stranger/webapp", is_fork=True,
                                      state="awaiting_approval", **common)
        github_store.insert_pr_commit(conn, pr_number=9, head_sha="2" * 40, head_ref="patch-2",
                                      head_repo="friend/webapp", is_fork=True, state="approved",
                                      **common)
        conn.execute("UPDATE github_pr_commits SET approved_by = 'admin', approved_at = updated_at "
                     "WHERE pr_number = 9")
        github_store.insert_pr_commit(conn, pr_number=7, head_sha="3" * 40, head_ref="feature/x",
                                      head_repo="example/webapp", is_fork=False,
                                      state="superseded", **common)
        github_store.insert_pr_commit(conn, pr_number=5, head_sha="4" * 40, head_ref="old",
                                      head_repo="example/webapp", is_fork=False, state="closed",
                                      **common)
    pr_row = db.get_run(pr_run)
    github_store.upsert_commit_status(db, pr_run, repo_id=web["id"], commit_sha="f" * 40,
                                      context="act-ci/webapp", run_created_at=pr_row["created_at"],
                                      posted_state="success", done=1, attempts=1)
    github_store.record_delivery(db, "delivery-0001")

    # ---- Impact ----
    insights.save_impact_settings(db, rate_per_minute=0.008, repo_ids=[web["id"]])

    assert act_ci.__version__ == "0.4.1", act_ci.__version__
    return Path(db.db_path)


def main(out: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = seed(Path(tmp) / "data")
        conn = sqlite3.connect(str(db_path))
        try:
            versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations")]
            assert max(versions) == 22, versions
            lines = list(conn.iterdump())
        finally:
            conn.close()
    header = (
        "-- An Act-CI 0.4.1 (4cf534f, schema version 22) database with realistic data.\n"
        "-- Made by tests/make_upgrade_0_4_1_fixture.py; don't edit by hand.\n"
    )
    out.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
