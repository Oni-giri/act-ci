"""Level 1 tests for how the ACT-35 to ACT-41 features work together.

Failed test summaries reading kept artifacts, waiting for reruns, trust rules across reruns,
schedules, runner image builds and artifacts, backups of the new tables, drain mode, and
removing a repository.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from act_ci import artifact_reports, run_wait
from act_ci import runner as runner_module
from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.models import TriggerRunRequest
from act_ci.schedules import ScheduleRunner, create_schedule_admin
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.test_dep_cache import MAIN
from tests.test_rerun_failed import _app as _gh_app
from tests.test_rerun_failed import _fail, _finished_run, _pr_run, _token

MASTER_KEY = "interactions-test-master-key-minimum-32-bytes"

JUNIT_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuite name="pytest" failures="1" tests="2">
  <testcase classname="tests.test_calc" name="test_add" file="tests/test_calc.py" line="3">
    <failure message="assert 3 == 4">assert add(1, 2) == 4</failure>
  </testcase>
  <testcase classname="tests.test_calc" name="test_sub"/>
</testsuite>
"""

PLAYWRIGHT_REPORT = {
    "config": {},
    "suites": [
        {
            "title": "home.spec.ts",
            "file": "home.spec.ts",
            "specs": [
                {
                    "title": "shows the title",
                    "file": "home.spec.ts",
                    "line": 7,
                    "tests": [
                        {
                            "projectName": "chromium",
                            "status": "unexpected",
                            "results": [
                                {"status": "failed", "error": {"message": "Expected Home"}}
                            ],
                        }
                    ],
                }
            ],
        }
    ],
    "errors": [],
}


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        docker_binary="nonexistent-docker-cli",  # these tests never use Docker
        master_key_env=MASTER_KEY,
        csrf_secret_env="interactions-test-csrf-secret-minimum-32-bytes",
        artifacts_max_mb=50,
        artifacts_run_max_mb=20,
        artifacts_days=7,
    )
    return dataclasses.replace(base, **overrides)


def _app(tmp_path: Path, *, secrets: dict[str, str] | None = None, **overrides: Any) -> FastAPI:
    app = create_app(_settings(tmp_path, **overrides))
    app.state.service.create_repo_admin(
        name="app",
        git_url="https://github.com/example/app.git",
        credential_type="none",
        secrets_dict=secrets or {},
    )
    return app


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _failed_run(app: FastAPI, *, log: str = "make test\nexit status 1\n", private: bool = False) -> str:
    """A finished failed run with one failed step whose log has no test output."""
    svc = app.state.service
    row = svc.db.get_repo_by_name("app")
    run_id = svc.db.create_run(
        repo_id=row["id"], repo_name="app", requested_ref="main", workflow_path=None,
        event_name=None, is_private=private, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]
    svc.db.upsert_step_log(
        run_id, job_id="test", job_name="Test", step_id="1", step_name="Run tests",
        status="failed", exit_code=1, append_text=log,
    )
    svc.db.finish_run(run_id, status="failed", exit_code=1, error_message="Workflow failed")
    return run_id


def _keep(app: FastAPI, run_id: str, tmp_path: Path, files: dict[str, bytes]) -> None:
    """Keep artifacts as act v0.2.98 stores them: <run>/<artifact>/<path>."""
    src = tmp_path / f"act-artifacts-{run_id}"
    for rel, data in files.items():
        _write(src / "1" / rel, data)
    result = app.state.service.artifact_store().collect(run_id, src)
    assert result.files == len(files), result.summary()


_TOKENS = iter(range(1_000_000))


def _bearer(app: FastAPI, role: str = "operator") -> dict[str, str]:
    _, token = app.state.service.create_token(name=f"{role}-{next(_TOKENS)}", role=role)
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# ACT-35 + ACT-36: the failed tests summary reads kept report artifacts
# ---------------------------------------------------------------------------


def test_failed_tests_come_from_kept_junit_and_playwright_artifacts(tmp_path: Path) -> None:
    app = _app(tmp_path)
    run_id = _failed_run(app)
    _keep(
        app,
        run_id,
        tmp_path,
        {
            # upload-artifact v3: one file per uploaded file
            "junit/results/junit.xml": JUNIT_XML,
            "screens/home.png": b"\x89PNG not a report",
            # upload-artifact v4: one zip per artifact
            "playwright-report/playwright-report.zip": _zip(
                {"results.json": json.dumps(PLAYWRIGHT_REPORT).encode(), "index.html": b"<html>"}
            ),
        },
    )
    view = app.state.service.get_run_failures(ADMIN_PRINCIPAL, run_id)

    by_name = {t.name: t for t in view.failed_tests}
    assert len(by_name) == 2 and "tests.test_calc.test_add" in by_name
    junit = by_name["tests.test_calc.test_add"]
    assert junit.artifact == "junit/results/junit.xml"
    assert junit.file == "tests/test_calc.py" and junit.line == 3
    assert "assert 3 == 4" in junit.error
    pw = next(t for t in view.failed_tests if t is not junit)
    assert pw.artifact == "playwright-report/playwright-report.zip!/results.json"
    assert "Expected Home" in pw.error
    assert view.failed_tests_total == 2
    assert {"junit", "playwright-json"} <= set(view.formats)
    # The failed step still gets its excerpt, since its log had no tests.
    assert view.failed_steps[0].excerpt and "exit status 1" in view.failed_steps[0].excerpt


def test_a_test_in_both_the_log_and_an_artifact_is_counted_once(tmp_path: Path) -> None:
    app = _app(tmp_path)
    run_id = _failed_run(app, log="cat junit.xml\n" + JUNIT_XML.decode())
    _keep(app, run_id, tmp_path, {"junit/junit.xml": JUNIT_XML})
    view = app.state.service.get_run_failures(ADMIN_PRINCIPAL, run_id)
    assert [t.name for t in view.failed_tests] == ["tests.test_calc.test_add"]
    assert view.failed_tests[0].artifact is None  # found in the log first
    assert view.failed_tests_total == 1


def test_kept_reports_are_masked_with_the_runs_secrets(tmp_path: Path) -> None:
    secret = "sk_live_ArtifactReportSecret_4242"
    app = _app(tmp_path, secrets={"STRIPE": secret})
    run_id = _failed_run(app)
    xml = (
        f'<testsuite><testcase classname="t" name="test_{secret}">'
        f'<failure message="bad key {secret}">{secret}</failure></testcase></testsuite>'
    ).encode()
    _keep(app, run_id, tmp_path, {f"rep-{secret}/junit.xml": xml})
    headers = _bearer(app)
    with TestClient(app) as client:
        api = client.get(f"/api/v1/runs/{run_id}/failures", headers=headers)
        # The run page's failures card and artifacts list.
        report = client.get(f"/admin/api/runs/{run_id}/report")
    assert api.status_code == 200 and report.status_code == 200
    assert "ArtifactReportSecret" not in api.text
    assert "ArtifactReportSecret" not in report.text
    tests = api.json()["failed_tests"]
    assert tests and tests[0]["artifact"].startswith("rep-***")
    assert "artifact rep-***/junit.xml" in report.json()["failures_text"]
    assert [f["artifact"] for f in report.json()["artifacts"]["files"]] == ["rep-***"]


def test_bad_missing_and_oversized_artifacts_never_break_the_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path)
    run_id = _failed_run(app)
    big = b"<testsuite>" + b" " * 2048 + b"</testsuite>"
    _keep(
        app,
        run_id,
        tmp_path,
        {
            "a/broken.zip": b"PK\x03\x04 not really a zip",
            "b/bad.xml": b"<testsuite><testcase",  # cut off
            "c/dtd.xml": b'<!DOCTYPE x [<!ENTITY a "b">]><testsuite/>',
            "d/huge.xml": big,
            "e/gone.xml": JUNIT_XML,
            "f/zipped.zip": _zip({"huge.xml": big, "ok.xml": JUNIT_XML}),
        },
    )
    store = app.state.service.artifact_store()
    gone = next(f for f in store.list_files(run_id) if f.artifact == "e")
    (store.root / run_id / gone.stored_name).unlink()  # e.g. after a restore
    monkeypatch.setattr(artifact_reports, "MAX_REPORT_BYTES", 1024)

    view = app.state.service.get_run_failures(ADMIN_PRINCIPAL, run_id)

    assert [t.artifact for t in view.failed_tests] == ["f/zipped.zip!/ok.xml"]
    assert view.failed_steps and view.failed_steps[0].excerpt

    def explode(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the artifact store is broken")

    monkeypatch.setattr(store, "list_files", explode)
    # A finished run's summary is cached; build it again to read the broken store.
    app.state.service.failures_cache().forget(run_id)
    view = app.state.service.get_run_failures(ADMIN_PRINCIPAL, run_id)
    assert view.failed_tests == [] and view.failed_steps[0].excerpt


def test_report_limits_per_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(tmp_path)
    run_id = _failed_run(app)
    files = {}
    for i in range(5):
        files[f"r{i}/junit.xml"] = JUNIT_XML.replace(b"test_add", f"test_add_{i}".encode())
    _keep(app, run_id, tmp_path, files)
    monkeypatch.setattr(artifact_reports, "MAX_REPORTS", 3)
    view = app.state.service.get_run_failures(ADMIN_PRINCIPAL, run_id)
    assert len(view.failed_tests) == 3


def test_artifacts_are_not_read_for_runs_without_failed_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path)
    svc = app.state.service
    run_id = _failed_run(app)
    with svc.db.connection(write=True) as conn:
        conn.execute("UPDATE run_steps SET status = 'passed' WHERE run_id = ?", (run_id,))
    _keep(app, run_id, tmp_path, {"junit/junit.xml": JUNIT_XML})
    opened: list[Any] = []
    real_open = svc.artifact_store().open_file
    monkeypatch.setattr(
        svc.artifact_store(), "open_file", lambda kept: opened.append(kept) or real_open(kept)
    )
    view = svc.get_run_failures(ADMIN_PRINCIPAL, run_id)
    assert view.failed_tests == [] and opened == []


def test_viewers_still_cannot_read_private_run_failures_from_artifacts(tmp_path: Path) -> None:
    app = _app(tmp_path)
    run_id = _failed_run(app, private=True)
    _keep(app, run_id, tmp_path, {"junit/junit.xml": JUNIT_XML})
    with TestClient(app) as client:
        resp = client.get(f"/api/v1/runs/{run_id}/failures", headers=_bearer(app, "viewer"))
    assert resp.status_code == 403
    assert "test_add" not in resp.text


# ---------------------------------------------------------------------------
# ACT-37 + ACT-38: waiting for reruns and replaced runs
# ---------------------------------------------------------------------------

def _replace_group(app: FastAPI, group: str) -> dict[str, Any]:
    """Queue a run that replaces the group's older runs straight through the database, the
    way the GitHub integration replaces a pull request's older runs (ACT-2)."""
    repo = app.state.db.get_repo_by_name("app")
    row, replaced = app.state.db.create_run_and_cancel_outdated(
        repo_id=repo["id"], repo_name="app", requested_ref=MAIN, workflow_path=None,
        event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="test", run_group=group,
        cancel_outdated=True,
    )
    return {"row": row, "replaced": [r["id"] for r in replaced]}


async def test_a_waiter_on_a_rerun_wakes_when_a_newer_run_replaces_it(tmp_path: Path) -> None:
    app = _gh_app(tmp_path)
    svc = app.state.service
    svc.run_waiters.recheck_seconds = 60.0  # only a wake-up can end the wait in time
    original = _finished_run(app, jobs={"test": "failed"}, group="team-a")
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs[0]
    assert rerun.group == "team-a"

    waiter = asyncio.create_task(svc.wait_for_run(ADMIN_PRINCIPAL, rerun.id, 30))
    await asyncio.sleep(0.05)
    assert svc.run_waiters.waiting == 1
    replaced = _replace_group(app, "team-a")
    assert replaced["replaced"] == [rerun.id]
    result = await asyncio.wait_for(waiter, 3)

    assert result.wait_ended == "finished" and result.status == "cancelled"
    assert result.waited_seconds < 3
    assert result.partial and result.job == "test" and result.rerun_of_run_id == original


async def test_a_waiter_wakes_on_a_cancel_made_in_the_database(tmp_path: Path) -> None:
    app = _gh_app(tmp_path)
    svc = app.state.service
    svc.run_waiters.recheck_seconds = 60.0
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
    waiter = asyncio.create_task(svc.wait_for_run(ADMIN_PRINCIPAL, run.id, 30))
    await asyncio.sleep(0.05)
    app.state.db.request_cancel_run(run.id)
    result = await asyncio.wait_for(waiter, 3)
    assert result.wait_ended == "finished" and result.status == "cancelled"


async def test_wait_results_explain_partial_runs_and_point_to_reruns(tmp_path: Path) -> None:
    app = _gh_app(tmp_path)
    svc, db = app.state.service, app.state.db
    original = _finished_run(app, jobs={"build": "passed", "test": "failed", "lint": "failed"})
    reruns = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs
    assert [r.job for r in reruns] == ["test", "lint"]

    first = await svc.wait_for_run(ADMIN_PRINCIPAL, original, 0)
    assert first.finished and not first.partial
    assert [j.job_id for j in first.failed_jobs or []] == ["test", "lint"]
    assert [(r.run_id, r.job) for r in first.reruns or []] == [(r.id, r.job) for r in reruns]
    assert first.hint == run_wait.RERUNS_HINT

    db.upsert_step_log(
        reruns[0].id, job_id="test", job_name="Job test", step_id="1", step_name="Step 1",
        status="passed", exit_code=0, append_text="ok\n",
    )
    db.finish_run(reruns[0].id, status="passed", exit_code=0)
    again = await svc.wait_for_run(ADMIN_PRINCIPAL, reruns[0].id, 0)
    assert again.conclusion == "passed" and again.partial and again.job == "test"
    assert again.rerun_of_run_id == original
    assert again.partial_reason and original in again.partial_reason
    assert again.hint == run_wait.PARTIAL_HINT
    assert again.failed_jobs == []

    # Over MCP, the same fields come back.
    _, raw = _token(app, "waiter")
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "wait_for_run", "arguments": {"run_id": original, "timeout_seconds": 0}},
            },
            headers={"Authorization": f"Bearer {raw}"},
        )
    body = json.dumps(resp.json())
    assert reruns[1].id in body and "reruns" in body


async def test_viewers_get_no_rerun_links_for_private_runs(tmp_path: Path) -> None:
    app = _gh_app(tmp_path)
    svc = app.state.service
    original = _finished_run(app, jobs={"secret-job": "failed"}, private=True)
    svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original)
    viewer, _ = _token(app, "viewer", role="viewer")
    result = await svc.wait_for_run(viewer, original, 0)
    assert result.failed_jobs is None and result.reruns is None
    assert "secret-job" not in result.model_dump_json()


# ---------------------------------------------------------------------------
# ACT-37 + ACT-39 + ACT-41 + ACT-36: reruns of scheduled runs, runner builds, artifacts, trust
# ---------------------------------------------------------------------------


def test_a_rerun_of_a_scheduled_run_is_not_the_schedules_run(tmp_path: Path) -> None:
    app = _gh_app(tmp_path)
    svc, db = app.state.service, app.state.db
    repo = db.get_repo_by_name("app")
    t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
    sched = create_schedule_admin(svc, repo["id"], cron="0 3 * * *", ref="main", now=t0)
    runner = ScheduleRunner(svc)
    fired = runner.tick(datetime(2026, 3, 3, 3, 0, 5, tzinfo=timezone.utc))
    assert [f["result"] for f in fired] == ["started"]
    scheduled = fired[0]["run_id"]
    _fail(app, scheduled)

    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, scheduled).runs[0]
    assert rerun.schedule_id is None and rerun.rerun_of_run_id == scheduled
    assert svc.get_run_status(ADMIN_PRINCIPAL, scheduled).schedule_id == sched["id"]
    # The rerun doesn't make the schedule skip its next time.
    nxt = runner.tick(datetime(2026, 3, 4, 3, 0, 5, tzinfo=timezone.utc))
    assert [f["result"] for f in nxt] == ["started"]


async def _run_through_runner(
    app: FastAPI,
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    workspace_files: dict[str, str] | None = None,
    artifact_files: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    """Run ``run_id`` through the real runner with Git, the sidecar and act faked. act
    'uploads' ``artifact_files`` into its artifact folder, as act's artifact server would."""
    worker = app.state.worker
    seen: dict[str, Any] = {}

    async def fake_apply(docker_host: str, networks: list[str], **kwargs: Any) -> bool:
        return True

    async def fake_clone(**kwargs: Any) -> str:
        kwargs["slot_state"].remote_refs = f"{MAIN}\tHEAD\n{MAIN}\trefs/heads/main\n"
        ws = kwargs["workspace_dir"]
        ws.joinpath(".git/info").mkdir(parents=True, exist_ok=True)
        for rel, text in (workspace_files or {}).items():
            _write(ws / rel, text.encode())
        return MAIN

    async def fake_act(**kwargs: Any) -> int:
        seen["image"] = kwargs["repo_row"]["default_image"]
        for rel, data in (artifact_files or {}).items():
            _write(kwargs["run_tmp_dir"] / "artifacts" / "1" / rel, data)
        return 0

    monkeypatch.setattr(runner_module, "apply_allowed_networks", fake_apply)
    monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    claimed = worker.db.claim_next_run(
        healthy_slots=["slot-0"], ram_budget_mb=None, cpu_budget=None,
        default_run_ram_mb=1024, default_run_cpus=1.0, max_skip_wait_seconds=900,
    )
    assert claimed is not None and claimed["id"] == run_id
    try:
        await worker.execute_claimed_run(claimed)
    finally:
        await asyncio.to_thread(worker._close_cache_servers)
    seen["row"] = worker.db.get_run(run_id)
    seen["steps"] = {s["step_id"]: s for s in worker.db.list_run_steps(run_id)}
    return seen


def _fork_rerun(app: FastAPI) -> tuple[str, str]:
    """A failed fork pull request run, and a rerun of it made straight in the database
    (the API refuses to rerun fork runs; the runner must still treat one as untrusted)."""
    db = app.state.db
    fork_run = _pr_run(app, fork=True)
    _fail(app, fork_run["id"])
    rerun, _ = db.create_run_and_cancel_outdated(
        repo_id=fork_run["repo_id"], repo_name="app", requested_ref=MAIN, workflow_path=None,
        event_name="pull_request", is_private=False, has_overlay=False,
        has_replacement_workflow=False, encrypted_payload="", callback_url=None,
        triggered_by="t", job_filter="test",
        in_transaction=lambda conn, row: conn.execute(
            "UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (fork_run["id"], row["id"])
        ),
    )
    return fork_run["id"], rerun["id"]


DOCKERFILE = {".act-ci/runner.Dockerfile": "FROM example.invalid/base:1\n"}


async def test_a_fork_rerun_never_builds_the_runner_image_or_keeps_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _gh_app(tmp_path, artifacts_max_mb=10)
    db = app.state.db
    repo = db.get_repo_by_name("app")
    app.state.service.set_runner_build_admin(repo["id"], "fail")
    fork_run, rerun = _fork_rerun(app)
    with pytest.raises(Exception, match="Fork pull request runs can't be rerun"):
        app.state.service.rerun_failed_jobs(ADMIN_PRINCIPAL, fork_run)

    seen = await _run_through_runner(
        app, rerun, monkeypatch, workspace_files=DOCKERFILE,
        artifact_files={"report/junit.xml": JUNIT_XML},
    )

    assert seen["row"]["status"] == "passed"
    assert seen["image"] == repo["default_image"]
    build = seen["steps"]["runner-image"]
    assert build["status"] == "skipped" and "Fork pull request runs don't build" in build["log_text"]
    assert app.state.service.artifact_store().list_files(rerun) == []
    kept = seen["steps"]["artifacts"]
    assert kept["status"] == "skipped" and "don't keep artifacts" in kept["log_text"]
    assert not (app.state.settings.artifacts_dir / rerun).exists()


async def test_a_trusted_rerun_builds_like_the_original_and_keeps_its_own_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _gh_app(tmp_path, artifacts_max_mb=10)
    svc, db = app.state.service, app.state.db
    repo = db.get_repo_by_name("app")
    svc.set_runner_build_admin(repo["id"], "fallback")
    pr_run = _pr_run(app, fork=False)
    _fail(app, pr_run["id"])
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, pr_run["id"]).runs[0]

    seen = await _run_through_runner(
        app, rerun.id, monkeypatch, workspace_files=DOCKERFILE,
        artifact_files={"report/junit.xml": JUNIT_XML},
    )

    # Trusted: the build is tried (no Docker here, so it falls back to the default image).
    build = seen["steps"]["runner-image"]
    assert "Building the runner image" in build["log_text"]
    assert "Fork pull request" not in build["log_text"]
    assert seen["image"] == repo["default_image"]
    # The partial run keeps its own artifacts; the original has none.
    files = svc.artifact_store().list_files(rerun.id)
    assert [(f.artifact, f.path) for f in files] == [("report", "junit.xml")]
    assert svc.artifact_store().list_files(pr_run["id"]) == []
    listing = svc.list_run_artifacts(ADMIN_PRINCIPAL, rerun.id)
    assert listing.files[0].download_url.endswith(f"/runs/{rerun.id}/artifacts/{files[0].id}")


# ---------------------------------------------------------------------------
# ACT-40 + ACT-36/ACT-39/ACT-41: backups have the new tables but no artifact files
# ---------------------------------------------------------------------------


def _backup_app(data_dir: Path) -> FastAPI:
    from tests.test_backup_restore import _settings as backup_settings

    app = create_app(dataclasses.replace(backup_settings(data_dir), artifacts_max_mb=10))
    app.state.service.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    return app


def _populate(app: FastAPI, tmp_path: Path) -> dict[str, Any]:
    svc, db = app.state.service, app.state.db
    repo = db.get_repo_by_name("app")
    svc.set_runner_build_admin(repo["id"], "fallback")
    sched = create_schedule_admin(
        svc, repo["id"], cron="0 3 * * *", ref="main",
        now=datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc),
    )
    run_id = _failed_run(app)
    db.set_run_commit_sha(run_id, MAIN)
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET schedule_id = ? WHERE id = ?", (sched["id"], run_id))
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, run_id).runs[0]
    _keep(app, run_id, tmp_path, {"junit/junit.xml": JUNIT_XML, "logs/out.txt": b"hello"})
    return {"run_id": run_id, "rerun": rerun.id, "schedule": sched["id"]}


def _close_app(app: FastAPI) -> None:
    import gc

    lock = getattr(app.state, "data_dir_lock", None)
    if lock is not None:
        lock.close()
    gc.collect()


def test_backup_has_the_new_tables_and_no_artifact_files_and_restore_drops_missing_ones(
    tmp_path: Path,
) -> None:
    import tarfile

    from act_ci import backup

    source = tmp_path / "source"
    app = _backup_app(source)
    ids = _populate(app, tmp_path)
    _close_app(app)
    del app

    archive, _ = backup.write_backup_file(source, tmp_path / "backups", env_key=MASTER_KEY)
    with tarfile.open(archive, "r:gz") as tar:
        names = sorted(tar.getnames())
    assert names == ["act_ci.db", "manifest.json"]  # no artifact files, ever

    target = tmp_path / "restored"
    target.mkdir()
    result = backup.restore_backup(archive, target, env_key=MASTER_KEY)
    assert result["artifact_files_dropped"] == 2

    restored = _backup_app_existing(target)
    svc, db = restored.state.service, restored.state.db
    # The new tables and columns came along.
    assert [s["id"] for s in _schedule_rows(restored)] == [ids["schedule"]]
    assert db.get_run(ids["run_id"])["schedule_id"] == ids["schedule"]
    assert db.get_run(ids["rerun"])["rerun_of_run_id"] == ids["run_id"]
    assert db.get_repo_by_name("app")["runner_build"] == "fallback"
    # The artifact rows pointed at files this folder doesn't have, so they're gone.
    assert svc.artifact_store().list_files(ids["run_id"]) == []
    assert svc.artifact_store().run_summary(ids["run_id"]) is None
    with TestClient(restored) as client:
        report = client.get(f"/admin/api/runs/{ids['run_id']}/report")
        listing = client.get(f"/api/v1/runs/{ids['run_id']}/artifacts", headers=_bearer(restored))
        failures = client.get(f"/api/v1/runs/{ids['run_id']}/failures", headers=_bearer(restored))
    assert report.status_code == 200 and report.json()["artifacts"]["files"] == []
    assert listing.status_code == 200 and listing.json()["files"] == []
    assert failures.status_code == 200
    _close_app(restored)


def _backup_app_existing(data_dir: Path) -> FastAPI:
    from tests.test_backup_restore import _settings as backup_settings

    return create_app(dataclasses.replace(backup_settings(data_dir), artifacts_max_mb=10))


def _schedule_rows(app: FastAPI) -> list[dict[str, Any]]:
    with app.state.db.connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM run_schedules")]


def test_restore_in_place_keeps_artifacts_whose_files_are_there(tmp_path: Path) -> None:
    from act_ci import backup

    data = tmp_path / "data"
    app = _backup_app(data)
    ids = _populate(app, tmp_path)
    _close_app(app)
    del app
    archive, _ = backup.write_backup_file(data, tmp_path / "backups", env_key=MASTER_KEY)
    result = backup.restore_backup(archive, data, env_key=MASTER_KEY)
    assert result["artifact_files_dropped"] == 0
    restored = _backup_app_existing(data)
    assert len(restored.state.service.artifact_store().list_files(ids["run_id"])) == 2
    _close_app(restored)


def test_a_missing_artifact_file_is_left_out_of_listings_and_cleaned_up(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc = app.state.service
    run_id = _failed_run(app)
    _keep(app, run_id, tmp_path, {"a/one.txt": b"one", "b/two.txt": b"two!"})
    store = svc.artifact_store()
    one = next(f for f in store.list_files(run_id) if f.artifact == "a")
    (store.root / run_id / one.stored_name).unlink()

    view = svc.list_run_artifacts(ADMIN_PRINCIPAL, run_id)
    assert [f.artifact for f in view.files] == ["b"]
    assert "1 kept file(s) are no longer in the data folder" in view.note
    with TestClient(app) as client:
        report = client.get(f"/admin/api/runs/{run_id}/report")
        gone = client.get(f"/runs/{run_id}/artifacts/{one.id}")
    assert report.status_code == 200
    assert [f["path"] for f in report.json()["artifacts"]["files"]] == ["two.txt"]
    assert "1 kept file(s) are no longer in the data folder" in report.json()["artifacts"]["note"]
    assert gone.status_code == 404

    stats = store.clean()
    assert stats["missing"] == 1
    assert [f.artifact for f in store.list_files(run_id)] == ["b"]
    assert store.run_summary(run_id)["total_bytes"] == 4  # type: ignore[index]
    assert store.run_summary(run_id)["file_count"] == 1  # type: ignore[index]


def test_clean_drops_rows_even_without_an_artifacts_folder(tmp_path: Path) -> None:
    import shutil

    app = _app(tmp_path)
    run_id = _failed_run(app)
    _keep(app, run_id, tmp_path, {"a/one.txt": b"one"})
    store = app.state.service.artifact_store()
    shutil.rmtree(store.root)
    assert store.clean()["missing"] == 1
    assert store.list_files(run_id) == [] and store.run_summary(run_id) is None


# ---------------------------------------------------------------------------
# Drain mode (ACT-33) with schedules (ACT-39) and waiters (ACT-38)
# ---------------------------------------------------------------------------


async def test_drain_holds_schedules_and_releases_only_waiters_on_queued_runs(
    tmp_path: Path,
) -> None:
    app = _gh_app(tmp_path)
    svc, db = app.state.service, app.state.db
    svc.run_waiters.recheck_seconds = 60.0
    repo = db.get_repo_by_name("app")
    create_schedule_admin(
        svc, repo["id"], cron="0 3 * * *", ref="main",
        now=datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc),
    )
    runner = ScheduleRunner(svc)
    day1 = datetime(2026, 3, 3, 3, 0, 5, tzinfo=timezone.utc)
    day2 = datetime(2026, 3, 4, 3, 0, 5, tzinfo=timezone.utc)
    scheduled = runner.tick(day1)[0]["run_id"]
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (scheduled,))
    queued = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main")).id

    on_running = asyncio.create_task(svc.wait_for_run(ADMIN_PRINCIPAL, scheduled, 30))
    on_queued = asyncio.create_task(svc.wait_for_run(ADMIN_PRINCIPAL, queued, 30))
    await asyncio.sleep(0.05)
    svc.set_drain_mode(ADMIN_PRINCIPAL, True)

    released = await asyncio.wait_for(on_queued, 3)
    assert released.wait_ended == "draining" and released.hint
    await asyncio.sleep(0.05)
    assert not on_running.done()  # a running run still finishes while draining
    assert runner.tick(day2) == []  # held: nothing started, nothing skipped
    with db.connection() as conn:
        held = conn.execute("SELECT next_run_at FROM run_schedules").fetchone()[0]
    assert held.startswith("2026-03-04T03:00")
    # A new wait on a queued run returns at once while draining.
    assert (await svc.wait_for_run(ADMIN_PRINCIPAL, queued, 30)).wait_ended == "draining"

    db.finish_run(scheduled, status="passed", exit_code=0)
    assert (await asyncio.wait_for(on_running, 3)).conclusion == "passed"
    svc.set_drain_mode(ADMIN_PRINCIPAL, False)
    resumed = runner.tick(day2)
    assert [r["result"] for r in resumed] == ["started"]  # one catch-up run


# ---------------------------------------------------------------------------
# Removing a repository removes its schedules, artifacts and built runner image records
# ---------------------------------------------------------------------------


async def test_removing_a_repository_removes_what_the_new_features_kept(tmp_path: Path) -> None:
    from act_ci import runner_build
    from act_ci.models import NotFoundError

    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    svc.run_waiters.recheck_seconds = 60.0
    svc.create_repo_admin(
        name="other", git_url="https://github.com/example/other.git", credential_type="none"
    )
    repo, other = db.get_repo_by_name("app"), db.get_repo_by_name("other")
    create_schedule_admin(svc, repo["id"], cron="0 3 * * *", ref="main")
    create_schedule_admin(svc, other["id"], cron="0 4 * * *", ref="main")
    run_id = _failed_run(app)
    _keep(app, run_id, tmp_path, {"junit/junit.xml": JUNIT_XML})
    folder = svc.artifact_store().root / run_id
    assert folder.is_dir()
    records = app.state.worker.slots[0].slot.runner_images_path
    mine = runner_build.image_tag(repo["id"], "a" * 64)
    theirs = runner_build.image_tag(other["id"], "b" * 64)
    runner_build.record_image(records, mine, "sha256:" + "1" * 64, now=1.0)
    runner_build.record_image(records, theirs, "sha256:" + "2" * 64, now=2.0)
    queued = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main")).id
    waiter = asyncio.create_task(svc.wait_for_run(ADMIN_PRINCIPAL, queued, 30))
    await asyncio.sleep(0.05)

    assert svc.delete_repo_admin(repo["id"])

    with pytest.raises(NotFoundError):
        await asyncio.wait_for(waiter, 3)  # woken at once, not after the re-check
    assert [s["repo_id"] for s in _schedule_rows(app)] == [other["id"]]
    with db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_artifacts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM run_artifact_sets").fetchone()[0] == 0
    assert not folder.exists()
    assert set(runner_build.load_recorded_images(records)) == {theirs}
