"""Clearing old run logs from the admin UI: only log text goes, history stays."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from act_ci.admin_auth import CSRF_HEADER
from act_ci.db import LOG_CLEARED_PREFIX, Database
from tests.old_log_storage import LOG_TEXT_COLUMNS, store_logs_like_0_2_1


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


_SAME_SITE = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}


def _clear(client: TestClient, days: object, *, csrf: bool = True):
    """The Clear old logs dialog's request."""
    headers = dict(_SAME_SITE)
    if csrf:
        headers[CSRF_HEADER] = client.get("/admin/api/session").json()["csrf_token"]
    return client.post("/admin/api/log-retention/clear", json={"days": days}, headers=headers)


def test_clear_old_logs_keeps_runs_and_recent_or_active_logs(client: TestClient) -> None:
    svc = client.app.state.service
    db: Database = svc.db
    svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    repo = db.get_repo_by_name("app")

    old_passed = _seed_run(db, repo, log="old passing output\n" * 50, status="passed", age_days=40)
    old_failed = _seed_run(db, repo, log="old failing output\n", status="failed", age_days=100)
    recent = _seed_run(db, repo, log="recent output\n", status="passed", age_days=2)
    old_running = _seed_run(db, repo, log="still running\n", status=None, age_days=40)

    # What the Clear old logs dialog shows: every run holding logs, and what 30 days would clear.
    sizes = client.get("/admin/api/log-retention").json()
    assert sizes["total"]["runs"] == 4
    assert sizes["default_days"] == 30
    [thirty] = [c for c in sizes["choices"] if c["days"] == 30]
    assert thirty["runs"] == 2 and thirty["bytes"] > 0

    # CSRF is required.
    resp = _clear(client, 30, csrf=False)
    assert (resp.status_code, resp.json()["code"]) == (403, "csrf_invalid")
    assert db.list_run_steps(old_passed)[0]["log_text"].startswith("old passing")

    resp = _clear(client, 30)
    assert resp.status_code == 200
    body = resp.json()
    assert body["runs"] == 2 and body["days"] == 30 and body["bytes"] == thirty["bytes"]
    assert body["message"].startswith("Cleared logs from 2 runs older than 30 days")

    for run_id in (old_passed, old_failed):
        assert db.get_run(run_id) is not None  # history kept
        steps = db.list_run_steps(run_id)
        assert steps[0]["status"] == "passed"  # step result kept
        assert steps[0]["log_text"].startswith(LOG_CLEARED_PREFIX)
    assert db.list_run_steps(recent)[0]["log_text"] == "recent output\n"
    assert db.list_run_steps(old_running)[0]["log_text"] == "still running\n"

    # Running it again finds nothing more to clear.
    again = _clear(client, 30)
    assert again.status_code == 200
    assert again.json()["runs"] == 0
    assert again.json()["message"] == "No logs older than 30 days to clear"


def test_clear_old_logs_rejects_out_of_range_days(client: TestClient) -> None:
    for bad in (0, 99999, "abc"):
        resp = _clear(client, bad)
        assert resp.status_code == 422
        assert resp.json()["code"] == "invalid_request"
        assert str(bad) not in resp.text  # never echoed


def _actual_log_bytes(db: Database) -> int:
    with db.connection() as conn:
        run_ids = [r["id"] for r in conn.execute("SELECT id FROM runs").fetchall()]
    return sum(
        len(step["log_text"].encode("utf-8"))
        for run_id in run_ids
        for step in db.list_run_steps(run_id)
        if not step["log_text"].startswith(LOG_CLEARED_PREFIX)
    )


def test_log_sizes_track_appends_truncation_and_clearing(client: TestClient) -> None:
    svc = client.app.state.service
    db: Database = svc.db
    svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    repo = db.get_repo_by_name("app")

    old = _seed_run(db, repo, log="héllo ✓\n", status="passed", age_days=40)
    recent = _seed_run(db, repo, log="", status=None, age_days=1)
    assert db.run_log_stats() == {"runs": 1, "bytes": len("héllo ✓\n".encode("utf-8"))}

    def append(step_id: str, text: str, limit: int = 20) -> None:
        db.upsert_step_log(
            recent, job_id="build", job_name="Build", step_id=step_id, step_name="Test",
            append_text=text, max_log_chars=limit,
        )

    append("s1", "é" * 15)  # append to an existing, empty step
    append("s1", "")  # status-only update
    append("s1", "é" * 15)  # crosses the cap: truncated, marker added
    append("s1", "dropped")  # already over the cap
    append("s2", "✓" * 30)  # a new step whose first chunk is truncated
    assert db.run_log_stats() == {"runs": 2, "bytes": _actual_log_bytes(db)}

    freed = svc.clear_logs_older_than_admin(30)
    assert freed == {"runs": 1, "bytes": len("héllo ✓\n".encode("utf-8"))}
    assert db.list_run_steps(old)[0]["log_text"].startswith(LOG_CLEARED_PREFIX)
    assert db.run_log_stats() == {"runs": 1, "bytes": _actual_log_bytes(db)}

    # Deleting the repository removes its runs and their sizes.
    with db.connection(write=True) as conn:
        conn.execute("DELETE FROM repos WHERE id = ?", (repo["id"],))
    assert db.run_log_stats() == {"runs": 0, "bytes": 0}


def test_migration_fills_log_sizes_for_existing_logs(client: TestClient) -> None:
    svc = client.app.state.service
    db: Database = svc.db
    svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    repo = db.get_repo_by_name("app")
    _seed_run(db, repo, log="kept ✓\n", status="passed", age_days=2)
    _seed_run(db, repo, log="to clear\n", status="passed", age_days=40)
    _seed_run(db, repo, log="", status="passed", age_days=2)
    svc.clear_logs_older_than_admin(30)

    # Put the database back to how v0.1.6 left it, then open it again.
    store_logs_like_0_2_1(db)
    with db.connection(write=True) as conn:
        conn.execute("DROP TABLE run_log_sizes")
        conn.execute("DELETE FROM schema_migrations WHERE version = 4")
    upgraded = Database(db.db_path)
    expected = {"runs": 1, "bytes": len("kept ✓\n".encode("utf-8"))}
    assert upgraded.run_log_stats() == expected
    assert Database(db.db_path).run_log_stats() == expected  # later starts change nothing


def test_runs_data_reads_no_log_text_and_stays_off_the_event_loop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = client.app.state.service
    db: Database = svc.db
    svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    repo = db.get_repo_by_name("app")
    run_id = _seed_run(db, repo, log="output\n", status="failed", age_days=1)
    for step_id, status in (("s2", "failed"), ("s3", "skipped")):
        db.upsert_step_log(
            run_id, job_id="build", job_name="Build", step_id=step_id, step_name="Test",
            status=status, append_text="more\n",
        )
    empty_id = db.create_run(
        repo_id=repo["id"], repo_name="app", requested_ref="other", workflow_path=None,
        event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]
    assert db.count_run_steps_by_status([run_id, empty_id]) == {
        run_id: {"passed": 1, "failed": 1, "skipped": 1},
        empty_id: {},
    }
    assert db.count_run_steps_by_status([]) == {}

    log_reads: list[str] = []
    on_event_loop: list[bool] = []
    real_connect = db._connect

    def guarded_connect() -> sqlite3.Connection:
        try:
            asyncio.get_running_loop()
            on_event_loop.append(True)
        except RuntimeError:
            on_event_loop.append(False)

        def authorize(action: int, table: str | None, column: str | None, *_: object) -> int:
            if action == sqlite3.SQLITE_READ and (table, column) in LOG_TEXT_COLUMNS:
                log_reads.append(f"{table}.{column}")
            return sqlite3.SQLITE_OK

        conn = real_connect()
        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(db, "_connect", guarded_connect)
    # What the Runs page and the sidebar poll, the run's details, and the log sizes.
    for path in (
        "/admin/api/runs",
        "/admin/api/runs?status=attention",
        "/admin/api/runs?repo=app",
        f"/admin/api/runs/{run_id}",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert run_id in resp.text
    for path in ("/admin/api/shell", "/admin/api/log-retention"):
        assert client.get(path).status_code == 200, path
    assert log_reads == []
    assert on_event_loop and not any(on_event_loop)

    # The guard does notice a log read.
    db.list_run_steps(run_id)
    assert log_reads
