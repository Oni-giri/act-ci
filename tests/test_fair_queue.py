"""Level 1 tests for the fair queue (ACT-9): active run limits per token and repository, priorities."""

from __future__ import annotations

import dataclasses
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import load_settings
from act_ci.db import Database
from act_ci.models import Principal, TriggerRunRequest, ValidationApiError
from act_ci.queue_policy import PRIORITY_STEP_SECONDS
from act_ci.ui_routes import ADMIN_PRINCIPAL

SLOTS = ("slot-0", "slot-1", "slot-2")


def _app(tmp_path: Path, **overrides):
    settings = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        check_live_host_ram=False,
        metrics_sample_interval_seconds=0.0,
        docker_host="unix:///tmp/fake-dind-0.sock",
        docker_hosts=tuple(f"unix:///tmp/fake-dind-{i}.sock" for i in range(3)),
        ram_budget_mb=overrides.pop("ram_budget_mb", 12288),
        cpu_budget=overrides.pop("cpu_budget", 6.0),
        default_run_ram_mb=2048,
        default_run_cpus=1.0,
        max_skip_wait_seconds=900,
        **overrides,
    )
    app = create_app(settings)
    svc = app.state.service
    for name in ("app", "hot"):
        svc.create_repo_admin(
            name=name, git_url=f"https://github.com/example/{name}.git", credential_type="none"
        )
    return app


def _token(app, name: str, role: str = "operator") -> tuple[Principal, str]:
    meta, raw = app.state.service.create_token(name=name, role=role)
    return Principal(role=role, token_id=meta["id"], token_name=name, source="api"), raw


def _claim(db: Database, now: datetime | None = None, slots=SLOTS, **kw):
    params = dict(
        healthy_slots=slots,
        ram_budget_mb=12288,
        cpu_budget=6.0,
        default_run_ram_mb=2048,
        default_run_cpus=1.0,
        max_skip_wait_seconds=900,
        now_dt=now,
    )
    params.update(kw)
    return db.claim_next_run(**params)


def _explain(db: Database, now: datetime | None = None, slots=SLOTS, **kw):
    params = dict(
        healthy_slots=slots,
        ram_budget_mb=12288,
        cpu_budget=6.0,
        default_run_ram_mb=2048,
        default_run_cpus=1.0,
        max_skip_wait_seconds=900,
        now_dt=now,
    )
    params.update(kw)
    return db.explain_queued_runs(**params)


def _set_created(db: Database, run_id: str, when: datetime) -> None:
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET created_at = ? WHERE id = ?",
            (when.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), run_id),
        )


def _trigger(app, principal: Principal, repo: str, ref: str = "main", **kw) -> str:
    return app.state.service.trigger_run(
        principal, TriggerRunRequest(repo=repo, ref=ref, **kw)
    ).id


def test_no_new_settings_keeps_oldest_first_and_records_the_token(tmp_path: Path) -> None:
    app = _app(tmp_path)
    db = app.state.db
    p, _ = _token(app, "agent")
    ids = [_trigger(app, p, "app", ref=f"c{i}") for i in range(3)]
    assert db.get_run(ids[0])["token_id"] == p.token_id
    admin_run = _trigger(app, ADMIN_PRINCIPAL, "hot")
    assert db.get_run(admin_run)["token_id"] is None  # admin UI runs have no token

    reasons = _explain(db, slots=("slot-0",))
    assert reasons[ids[0]] == "Ready to start"
    claimed = [_claim(db)["id"] for _ in range(3)]
    assert claimed == ids


def test_repository_limit_lets_other_repositories_go_first(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    p, _ = _token(app, "agent")
    svc.set_repo_queue_limits_admin(
        db.get_repo_by_name("app")["id"], max_active_runs=1, queue_priority=0
    )
    a1 = _trigger(app, p, "app", ref="a1")
    a2 = _trigger(app, p, "app", ref="a2")
    h1 = _trigger(app, p, "hot", ref="h1")

    assert _claim(db)["id"] == a1
    reasons = _explain(db)
    assert reasons[a2] == "Waiting for this repository's limit of 1 active runs"
    assert reasons[h1] == "Ready to start"
    assert _claim(db)["id"] == h1
    assert _claim(db) is None  # a2 still over the limit, though a slot is free

    db.finish_run(a1, status="passed", exit_code=0)
    db.release_run_reservation(a1)
    assert _claim(db)["id"] == a2


def test_token_limit_and_legacy_single_slot_mode(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    busy, _ = _token(app, "busy-agent")
    other, _ = _token(app, "other-agent")
    svc.set_token_queue_limits_admin(busy.token_id, max_active_runs=1, queue_priority=0)
    b1 = _trigger(app, busy, "app", ref="b1")
    b2 = _trigger(app, busy, "app", ref="b2")
    o1 = _trigger(app, other, "app", ref="o1")

    assert _claim(db)["id"] == b1
    assert _explain(db)[b2] == "Waiting for this token's limit of 1 active runs"
    assert _claim(db)["id"] == o1

    # Without budgets (one slot, strict first come first served), a run over its limit
    # doesn't hold up everyone else either.
    db.finish_run(o1, status="passed", exit_code=0)
    db.release_run_reservation(o1)
    db.release_run_reservation(b1)  # b1 still running, its slot handed back for this check
    o2 = _trigger(app, other, "app", ref="o2")
    legacy = dict(ram_budget_mb=None, cpu_budget=None, slots=("slot-0",))
    assert _explain(db, **legacy)[b2].startswith("Waiting for this token's limit")
    assert _explain(db, **legacy)[o2] == "Ready to start"
    assert _claim(db, **legacy)["id"] == o2


def test_priorities_are_a_head_start_in_waiting_time(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    p, _ = _token(app, "agent")
    svc.set_repo_queue_limits_admin(
        db.get_repo_by_name("hot")["id"], max_active_runs=None, queue_priority=2
    )
    now = datetime.now(timezone.utc)
    old_app = _trigger(app, p, "app", ref="old")
    newer_app = _trigger(app, p, "app", ref="newer")
    hot = _trigger(app, p, "hot", ref="hot")
    head_start = 2 * PRIORITY_STEP_SECONDS
    _set_created(db, old_app, now - timedelta(seconds=head_start + 60))
    _set_created(db, newer_app, now - timedelta(seconds=head_start - 60))
    _set_created(db, hot, now)

    order = [_claim(db, now=now)["id"] for _ in range(3)]
    assert order == [old_app, hot, newer_app]

    # Token priority adds to the repository's priority.
    vip, _ = _token(app, "vip")
    svc.set_token_queue_limits_admin(vip.token_id, max_active_runs=None, queue_priority=-5)
    for rid in order:
        db.finish_run(rid, status="passed", exit_code=0)
        db.release_run_reservation(rid)
    late_vip = _trigger(app, vip, "hot", ref="vip")  # priority 2 - 5 = -3
    plain = _trigger(app, p, "app", ref="plain")
    _set_created(db, late_vip, now - timedelta(seconds=10))
    _set_created(db, plain, now)
    assert _claim(db, now=now)["id"] == plain


def test_large_low_priority_run_still_starts_with_priorities_and_limits(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    p, _ = _token(app, "agent")
    svc.set_repo_queue_limits_admin(
        db.get_repo_by_name("hot")["id"], max_active_runs=None, queue_priority=10
    )
    svc.set_repo_queue_limits_admin(
        db.get_repo_by_name("app")["id"], max_active_runs=None, queue_priority=-10
    )
    t0 = datetime.now(timezone.utc)
    small = _trigger(app, p, "hot", ref="small", ram_mb=4096, cpus=1.0)
    assert _claim(db, now=t0)["id"] == small
    large = _trigger(app, p, "app", ref="large", ram_mb=12288, cpus=2.0)
    _set_created(db, large, t0)

    # Soon after, high priority small runs keep starting ahead of it.
    soon = t0 + timedelta(seconds=60)
    hot1 = _trigger(app, p, "hot", ref="hot1", ram_mb=2048, cpus=1.0)
    _set_created(db, hot1, soon)
    assert _claim(db, now=soon)["id"] == hot1

    # Much later the large run reaches the front, and space is saved for it.
    later = t0 + timedelta(seconds=20 * PRIORITY_STEP_SECONDS + 120)
    hot2 = _trigger(app, p, "hot", ref="hot2", ram_mb=2048, cpus=1.0)
    _set_created(db, hot2, later)
    assert _claim(db, now=later) is None
    assert _explain(db, now=later)[hot2] == f"Space is being saved for {large}"

    for rid in (small, hot1):
        db.finish_run(rid, status="passed", exit_code=0)
        db.release_run_reservation(rid)
    assert _claim(db, now=later)["id"] == large


def test_no_space_is_saved_for_a_run_over_its_limit(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    p, _ = _token(app, "agent")
    svc.set_repo_queue_limits_admin(
        db.get_repo_by_name("app")["id"], max_active_runs=1, queue_priority=0
    )
    t0 = datetime.now(timezone.utc)
    running = _trigger(app, p, "app", ref="running", ram_mb=4096, cpus=1.0)
    assert _claim(db, now=t0)["id"] == running
    large = _trigger(app, p, "app", ref="large", ram_mb=12288, cpus=2.0)
    _set_created(db, large, t0)
    later = t0 + timedelta(hours=2)
    small = _trigger(app, p, "hot", ref="small", ram_mb=2048, cpus=1.0)
    _set_created(db, small, later)

    reasons = _explain(db, now=later)
    assert reasons[large] == "Waiting for this repository's limit of 1 active runs"
    assert reasons[small] == "Ready to start"
    assert _claim(db, now=later)["id"] == small


def test_cancels_failed_cleanups_and_restarts_keep_counts_right(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    p, _ = _token(app, "agent")
    svc.set_token_queue_limits_admin(p.token_id, max_active_runs=1, queue_priority=0)

    # A cancelled queued run never counted; a cancelled running run counts until it ends.
    q = _trigger(app, p, "app", ref="q")
    svc.cancel_run(p, q)
    r1 = _trigger(app, p, "app", ref="r1")
    r2 = _trigger(app, p, "app", ref="r2")
    assert _claim(db)["id"] == r1
    svc.cancel_run(p, r1)
    assert _claim(db) is None
    db.finish_run(r1, status="cancelled", exit_code=-1)
    # Cleanup failed: r1 keeps its slot reserved, but it no longer counts for the token.
    assert _claim(db)["id"] == r2
    assert {r["run_id"] for r in db.list_active_reservations()} == {r1, r2}

    # A restart marks running runs as failed, so they stop counting too.
    r3 = _trigger(app, p, "app", ref="r3")
    assert _claim(db) is None
    restarted = Database(db.db_path)
    assert restarted.recover_interrupted_runs() == [r2]
    restarted.release_orphan_reservations([])
    assert _claim(restarted)["id"] == r3


def test_viewers_see_limit_reasons_without_private_runs(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    p, op_raw = _token(app, "agent")
    _, vw_raw = _token(app, "watcher", role="viewer")
    svc.set_token_queue_limits_admin(p.token_id, max_active_runs=1, queue_priority=0)
    secret = _trigger(app, p, "app", ref="secret-branch", private=True)
    assert _claim(db)["id"] == secret
    public = _trigger(app, p, "app", ref="public")
    private_queued = _trigger(app, p, "app", ref="hidden", private=True)

    with TestClient(app) as client:
        vw = {"Authorization": f"Bearer {vw_raw}"}
        pub = client.get(f"/api/v1/runs/{public}", headers=vw).json()
        assert pub["wait_reason"] == "Waiting for this token's limit of 1 active runs"
        assert "run_" not in pub["wait_reason"]
        hidden = client.get(f"/api/v1/runs/{private_queued}", headers=vw).json()
        assert hidden.get("wait_reason") is None
        op = {"Authorization": f"Bearer {op_raw}"}
        assert client.get(f"/api/v1/runs/{private_queued}", headers=op).json()[
            "wait_reason"
        ].startswith("Waiting for this token's limit")


def test_settings_in_ui_api_and_mcp(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    _, raw = _token(app, "agent")
    repo_id = db.get_repo_by_name("app")["id"]

    with pytest.raises(ValidationApiError):
        svc.clean_queue_limits("0", "0")
    with pytest.raises(ValidationApiError):
        svc.clean_queue_limits("", "11")
    with pytest.raises(ValidationApiError):
        svc.clean_queue_limits("two", "0")
    assert svc.clean_queue_limits("", "") == (None, 0)

    with TestClient(app) as client:
        page = client.get(f"/repos?edit={repo_id}")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        assert 'name="max_active_runs"' in page.text and 'name="queue_priority"' in page.text
        form = {
            "csrf_token": csrf,
            "name": "app",
            "git_url": "https://github.com/example/app.git",
            "credential_type": "none",
            "default_image": "node:20",
            "timeout_seconds": "600",
            "max_active_runs": "2",
            "queue_priority": "-3",
        }
        resp = client.post(f"/repos/{repo_id}/edit", data=form, follow_redirects=False)
        assert resp.status_code == 303 and "flash" in resp.headers["location"]
        row = db.get_repo_by_id(repo_id)
        assert row["max_active_runs"] == 2 and row["queue_priority"] == -3
        assert "max 2" in client.get("/repos").text

        bad = client.post(
            f"/repos/{repo_id}/edit", data={**form, "queue_priority": "50"}, follow_redirects=False
        )
        assert "error=" in bad.headers["location"]
        assert db.get_repo_by_id(repo_id)["queue_priority"] == -3

        new_repo = client.post(
            "/repos",
            data={**form, "name": "fresh", "git_url": "https://github.com/example/fresh.git",
                  "max_active_runs": "", "queue_priority": "4"},
            follow_redirects=False,
        )
        assert new_repo.status_code == 303
        fresh = db.get_repo_by_name("fresh")
        assert fresh["max_active_runs"] is None and fresh["queue_priority"] == 4

        # Tokens: set at creation, change later.
        resp = client.post(
            "/tokens",
            data={"csrf_token": csrf, "name": "limited", "role": "operator",
                  "max_active_runs": "3", "queue_priority": "1"},
        )
        assert resp.status_code == 201
        limits = db.list_token_queue_limits()
        tok_id = next(t["id"] for t in svc.list_tokens() if t["name"] == "limited")
        assert limits[tok_id] == {"max_active_runs": 3, "queue_priority": 1}
        resp = client.post(
            f"/tokens/{tok_id}/queue",
            data={"csrf_token": csrf, "max_active_runs": "", "queue_priority": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert db.list_token_queue_limits()[tok_id] == {"max_active_runs": None, "queue_priority": 0}
        assert client.post(
            f"/tokens/{tok_id}/queue", data={"max_active_runs": "1"}
        ).status_code == 403  # CSRF required

        hdrs = {"Authorization": f"Bearer {raw}"}
        repos = {r["name"]: r for r in client.get("/api/v1/repos", headers=hdrs).json()}
        assert repos["app"]["max_active_runs"] == 2 and repos["app"]["queue_priority"] == -3
        mcp = client.post(
            "/mcp",
            headers=hdrs,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "list_repos", "arguments": {}}},
        ).json()
        listed = {r["name"]: r for r in mcp["result"]["structuredContent"]["result"]}
        assert listed["fresh"]["queue_priority"] == 4


def test_migration8_adds_queue_columns_to_existing_database(tmp_path: Path) -> None:
    path = tmp_path / "v7.db"
    db = Database(path)
    db.create_repo(
        name="legacy", git_url="https://github.com/example/legacy.git",
        credential_type="none", encrypted_credential="", default_image="node:20",
        timeout_seconds=60, encrypted_secrets="", secret_keys_json="[]",
    )
    run = db.create_run(
        repo_id=1, repo_name="legacy", requested_ref="main", workflow_path=None,
        event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )
    conn = sqlite3.connect(str(path))
    for table, column in (
        ("runs", "token_id"),
        ("tokens", "max_active_runs"),
        ("tokens", "queue_priority"),
        ("repos", "max_active_runs"),
        ("repos", "queue_priority"),
    ):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.execute("DELETE FROM schema_migrations WHERE version >= 8")
    conn.commit()
    conn.close()

    upgraded = Database(path)
    repo = upgraded.get_repo_by_name("legacy")
    assert repo["max_active_runs"] is None and repo["queue_priority"] == 0
    assert upgraded.get_run(run["id"])["token_id"] is None
    claimed = upgraded.claim_next_queued_run()
    assert claimed is not None and claimed["id"] == run["id"]
