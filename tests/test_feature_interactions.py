"""Level 1 tests for how the ACT-35 to ACT-41 features work together.

Failed test summaries reading kept artifacts, waiting for reruns, trust rules across reruns,
schedules, runner image builds and artifacts, backups of the new tables, drain mode, and
removing a repository.
"""

from __future__ import annotations

import dataclasses
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from act_ci import artifact_reports
from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL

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
        page = client.get(f"/runs/{run_id}")
    assert api.status_code == 200
    assert "ArtifactReportSecret" not in api.text
    assert "ArtifactReportSecret" not in page.text
    tests = api.json()["failed_tests"]
    assert tests and tests[0]["artifact"].startswith("rep-***")
    assert "artifact rep-***/junit.xml" in page.text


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
