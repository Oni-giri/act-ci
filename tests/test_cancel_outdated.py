"""Level 1 tests for 3D opt-in outdated run cancellation (`group` + `cancel_outdated`)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.db import Database
from act_ci.models import Principal, TriggerRunRequest
from act_ci.runner import RunnerWorker, _RunCancelled


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        allow_loopback_callbacks=True,
        docker_binary="nonexistent-docker-cli",  # these runs use a fake act, not Docker
    )
    return dataclasses.replace(base, **overrides)


def _setup_app_with_repos(tmp_path: Path, **settings_overrides):
    app = create_app(_make_settings(tmp_path, **settings_overrides))
    svc = app.state.service
    svc.create_repo_admin(
        name="repo-a",
        git_url="https://github.com/example/repo-a.git",
        credential_type="none",
    )
    svc.create_repo_admin(
        name="repo-b",
        git_url="https://github.com/example/repo-b.git",
        credential_type="none",
    )
    _, op_token = svc.create_token(name="agent-op", role="operator")
    _, viewer_token = svc.create_token(name="agent-view", role="viewer")
    return app, op_token, viewer_token


def test_cancel_outdated_validation_and_opt_in(tmp_path: Path) -> None:
    app, op_token, _ = _setup_app_with_repos(tmp_path)
    hdrs = {"Authorization": f"Bearer {op_token}"}

    with TestClient(app) as client:
        # cancel_outdated without group -> 422
        r = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "main", "cancel_outdated": True},
        )
        assert r.status_code == 422
        assert "group" in r.json()["detail"].lower()

        # invalid group characters -> 422
        r_bad = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "main", "group": "pr 42; bad"},
        )
        assert r_bad.status_code == 422

        # Same group with cancel_outdated=False (default) keeps both queued
        r1 = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "sha1", "group": "pr-42"},
        )
        assert r1.status_code == 201
        r2 = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "sha2", "group": "pr-42"},
        )
        assert r2.status_code == 201
        s1 = client.get(f"/api/v1/runs/{r1.json()['id']}", headers=hdrs).json()
        s2 = client.get(f"/api/v1/runs/{r2.json()['id']}", headers=hdrs).json()
        assert s1["status"] == "queued"
        assert s2["status"] == "queued"
        assert s1["group"] == "pr-42"


def test_cancel_outdated_replaces_only_same_repo_and_group(tmp_path: Path) -> None:
    app, op_token, _ = _setup_app_with_repos(tmp_path)
    hdrs = {"Authorization": f"Bearer {op_token}"}

    with TestClient(app) as client:
        # Target repo-a / pr-42 (two queued runs + one already passed run)
        old_q1 = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "c1", "group": "pr-42"},
        ).json()["id"]
        old_q2 = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "c2", "group": "pr-42"},
        ).json()["id"]
        old_passed = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "c0", "group": "pr-42"},
        ).json()["id"]
        app.state.db.finish_run(old_passed, status="passed", exit_code=0)

        # Unrelated group in repo-a, no group in repo-a, and same group in repo-b
        other_group = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "c3", "group": "pr-99"},
        ).json()["id"]
        no_group = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-a", "ref": "main"},
        ).json()["id"]
        other_repo = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "repo-b", "ref": "c4", "group": "pr-42"},
        ).json()["id"]

        # Trigger replacement in repo-a / pr-42
        newer = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={
                "repo": "repo-a",
                "ref": "c5",
                "group": "pr-42",
                "cancel_outdated": True,
            },
        )
        assert newer.status_code == 201
        new_id = newer.json()["id"]
        assert newer.json()["status"] == "queued"
        assert newer.json()["group"] == "pr-42"

        for old_id in (old_q1, old_q2):
            data = client.get(f"/api/v1/runs/{old_id}", headers=hdrs).json()
            assert data["status"] == "cancelled"
            assert data["replaced_by_run_id"] == new_id
            assert data["error_message"] == f"Replaced by {new_id}"
            assert data["finished_at"] is not None

        # Completed run, other groups, and other repos are untouched
        assert client.get(f"/api/v1/runs/{old_passed}", headers=hdrs).json()["status"] == "passed"
        assert client.get(f"/api/v1/runs/{other_group}", headers=hdrs).json()["status"] == "queued"
        assert client.get(f"/api/v1/runs/{no_group}", headers=hdrs).json()["status"] == "queued"
        assert client.get(f"/api/v1/runs/{other_repo}", headers=hdrs).json()["status"] == "queued"

        # The admin app gets the group and the replacing run (its badge and link)
        listed = {r["id"]: r for r in client.get("/admin/api/runs").json()["runs"]}
        assert listed[new_id]["group"] == "pr-42" and listed[old_q1]["group"] == "pr-42"
        assert listed[old_q1]["replaced_by_run_id"] == new_id
        detail = client.get(f"/admin/api/runs/{old_q1}").json()["run"]
        assert detail["replaced_by_run_id"] == new_id
        assert detail["error_message"] == f"Replaced by {new_id}"

        # Audit log recorded both cancellations
        audits = app.state.db.list_audit_logs(limit=50)
        cancel_audits = [a for a in audits if a["action"] == "runs.cancel_outdated"]
        assert {a["run_id"] for a in cancel_audits} == {old_q1, old_q2}
        assert all(a["result"] == f"replaced_by:{new_id}" for a in cancel_audits)


def test_cancel_outdated_running_run_notifies_worker_and_preserves_reason(
    tmp_path: Path, monkeypatch
) -> None:
    app, op_token, _ = _setup_app_with_repos(tmp_path)
    cancelled_notifications: list[str] = []
    app.state.service.on_run_cancel_requested = cancelled_notifications.append

    principal = Principal(role="operator", token_id=1, token_name="agent-op", source="api")
    first = app.state.service.trigger_run(
        principal,
        TriggerRunRequest(repo="repo-a", ref="c1", group="pr-7"),
    )
    claimed = app.state.db.claim_next_queued_run()
    assert claimed is not None and claimed["id"] == first.id

    second = app.state.service.trigger_run(
        principal,
        TriggerRunRequest(repo="repo-a", ref="c2", group="pr-7", cancel_outdated=True),
    )

    assert cancelled_notifications == [first.id]
    running_row = app.state.db.get_run(first.id)
    assert running_row is not None
    assert running_row["status"] == "running"
    assert running_row["cancel_requested"] == 1
    assert running_row["replaced_by_run_id"] == second.id

    # Simulate worker finishing the cancelled active run via _RunCancelled
    worker: RunnerWorker = app.state.worker

    async def fake_clone(*args, **kwargs):
        raise _RunCancelled()

    monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
    asyncio.run(worker.execute_claimed_run(claimed))

    final_row = app.state.db.get_run(first.id)
    assert final_row is not None
    assert final_row["status"] == "cancelled"
    assert final_row["replaced_by_run_id"] == second.id
    assert final_row["error_message"] == f"Replaced by {second.id}"
    steps = app.state.db.list_run_steps(first.id)
    assert any(f"Replaced by {second.id}" in s["log_text"] for s in steps)


def test_cancel_outdated_delivers_callback_for_queued_run_once(tmp_path: Path) -> None:
    received: list[dict] = []
    done_event = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(json.loads(body.decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            done_event.set()

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        app, op_token, _ = _setup_app_with_repos(tmp_path, enable_worker=False)
        hdrs = {"Authorization": f"Bearer {op_token}"}
        cb_url = f"http://127.0.0.1:{port}/cb"

        with TestClient(app) as client:
            r1 = client.post(
                "/api/v1/runs",
                headers=hdrs,
                json={
                    "repo": "repo-a",
                    "ref": "c1",
                    "group": "pr-12",
                    "callback_url": cb_url,
                },
            )
            assert r1.status_code == 201
            old_id = r1.json()["id"]

            r2 = client.post(
                "/api/v1/runs",
                headers=hdrs,
                json={
                    "repo": "repo-a",
                    "ref": "c2",
                    "group": "pr-12",
                    "cancel_outdated": True,
                },
            )
            assert r2.status_code == 201

            assert done_event.wait(timeout=5.0), "Callback was not delivered for replaced queued run"

        # Running deliver_pending_callbacks again must NOT send a duplicate callback
        asyncio.run(app.state.worker.deliver_pending_callbacks())
        assert received == [{"run_id": old_id, "status": "cancelled"}]
        row = app.state.db.get_run(old_id)
        assert row is not None and row["callback_status"] == "http_200"
    finally:
        server.shutdown()
        server.server_close()


def test_cancel_outdated_via_mcp_and_private_viewer_redaction(tmp_path: Path) -> None:
    app, op_token, viewer_token = _setup_app_with_repos(tmp_path)
    op_hdrs = {"Authorization": f"Bearer {op_token}", "Content-Type": "application/json"}
    view_hdrs = {"Authorization": f"Bearer {viewer_token}"}

    with TestClient(app) as client:
        tools_resp = client.post(
            "/mcp",
            headers=op_hdrs,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert tools_resp.status_code == 200
        trig_tool = next(
            t for t in tools_resp.json()["result"]["tools"] if t["name"] == "trigger_run"
        )
        props = trig_tool["inputSchema"]["properties"]
        assert "group" in props
        assert "cancel_outdated" in props
        assert "deployment" in props["cancel_outdated"]["description"].lower()

        # Queue a private run, then replace it via MCP
        m1 = client.post(
            "/mcp",
            headers=op_hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "trigger_run",
                    "arguments": {
                        "repo": "repo-a",
                        "ref": "c1",
                        "group": "pr-55",
                        "private": True,
                    },
                },
            },
        )
        assert m1.status_code == 200
        old_id = m1.json()["result"]["structuredContent"]["id"]

        m2 = client.post(
            "/mcp",
            headers=op_hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "trigger_run",
                    "arguments": {
                        "repo": "repo-a",
                        "ref": "c2",
                        "group": "pr-55",
                        "cancel_outdated": True,
                    },
                },
            },
        )
        assert m2.status_code == 200
        new_id = m2.json()["result"]["structuredContent"]["id"]

        # Operator sees replaced_by_run_id and error_message
        op_view = client.get(f"/api/v1/runs/{old_id}", headers=op_hdrs).json()
        assert op_view["status"] == "cancelled"
        assert op_view["replaced_by_run_id"] == new_id
        assert op_view["error_message"] == f"Replaced by {new_id}"

        # Viewer on private run sees status cancelled, but replacement details are hidden
        viewer_view = client.get(f"/api/v1/runs/{old_id}", headers=view_hdrs).json()
        assert viewer_view["status"] == "cancelled"
        assert viewer_view["error_message"] is None
        assert viewer_view["replaced_by_run_id"] is None


def test_migration5_upgrades_pre_v5_database(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Create a v4-era database (without run_group or replaced_by_run_id on runs)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (2, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (3, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (4, '2026-01-01T00:00:00Z');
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
            encrypted_secrets TEXT NOT NULL DEFAULT '',
            secret_keys_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO repos (name, git_url, credential_type, default_image, created_at, updated_at)
        VALUES ('legacy', 'https://github.com/example/legacy.git', 'none', 'node:20', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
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
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT
        );
        INSERT INTO runs (id, repo_id, repo_name, requested_ref, status, triggered_by, created_at)
        VALUES ('run_legacy1', 1, 'legacy', 'main', 'passed', 'admin-ui', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    legacy = db.get_run("run_legacy1")
    assert legacy is not None
    assert legacy["run_group"] is None
    assert legacy["replaced_by_run_id"] is None

    # Creating a grouped run on the upgraded DB works cleanly
    r1, replaced1 = db.create_run_and_cancel_outdated(
        repo_id=1,
        repo_name="legacy",
        requested_ref="c1",
        workflow_path=None,
        event_name=None,
        is_private=False,
        has_overlay=False,
        has_replacement_workflow=False,
        encrypted_payload="",
        callback_url=None,
        triggered_by="admin-ui",
        run_group="pr-1",
        cancel_outdated=True,
    )
    assert replaced1 == []
    r2, replaced2 = db.create_run_and_cancel_outdated(
        repo_id=1,
        repo_name="legacy",
        requested_ref="c2",
        workflow_path=None,
        event_name=None,
        is_private=False,
        has_overlay=False,
        has_replacement_workflow=False,
        encrypted_payload="",
        callback_url=None,
        triggered_by="admin-ui",
        run_group="pr-1",
        cancel_outdated=True,
    )
    assert [r["id"] for r in replaced2] == [r1["id"]]
    assert db.get_run(r1["id"])["replaced_by_run_id"] == r2["id"]
