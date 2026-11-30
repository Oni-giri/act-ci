"""Clearing old run logs from the admin UI: only log text goes, history stays."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from act_ci.db import LOG_CLEARED_PREFIX, Database


def _iso_days_ago(days: int) -> str:
    ts = datetime.now(timezone.utc) - timedelta(days=days)
    return ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _seed_run(db: Database, repo: dict, *, log: str, status: str | None, age_days: int) -> str:
    run = db.create_run(
        repo_id=repo["id"],
        repo_name=repo["name"],
        requested_ref="main",
        workflow_path=None,
        event_name=None,
        is_private=False,
        has_overlay=False,
        has_replacement_workflow=False,
        encrypted_payload="",
        callback_url=None,
        triggered_by="admin-ui",
    )
    db.upsert_step_log(
        run["id"], job_id="build", job_name="Build", step_id="s1", step_name="Test",
        status="passed", append_text=log,
    )
    if status:
        db.finish_run(run["id"], status=status, exit_code=0)
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET created_at = ?, finished_at = CASE WHEN finished_at IS NULL THEN NULL ELSE ? END WHERE id = ?",
            (_iso_days_ago(age_days), _iso_days_ago(age_days), run["id"]),
        )
    return run["id"]


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m
    return m.group(1)


def test_clear_old_logs_keeps_runs_and_recent_or_active_logs(client: TestClient) -> None:
    svc = client.app.state.service
    db: Database = svc.db
    svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    repo = db.get_repo_by_name("app")

    old_passed = _seed_run(db, repo, log="old passing output\n" * 50, status="passed", age_days=40)
    old_failed = _seed_run(db, repo, log="old failing output\n", status="failed", age_days=100)
    recent = _seed_run(db, repo, log="recent output\n", status="passed", age_days=2)
    old_running = _seed_run(db, repo, log="still running\n", status=None, age_days=40)

    page = client.get("/runs")
    assert page.status_code == 200
    assert "Clear old logs" in page.text
    assert "Hold to clear logs" in page.text
    assert "4 runs" in page.text  # total runs holding logs
    assert "30 days ago · 2 runs" in page.text

    # CSRF is required.
    assert client.post("/runs/clear-logs", data={"days": "30"}).status_code == 403

    resp = client.post(
        "/runs/clear-logs",
        data={"csrf_token": _csrf(page.text), "days": "30"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "Cleared+logs+from+2+runs+older+than+30+days" in resp.headers["location"]

    for run_id in (old_passed, old_failed):
        assert db.get_run(run_id) is not None  # history kept
        steps = db.list_run_steps(run_id)
        assert steps[0]["status"] == "passed"  # step result kept
        assert steps[0]["log_text"].startswith(LOG_CLEARED_PREFIX)
    assert db.list_run_steps(recent)[0]["log_text"] == "recent output\n"
    assert db.list_run_steps(old_running)[0]["log_text"] == "still running\n"

    # Running it again finds nothing more to clear.
    again = client.post(
        "/runs/clear-logs",
        data={"csrf_token": _csrf(client.get("/runs").text), "days": "30"},
        follow_redirects=False,
    )
    assert "No+logs+older+than+30+days+to+clear" in again.headers["location"]


def test_clear_old_logs_rejects_out_of_range_days(client: TestClient) -> None:
    csrf = _csrf(client.get("/repos").text)  # an empty runs page has no forms
    for bad in ("0", "99999"):
        resp = client.post(
            "/runs/clear-logs", data={"csrf_token": csrf, "days": bad}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert "Days+must+be+between" in resp.headers["location"]
