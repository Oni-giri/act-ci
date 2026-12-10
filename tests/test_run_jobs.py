"""Level 1 tests for ACT-26: run only a chosen job, and show such runs as partial."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci.admin_auth import CSRF_HEADER
from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.db import Database
from act_ci.models import TriggerRunRequest, ValidationApiError
from act_ci.runner import RunnerWorker
from act_ci.service import validate_job_id
from act_ci.admin_views import filter_attention_runs
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture


def _settings(tmp_path: Path, **overrides) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        docker_binary="nonexistent-docker-cli",  # these tests use a fake act, never Docker
        master_key_env="run-jobs-test-master-key-minimum-32-bytes",
        csrf_secret_env="run-jobs-test-csrf-secret-minimum-32-bytes",
    )
    return dataclasses.replace(base, **overrides)


def _app_with_repo(tmp_path: Path, **overrides):
    app = create_app(_settings(tmp_path, **overrides))
    svc = app.state.service
    svc.create_repo_admin(
        name="repo-a",
        git_url="https://github.com/example/repo-a.git",
        credential_type="none",
    )
    _, op_token = svc.create_token(name="agent-op", role="operator")
    _, viewer_token = svc.create_token(name="agent-view", role="viewer")
    return app, op_token, viewer_token


_SAME_SITE = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}


def _admin(client: TestClient) -> dict[str, str]:
    """Headers of a change sent by the admin app: same site, with the session's CSRF token."""
    token = client.get("/admin/api/session").json()["csrf_token"]
    return {**_SAME_SITE, CSRF_HEADER: token}


@pytest.mark.parametrize("job", ["test", "_build", "unit-tests_2", "A" * 100])
def test_validate_job_id_accepts_github_job_ids(job: str) -> None:
    assert validate_job_id(job) == job


@pytest.mark.parametrize(
    "job",
    [
        "-x",
        "--privileged",
        "-j",
        "1abc",
        "a b",
        "a,b",
        "a;rm -rf /",
        "a\nb",
        " test",
        "test ",
        "a/b",
        "a=b",
        "A" * 101,
        "tést",
    ],
)
def test_validate_job_id_rejects_anything_that_could_become_an_option(job: str) -> None:
    with pytest.raises(ValidationApiError):
        validate_job_id(job)


def test_validate_job_id_treats_blank_as_no_job() -> None:
    assert validate_job_id(None) is None
    assert validate_job_id("") is None
    assert validate_job_id("   ") is None


def test_act_command_passes_job_with_dash_j(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    worker: RunnerWorker = app.state.worker
    kwargs = dict(
        default_image="catthehacker/ubuntu:act-22.04",
        event_name="push",
        workflow_arg=".github/workflows/ci.yml",
        workspace_dir=Path("/tmp/ws"),
        secret_file=Path("/tmp/secrets"),
    )
    full = worker.build_act_command(**kwargs)
    assert "-j" not in full
    partial = worker.build_act_command(**kwargs, job="unit")
    assert partial[-2:] == ["-j", "unit"]
    # Defence in depth: the runner checks the value again.
    with pytest.raises(ValidationApiError):
        worker.build_act_command(**kwargs, job="--privileged")


def test_api_trigger_with_job_is_stored_and_shown_as_partial(tmp_path: Path) -> None:
    app, op_token, _ = _app_with_repo(tmp_path)
    hdrs = {"Authorization": f"Bearer {op_token}"}
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/runs", headers=hdrs, json={"repo": "repo-a", "ref": "main", "job": "unit"}
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["job"] == "unit"
        assert body["partial"] is True
        assert app.state.service.db.get_run(body["id"])["job_filter"] == "unit"

        status = client.get(f"/api/v1/runs/{body['id']}", headers=hdrs).json()
        assert status["partial"] is True and status["job"] == "unit"
        listed = client.get("/api/v1/runs", headers=hdrs).json()
        assert listed[0]["partial"] is True
        logs = client.get(f"/api/v1/runs/{body['id']}/logs", headers=hdrs).json()
        assert logs["partial"] is True

        full = client.post("/api/v1/runs", headers=hdrs, json={"repo": "repo-a"}).json()
        assert full["partial"] is False and full["job"] is None


def test_api_rejects_unsafe_job_and_audits_it(tmp_path: Path) -> None:
    app, op_token, _ = _app_with_repo(tmp_path)
    hdrs = {"Authorization": f"Bearer {op_token}"}
    with TestClient(app) as client:
        for bad in ("--privileged", "-W/etc/passwd", "a b", "x" * 101):
            resp = client.post(
                "/api/v1/runs", headers=hdrs, json={"repo": "repo-a", "job": bad}
            )
            assert resp.status_code == 422, bad
    assert app.state.service.db.list_runs() == []
    results = [a["result"] for a in app.state.service.db.list_audit_logs()]
    assert any(r.startswith("invalid_request:job must be") for r in results)


def test_mcp_trigger_run_accepts_job(tmp_path: Path) -> None:
    app, op_token, _ = _app_with_repo(tmp_path)
    hdrs = {"Authorization": f"Bearer {op_token}"}
    with TestClient(app) as client:
        tools = client.post(
            "/mcp", headers=hdrs, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        ).json()["result"]["tools"]
        props = next(t for t in tools if t["name"] == "trigger_run")["inputSchema"]["properties"]
        assert "job" in props
        assert "partial" in props["job"]["description"]

        resp = client.post(
            "/mcp",
            headers=hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "trigger_run", "arguments": {"repo": "repo-a", "job": "lint"}},
            },
        )
        run = resp.json()["result"]["structuredContent"]
        assert run["job"] == "lint"
        assert run["partial"] is True

        bad = client.post(
            "/mcp",
            headers=hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "trigger_run", "arguments": {"repo": "repo-a", "job": "-x"}},
            },
        ).json()
        assert "error" in bad or bad["result"].get("isError")
    assert len(app.state.service.db.list_runs()) == 1


def test_admin_trigger_with_job_and_partial_fields(tmp_path: Path) -> None:
    app, op_token, _ = _app_with_repo(tmp_path)
    svc = app.state.service
    with TestClient(app) as client:
        body = {"repo": "repo-a", "ref": "main", "job": "e2e"}
        # CSRF is required, and a bearer token can't use the admin route.
        resp = client.post("/admin/api/runs", json=body, headers=_SAME_SITE)
        assert (resp.status_code, resp.json()["code"]) == (403, "csrf_invalid")
        resp = client.post(
            "/admin/api/runs",
            json=body,
            headers={**_admin(client), "Authorization": f"Bearer {op_token}"},
        )
        assert resp.status_code == 403
        # Unsafe job names are refused and never echoed.
        for bad in ("--privileged", "-W/etc/passwd", "a b"):
            resp = client.post(
                "/admin/api/runs", json={**body, "job": bad}, headers=_admin(client)
            )
            assert resp.status_code == 422, bad
            assert bad not in resp.text
        assert svc.db.list_runs() == []

        resp = client.post("/admin/api/runs", json=body, headers=_admin(client))
        assert resp.status_code == 200
        run_id = resp.json()["run"]["id"]
        assert resp.json()["run"]["job"] == "e2e" and resp.json()["run"]["partial"] is True
        assert svc.db.get_run(run_id)["job_filter"] == "e2e"

        # Run details shows the run as partial, and Re-run commit sends the same job back.
        detail = client.get(f"/admin/api/runs/{run_id}").json()["run"]
        assert detail["partial"] is True and detail["job"] == "e2e"
        listed = {r["id"]: r for r in client.get("/admin/api/runs").json()["runs"]}
        assert listed[run_id]["partial"] is True and listed[run_id]["job"] == "e2e"


def test_private_partial_run_hides_job_name_but_not_partial_from_viewers(tmp_path: Path) -> None:
    app, op_token, viewer_token = _app_with_repo(tmp_path)
    with TestClient(app) as client:
        run = client.post(
            "/api/v1/runs",
            headers={"Authorization": f"Bearer {op_token}"},
            json={"repo": "repo-a", "job": "secret-job", "private": True},
        ).json()
        seen = client.get(
            f"/api/v1/runs/{run['id']}", headers={"Authorization": f"Bearer {viewer_token}"}
        ).json()
        assert seen["partial"] is True
        assert seen["job"] is None


def test_partial_pass_does_not_clear_needs_you(tmp_path: Path) -> None:
    app, _, _ = _app_with_repo(tmp_path)
    svc = app.state.service
    failed = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="repo-a", ref="main"))
    svc.db.finish_run(failed.id, status="failed", exit_code=1)
    partial = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="repo-a", ref="main", job="lint")
    )
    svc.db.finish_run(partial.id, status="passed", exit_code=0)

    rows = svc.db.list_runs()
    assert [r["id"] for r in filter_attention_runs(rows)] == [failed.id]
    views = svc.list_runs(ADMIN_PRINCIPAL)
    assert [r.id for r in filter_attention_runs(views)] == [failed.id]

    full = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="repo-a", ref="main"))
    svc.db.finish_run(full.id, status="passed", exit_code=0)
    assert filter_attention_runs(svc.db.list_runs()) == []


def test_callback_says_the_run_was_partial(tmp_path: Path) -> None:
    app, _, _ = _app_with_repo(tmp_path)
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    partial = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="repo-a", job="unit")
    )
    full = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="repo-a"))
    assert worker._callback_result_details(partial.id) == {"partial": True, "job": "unit"}
    assert worker._callback_result_details(full.id) == {}


@pytest.mark.asyncio
async def test_runner_passes_job_to_act(tmp_path: Path) -> None:
    repo_dir = tmp_path / "fixture-repo"
    sha = init_local_git_fixture(repo_dir)
    args_log = tmp_path / "act-args.jsonl"
    stub_act = tmp_path / "stub_act.py"
    stub_act.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"open({str(args_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "print(json.dumps({'jobID':'unit','job':'Unit','stepID':'s1','step':'Run','stage':'Main',"
        "'executionResult':'success','msg':'ok'}), flush=True)\n",
        encoding="utf-8",
    )
    stub_act.chmod(os.stat(stub_act).st_mode | stat.S_IEXEC)
    app = create_app(_settings(tmp_path, act_binary=str(stub_act), enable_worker=True))
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    svc.create_repo_admin(name="local", git_url=str(repo_dir))

    await worker.start()
    try:
        run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local", ref=sha, job="unit"))
        for _ in range(100):
            if svc.get_run_status(ADMIN_PRINCIPAL, run.id).status not in ("queued", "running"):
                break
            await asyncio.sleep(0.05)
        final = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    finally:
        await worker.stop()
    assert final.status == "passed"
    assert final.partial is True
    calls = [json.loads(line) for line in args_log.read_text().splitlines()]
    act_calls = [c for c in calls if "-C" in c]
    assert len(act_calls) == 1
    assert act_calls[0][-2:] == ["-j", "unit"]


def test_migration_9_adds_job_filter_to_older_databases(tmp_path: Path) -> None:
    db_path = tmp_path / "act_ci.db"
    Database(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("ALTER TABLE runs DROP COLUMN job_filter")
    conn.execute("DELETE FROM schema_migrations WHERE version = 9")
    conn.commit()
    conn.close()

    db = Database(db_path)
    with db.connection() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(runs)").fetchall()}
        versions = {r["version"] for r in c.execute("SELECT version FROM schema_migrations")}
    assert "job_filter" in cols
    assert 9 in versions
