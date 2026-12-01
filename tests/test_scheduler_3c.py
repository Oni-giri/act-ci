"""Level 1 tests for 3C resource-aware multi-slot scheduler and cgroup v2 enforcement."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.cgroup_ctl import (
    MEASUREMENT_SOURCE_CGROUP_V2,
    CgroupCtlClient,
    CgroupCtlError,
    CgroupStats,
    read_host_available_ram_mb,
)
from act_ci.config import Settings, load_settings, validate_scheduler_settings
from act_ci.db import Database
from act_ci.models import Principal, TriggerRunRequest, ValidationApiError
from act_ci.runner import RunnerWorker
from act_ci.ui_routes import ADMIN_PRINCIPAL


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        check_live_host_ram=False,
        metrics_sample_interval_seconds=0.0,
    )
    return dataclasses.replace(base, **overrides)


def _setup_multi_slot_app(
    tmp_path: Path,
    *,
    num_slots: int = 2,
    ram_budget_mb: int = 8192,
    cpu_budget: float = 4.0,
    default_run_ram_mb: int = 4096,
    default_run_cpus: float = 2.0,
    max_skip_wait_seconds: int = 900,
    allow_dind_jobs: bool = True,
    **extra,
):
    hosts = tuple(f"unix:///tmp/fake-dind-{i}.sock" for i in range(num_slots))
    settings = _make_settings(
        tmp_path,
        docker_host=hosts[0],
        docker_hosts=hosts,
        ram_budget_mb=ram_budget_mb,
        cpu_budget=cpu_budget,
        default_run_ram_mb=default_run_ram_mb,
        default_run_cpus=default_run_cpus,
        max_skip_wait_seconds=max_skip_wait_seconds,
        allow_dind_jobs=allow_dind_jobs,
        **extra,
    )
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="app",
        git_url="https://github.com/example/app.git",
        credential_type="none",
    )
    _, op_token = svc.create_token(name="agent", role="operator")
    return app, op_token


def test_startup_validation_blocks_multi_slot_without_budgets(tmp_path: Path) -> None:
    # >1 slot without budgets must refuse to start
    s_bad = _make_settings(
        tmp_path,
        docker_hosts=("unix:///a.sock", "unix:///b.sock"),
        ram_budget_mb=None,
        cpu_budget=None,
    )
    with pytest.raises(RuntimeError, match="ACT_CI_RAM_BUDGET_MB and ACT_CI_CPU_BUDGET"):
        create_app(s_bad)

    # Setting only one budget must refuse to start
    s_half = _make_settings(tmp_path, ram_budget_mb=6144, cpu_budget=None)
    with pytest.raises(RuntimeError, match="must be set together"):
        validate_scheduler_settings(s_half)

    # Mismatched cgroup_ctl_dirs length must refuse to start
    s_ctl = _make_settings(
        tmp_path,
        docker_hosts=("unix:///a.sock", "unix:///b.sock"),
        cgroup_ctl_dirs=(tmp_path / "ctl0",),
        ram_budget_mb=6144,
        cpu_budget=4.0,
    )
    with pytest.raises(RuntimeError, match="ACT_CI_CGROUP_CTL_DIRS"):
        validate_scheduler_settings(s_ctl)

    # Single slot without budgets (0.1.x upgrade) starts cleanly with limits off
    s_legacy = _make_settings(tmp_path, ram_budget_mb=None, cpu_budget=None)
    app = create_app(s_legacy)
    assert app.state.settings.budgets_enabled is False
    assert len(app.state.worker.slots) == 1
    assert app.state.worker.slot.cache_dir == tmp_path / "data" / "slots" / "slot-0" / "act-cache"


def test_canonical_ram_examples_cpu_limits_and_exact_fit(tmp_path: Path) -> None:
    """Tests the 3 roadmap examples (8 GB budget: 2+4 runs, 2+8 waits, 10 rejected),
    plus CPU limits and exact-fit edge cases."""
    app, op_token = _setup_multi_slot_app(
        tmp_path,
        num_slots=3,
        ram_budget_mb=8192,
        cpu_budget=4.0,
    )
    db: Database = app.state.db
    hdrs = {"Authorization": f"Bearer {op_token}"}

    with TestClient(app) as client:
        # Example 3: 10 GB (> 8 GB budget) rejected immediately on request (422)
        r_too_big = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "app", "ref": "main", "ram_mb": 10240, "cpus": 1.0},
        )
        assert r_too_big.status_code == 422
        assert "exceeds server run budget" in r_too_big.json()["detail"]

        # CPU > budget also rejected immediately
        r_cpu_big = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "app", "ref": "main", "ram_mb": 1024, "cpus": 5.0},
        )
        assert r_cpu_big.status_code == 422
        assert "exceeds server CPU budget" in r_cpu_big.json()["detail"]

        # Queue 2 GB run, 8 GB run, and 4 GB run
        r_2g = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "app", "ref": "c1", "ram_mb": 2048, "cpus": 1.0},
        ).json()["id"]
        r_8g = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "app", "ref": "c2", "ram_mb": 8192, "cpus": 1.0},
        ).json()["id"]
        r_4g = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "app", "ref": "c3", "ram_mb": 4096, "cpus": 1.0},
        ).json()["id"]

        # First claim: 2 GB starts on slot-0
        c1 = db.claim_next_run(
            healthy_slots=("slot-0", "slot-1", "slot-2"),
            ram_budget_mb=8192,
            cpu_budget=4.0,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
        )
        assert c1 is not None and c1["id"] == r_2g and c1["assigned_slot"] == "slot-0"

        # Second claim: 8 GB waits (only 6 GB free), 4 GB skips ahead and starts on slot-1!
        c2 = db.claim_next_run(
            healthy_slots=("slot-0", "slot-1", "slot-2"),
            ram_budget_mb=8192,
            cpu_budget=4.0,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
        )
        assert c2 is not None and c2["id"] == r_4g and c2["assigned_slot"] == "slot-1"

        # 8 GB run explains why it is waiting!
        st_8g = client.get(f"/api/v1/runs/{r_8g}", headers=hdrs).json()
        assert st_8g["status"] == "queued"
        assert "Needs 8192 MB RAM; 2048 MB available" in (st_8g["wait_reason"] or "")

        # Exact-fit case: 2048 MB + 2.0 CPUs fits the exact remaining 2048 MB and 2.0 CPUs!
        r_exact = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "app", "ref": "c4", "ram_mb": 2048, "cpus": 2.0},
        ).json()["id"]
        c3 = db.claim_next_run(
            healthy_slots=("slot-0", "slot-1", "slot-2"),
            ram_budget_mb=8192,
            cpu_budget=4.0,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
        )
        assert c3 is not None and c3["id"] == r_exact and c3["assigned_slot"] == "slot-2"

        # Release slot-0 and slot-1, test CPU-only blocking (RAM fits, CPU doesn't)
        db.release_run_reservation(r_2g)
        db.release_run_reservation(r_4g)
        # r_exact still holds 2048 MB / 2.0 CPUs (remaining: 6144 MB / 2.0 CPUs)
        r_cpu_blocked = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={"repo": "app", "ref": "c5", "ram_mb": 1024, "cpus": 3.0},
        ).json()["id"]
        st_cpu = client.get(f"/api/v1/runs/{r_cpu_blocked}", headers=hdrs).json()
        assert "Needs 3 CPUs; 2 CPUs available" in (st_cpu["wait_reason"] or "")


def test_limit_precedence_request_workflow_repo_default(tmp_path: Path) -> None:
    app, op_token = _setup_multi_slot_app(
        tmp_path,
        ram_budget_mb=8192,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
    )
    svc = app.state.service
    repo = svc.create_repo_admin(
        name="custom",
        git_url="https://github.com/example/custom.git",
        credential_type="none",
        default_ram_mb=2048,
        default_cpus=1.5,
    )
    svc.set_workflow_resource_limit_admin(
        repo["id"], ".github/workflows/heavy.yml", ram_mb=6144, cpus=3.0
    )
    hdrs = {"Authorization": f"Bearer {op_token}"}

    with TestClient(app) as client:
        # 1. Server default (repo "app" has no repo/workflow limits)
        d_run = client.post(
            "/api/v1/runs", headers=hdrs, json={"repo": "app", "ref": "main"}
        ).json()
        assert d_run["resources"]["requested_ram_mb"] == 4096
        assert d_run["resources"]["requested_cpus"] == 2.0
        assert d_run["resources"]["ram_limit_source"] == "default"
        assert d_run["resources"]["cpu_limit_source"] == "default"

        # 2. Repo default
        r_run = client.post(
            "/api/v1/runs", headers=hdrs, json={"repo": "custom", "ref": "main"}
        ).json()
        assert r_run["resources"]["requested_ram_mb"] == 2048
        assert r_run["resources"]["requested_cpus"] == 1.5
        assert r_run["resources"]["ram_limit_source"] == "repo"
        assert r_run["resources"]["cpu_limit_source"] == "repo"

        # 3. Workflow override
        w_run = client.post(
            "/api/v1/runs",
            headers=hdrs,
            json={
                "repo": "custom",
                "ref": "main",
                "workflow": ".github/workflows/heavy.yml",
            },
        ).json()
        assert w_run["resources"]["requested_ram_mb"] == 6144
        assert w_run["resources"]["requested_cpus"] == 3.0
        assert w_run["resources"]["ram_limit_source"] == "workflow"
        assert w_run["resources"]["cpu_limit_source"] == "workflow"

        # 4. Request override (partial: overrides RAM via MCP, keeps workflow CPU!)
        mcp_resp = client.post(
            "/mcp",
            headers={**hdrs, "Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "trigger_run",
                    "arguments": {
                        "repo": "custom",
                        "ref": "main",
                        "workflow": ".github/workflows/heavy.yml",
                        "ram_mb": 1024,
                    },
                },
            },
        ).json()["result"]["structuredContent"]
        assert mcp_resp["resources"]["requested_ram_mb"] == 1024
        assert mcp_resp["resources"]["ram_limit_source"] == "request"
        assert mcp_resp["resources"]["requested_cpus"] == 3.0
        assert mcp_resp["resources"]["cpu_limit_source"] == "workflow"


def test_concurrent_workers_never_exceed_budget_share_slot_or_double_claim(tmp_path: Path) -> None:
    app, op_token = _setup_multi_slot_app(
        tmp_path,
        num_slots=4,
        ram_budget_mb=4096,
        cpu_budget=3.0,
    )
    db: Database = app.state.db
    principal = Principal(role="operator", token_id=1, token_name="agent", source="api")
    for i in range(12):
        app.state.service.trigger_run(
            principal,
            TriggerRunRequest(repo="app", ref=f"c{i}", ram_mb=1536, cpus=1.0),
        )

    slots = ("slot-0", "slot-1", "slot-2", "slot-3")

    def worker_claim(_: int):
        return db.claim_next_run(
            healthy_slots=slots,
            ram_budget_mb=4096,
            cpu_budget=3.0,
            default_run_ram_mb=1536,
            default_run_cpus=1.0,
            max_skip_wait_seconds=900,
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = [r for r in pool.map(worker_claim, range(12)) if r is not None]

    # Budget 4096 MB / 1536 MB = at most 2 runs can fit!
    assert len(results) == 2
    claimed_ids = [r["id"] for r in results]
    claimed_slots = [r["assigned_slot"] for r in results]
    assert len(set(claimed_ids)) == 2
    assert len(set(claimed_slots)) == 2
    active = db.list_active_reservations()
    assert sum(int(a["requested_ram_mb"]) for a in active) <= 4096
    assert sum(float(a["requested_cpus"]) for a in active) <= 3.0


def test_anti_starvation_saves_space_for_large_run(tmp_path: Path) -> None:
    app, op_token = _setup_multi_slot_app(
        tmp_path,
        num_slots=2,
        ram_budget_mb=6144,
        cpu_budget=4.0,
        max_skip_wait_seconds=900,
    )
    db: Database = app.state.db
    principal = Principal(role="operator", token_id=1, token_name="agent", source="api")

    r_small_running = app.state.service.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="s0", ram_mb=2048, cpus=1.0)
    )
    r_large = app.state.service.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="big", ram_mb=6144, cpus=2.0)
    )
    r_small_later = app.state.service.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="s1", ram_mb=1024, cpus=1.0)
    )

    # Start r_small_running (holds 2048 MB; 4096 MB free)
    t0 = datetime.now(timezone.utc)
    c0 = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=t0,
    )
    assert c0 is not None and c0["id"] == r_small_running.id

    # After MAX_SKIP_WAIT (900s+), r_small_later must NOT skip ahead of r_large!
    t_starved = t0 + timedelta(seconds=905)
    c_none = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=t_starved,
    )
    assert c_none is None

    reasons = db.explain_queued_runs(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=t_starved,
    )
    assert reasons[r_small_later.id] == f"Space is being saved for {r_large.id}"

    # Once r_small_running finishes & releases its reservation, r_large starts!
    db.release_run_reservation(r_small_running.id)
    c_big = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=t_starved,
    )
    assert c_big is not None and c_big["id"] == r_large.id


def test_docker_enabled_runs_never_overlap_with_other_runs(tmp_path: Path) -> None:
    app, _ = _setup_multi_slot_app(
        tmp_path,
        num_slots=2,
        ram_budget_mb=8192,
        cpu_budget=4.0,
        allow_dind_jobs=True,
    )
    svc = app.state.service
    db: Database = app.state.db
    svc.create_repo_admin(
        name="dind-repo",
        git_url="https://github.com/example/dind.git",
        credential_type="none",
        allow_dind=True,
    )
    principal = Principal(role="operator", token_id=1, token_name="agent", source="api")

    r_norm1 = svc.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="n1", ram_mb=1024, cpus=1.0)
    )
    r_dind = svc.trigger_run(
        principal, TriggerRunRequest(repo="dind-repo", ref="d1", ram_mb=1024, cpus=1.0)
    )
    r_norm2 = svc.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="n2", ram_mb=1024, cpus=1.0)
    )

    # Start r_norm1 -> occupies slot-0
    c1 = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert c1 is not None and c1["id"] == r_norm1.id

    # r_dind CANNOT start while r_norm1 is active; r_norm2 can skip ahead while under MAX_SKIP_WAIT
    reasons = db.explain_queued_runs(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert "Docker-enabled run needs the whole server" in reasons[r_dind.id]

    c2 = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert c2 is not None and c2["id"] == r_norm2.id

    # Drain both normal runs -> now r_dind starts!
    db.release_run_reservation(r_norm1.id)
    db.release_run_reservation(r_norm2.id)
    c_dind = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert c_dind is not None and c_dind["id"] == r_dind.id

    # While r_dind is running, NO new normal run may start even though slot-1 & RAM are free!
    r_norm3 = svc.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="n3", ram_mb=512, cpus=0.5)
    )
    c_blocked = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert c_blocked is None
    reasons2 = db.explain_queued_runs(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert f"Docker-enabled {r_dind.id}" in reasons2[r_norm3.id]

    # Once r_dind finishes cleanup & releases reservation, r_norm3 starts!
    db.release_run_reservation(r_dind.id)
    c3 = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=8192,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert c3 is not None and c3["id"] == r_norm3.id


def test_failed_cleanup_holds_reservation_until_slot_recovers_and_restart_cleans_up(
    tmp_path: Path, monkeypatch
) -> None:
    app, _ = _setup_multi_slot_app(
        tmp_path,
        num_slots=2,
        ram_budget_mb=6144,
        cpu_budget=4.0,
    )
    svc = app.state.service
    db: Database = app.state.db
    worker: RunnerWorker = app.state.worker
    principal = Principal(role="operator", token_id=1, token_name="agent", source="api")

    r1 = svc.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="c1", ram_mb=4096, cpus=2.0)
    )
    claimed = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
    )
    assert claimed is not None and claimed["id"] == r1.id

    async def fake_clone(*args, **kwargs):
        return "sha1111"

    async def fake_act(*args, **kwargs):
        return 0

    cleanup_should_succeed = False

    async def fake_cleanup_and_reset(slot_state):
        return cleanup_should_succeed

    async def fake_cleanup_before_run(slot=None, *, ignore_errors=True):
        return True

    monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    monkeypatch.setattr(worker, "_cleanup_and_reset_slot", fake_cleanup_and_reset)
    monkeypatch.setattr(worker, "_cleanup_slot_daemon_containers", fake_cleanup_before_run)

    asyncio.run(worker.execute_claimed_run(claimed))

    # Run finished "passed", BUT cleanup failed -> slot-0 unhealthy & 4096 MB STILL reserved!
    assert db.get_run(r1.id)["status"] == "passed"
    assert worker.slots[0].healthy is False
    assert worker.healthy_slot_ids() == ["slot-1"]
    active = db.list_active_reservations()
    assert len(active) == 1 and active[0]["run_id"] == r1.id

    # A 4096 MB run CANNOT start on slot-1 because only 2048 MB remains while slot-0 holds reservation!
    r2 = svc.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="c2", ram_mb=4096, cpus=2.0)
    )
    blocked = db.claim_next_run(
        healthy_slots=worker.healthy_slot_ids(),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
    )
    assert blocked is None

    # Once slot-0 recovers, reservation is released and r2 can start!
    cleanup_should_succeed = True
    asyncio.run(worker._recover_unhealthy_slots())
    assert worker.slots[0].healthy is True
    assert db.list_active_reservations() == []
    c2 = db.claim_next_run(
        healthy_slots=worker.healthy_slot_ids(),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
    )
    assert c2 is not None and c2["id"] == r2.id

    # Simulate unclean restart while r2 is running: startup recovers run as failed & releases reservation
    async def restart_cycle() -> None:
        await worker.start()
        await worker.stop()

    asyncio.run(restart_cycle())
    assert db.get_run(r2.id)["status"] == "failed"
    assert "interrupted by service restart" in (db.get_run(r2.id)["error_message"] or "")
    assert db.list_active_reservations() == []


def test_cgroup_ctl_fifo_protocol_and_oom_detection(tmp_path: Path, monkeypatch) -> None:
    """Tests real FIFO IPC with CgroupCtlClient + OOM run marking in RunnerWorker."""
    ctl_dir = tmp_path / "ctl-0"
    ctl_dir.mkdir()
    fifo = ctl_dir / "req.fifo"
    os.mkfifo(fifo)

    # Also verify non-blocking open fails fast with CgroupCtlError when no helper listens
    client_no_listener = CgroupCtlClient(ctl_dir, default_timeout=1.0)
    with pytest.raises(CgroupCtlError, match="not listening"):
        asyncio.run(client_no_listener.ping(timeout=0.5))

    commands_seen: list[list[str]] = []
    stop_helper = threading.Event()

    def fake_sidecar_helper() -> None:
        fd = os.open(str(fifo), os.O_RDWR)
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                while not stop_helper.is_set():
                    line = fh.readline()
                    if not line:
                        break
                    parts = line.strip().split()
                    if len(parts) < 2:
                        continue
                    req_id, cmd = parts[0], parts[1]
                    if cmd == "__stop__":
                        break
                    commands_seen.append(parts[1:])
                    resp_tmp = ctl_dir / f"resp.{req_id}.tmp"
                    resp_out = ctl_dir / f"resp.{req_id}"
                    if cmd == "stats":
                        resp_tmp.write_text(
                            "ok=1\nmemory_current=0\nmemory_peak=536870912\n"
                            "memory_max=536870912\nmemory_swap_max=0\ncpu_max=100000 100000\n"
                            "oom=1\noom_kill=2\ncpu_usage_usec=1450000\n",
                            encoding="utf-8",
                        )
                    else:
                        resp_tmp.write_text("ok=1\n", encoding="utf-8")
                    resp_tmp.rename(resp_out)
        finally:
            pass

    t = threading.Thread(target=fake_sidecar_helper, daemon=True)
    t.start()

    try:
        app, _ = _setup_multi_slot_app(
            tmp_path,
            num_slots=1,
            ram_budget_mb=2048,
            cpu_budget=2.0,
            default_run_ram_mb=1024,
            cgroup_ctl_dirs=(ctl_dir,),
        )
        svc = app.state.service
        db: Database = app.state.db
        worker: RunnerWorker = app.state.worker
        principal = Principal(role="operator", token_id=1, token_name="agent", source="api")

        run = svc.trigger_run(
            principal, TriggerRunRequest(repo="app", ref="main", ram_mb=512, cpus=1.0)
        )
        claimed = db.claim_next_run(
            healthy_slots=("slot-0",),
            ram_budget_mb=2048,
            cpu_budget=2.0,
            default_run_ram_mb=512,
            default_run_cpus=1.0,
            max_skip_wait_seconds=900,
        )
        assert claimed is not None

        async def fake_clone(*args, **kwargs):
            return "sha_oom"

        async def fake_act(*args, **kwargs):
            return 137

        async def fake_cleanup(slot=None, *, ignore_errors=True):
            return True

        monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
        monkeypatch.setattr(worker, "_invoke_act", fake_act)
        monkeypatch.setattr(worker, "_cleanup_slot_daemon_containers", fake_cleanup)

        asyncio.run(worker.execute_claimed_run(claimed))

        final = svc.get_run_status(principal, run.id)
        assert final.status == "failed"
        assert final.exit_code == 137
        assert final.error_message == "Out of memory (exceeded 512 MB limit)"
        assert final.resources is not None
        assert final.resources.oom_killed is True
        assert final.resources.sampled is False
        assert final.resources.measurement_source == MEASUREMENT_SOURCE_CGROUP_V2
        assert final.resources.peak_ram_bytes == 536870912
        assert final.resources.cpu_seconds == 1.45
        assert db.list_active_reservations() == []

        # Helper received reset -> configure -> stats -> reset!
        cmd_names = [c[0] for c in commands_seen]
        assert cmd_names == ["reset", "configure", "stats", "reset"]
        assert commands_seen[1] == ["configure", str(512 * 1024 * 1024), "100000", "100000"]
    finally:
        stop_helper.set()
        try:
            fd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
            os.write(fd, b"0000 __stop__\n")
            os.close(fd)
        except OSError:
            pass
        t.join(timeout=2.0)


def test_live_host_ram_check_and_meminfo_parser(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       8192000 kB\nMemFree:        1024000 kB\nMemAvailable:   2048000 kB\n",
        encoding="utf-8",
    )
    assert read_host_available_ram_mb(meminfo) == 2000

    app, _ = _setup_multi_slot_app(tmp_path, num_slots=2, ram_budget_mb=6144, cpu_budget=4.0)
    db: Database = app.state.db
    principal = Principal(role="operator", token_id=1, token_name="agent", source="api")
    r_big = app.state.service.trigger_run(
        principal, TriggerRunRequest(repo="app", ref="c1", ram_mb=4096, cpus=1.0)
    )

    # Only 1500 MB live host RAM available -> 4096 MB run waits even though budget is free!
    assert (
        db.claim_next_run(
            healthy_slots=("slot-0", "slot-1"),
            ram_budget_mb=6144,
            cpu_budget=4.0,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            live_available_ram_mb=1500,
        )
        is None
    )
    reasons = db.explain_queued_runs(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        live_available_ram_mb=1500,
    )
    assert "Waiting for host RAM (needs 4096 MB; 1500 MB free)" == reasons[r_big.id]

    # Once live host RAM is 5000 MB -> starts cleanly!
    claimed = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        live_available_ram_mb=5000,
    )
    assert claimed is not None and claimed["id"] == r_big.id


def test_migration7_and_pre_upgrade_queued_run_gets_server_defaults(tmp_path: Path) -> None:
    db_path = tmp_path / "v6.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (2, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (3, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (4, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (5, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (6, '2026-01-01T00:00:00Z');
        CREATE TABLE repos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            git_url TEXT NOT NULL,
            credential_type TEXT NOT NULL DEFAULT 'global',
            encrypted_credential TEXT NOT NULL DEFAULT '',
            default_image TEXT NOT NULL,
            timeout_seconds INTEGER NOT NULL DEFAULT 1800,
            allow_dind INTEGER NOT NULL DEFAULT 0,
            encrypted_secrets TEXT NOT NULL DEFAULT '',
            secret_keys_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO repos (name, git_url, default_image, created_at, updated_at)
        VALUES ('legacy', 'https://github.com/example/legacy.git', 'node:20', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        CREATE TABLE runs (
            id TEXT PRIMARY KEY,
            repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
            repo_name TEXT NOT NULL,
            requested_ref TEXT NOT NULL,
            commit_sha TEXT,
            workflow_path TEXT,
            event_name TEXT,
            is_private INTEGER NOT NULL DEFAULT 0,
            has_overlay INTEGER NOT NULL DEFAULT 0,
            has_replacement_workflow INTEGER NOT NULL DEFAULT 0,
            encrypted_payload TEXT NOT NULL DEFAULT '',
            callback_url TEXT,
            callback_status TEXT,
            status TEXT NOT NULL,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            exit_code INTEGER,
            error_message TEXT,
            triggered_by TEXT NOT NULL,
            run_group TEXT,
            replaced_by_run_id TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT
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
            oom_killed INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        INSERT INTO runs (id, repo_id, repo_name, requested_ref, status, triggered_by, created_at)
        VALUES ('run_preupgrade', 1, 'legacy', 'main', 'queued', 'admin-ui', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    claimed = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
    )
    assert claimed is not None and claimed["id"] == "run_preupgrade"
    assert claimed["requested_ram_mb"] == 4096
    assert claimed["requested_cpus"] == 2.0
    rr = db.get_run_resources("run_preupgrade")
    assert rr is not None and rr["reservation_active"] == 1 and rr["ram_limit_source"] == "default"


# =====================================================================
# Carbon Review #1 regression tests (config, validation, RBAC, races, UI)
# =====================================================================


def test_config_rejects_default_exceeding_budget_and_non_finite_cpu(
    tmp_path: Path,
) -> None:
    with pytest.raises(RuntimeError, match="ACT_CI_DEFAULT_RUN_RAM_MB"):
        validate_scheduler_settings(
            _make_settings(
                tmp_path, ram_budget_mb=2048, cpu_budget=4.0, default_run_ram_mb=4096
            )
        )
    with pytest.raises(RuntimeError, match="ACT_CI_DEFAULT_RUN_CPUS"):
        validate_scheduler_settings(
            _make_settings(
                tmp_path, ram_budget_mb=6144, cpu_budget=2.0, default_run_cpus=4.0
            )
        )
    with pytest.raises(RuntimeError, match="ACT_CI_CPU_BUDGET"):
        validate_scheduler_settings(
            _make_settings(tmp_path, ram_budget_mb=6144, cpu_budget=float("nan"))
        )
    with pytest.raises(RuntimeError, match="ACT_CI_DEFAULT_RUN_CPUS"):
        validate_scheduler_settings(
            _make_settings(
                tmp_path,
                ram_budget_mb=6144,
                cpu_budget=4.0,
                default_run_cpus=float("inf"),
            )
        )


def test_service_rejects_nan_inf_bool_and_over_budget_repo_workflow_limits(
    tmp_path: Path,
) -> None:
    app = create_app(_make_settings(tmp_path, ram_budget_mb=6144, cpu_budget=4.0))
    svc = app.state.service

    # NaN / Inf / bool / non-numeric rejected cleanly with ValidationApiError (422)
    for bad_cpu in (float("nan"), float("inf"), float("-inf"), True, "nan", "abc"):
        with pytest.raises(ValidationApiError):
            svc.create_repo_admin(
                name="bad-cpu-repo",
                git_url="https://github.com/example/bad.git",
                default_cpus=bad_cpu,  # type: ignore[arg-type]
            )
    with pytest.raises(ValidationApiError):
        svc.create_repo_admin(
            name="bad-ram-bool",
            git_url="https://github.com/example/bad.git",
            default_ram_mb=True,  # type: ignore[arg-type]
        )

    # Repo / workflow limits exceeding server budget rejected at config time
    with pytest.raises(ValidationApiError, match="exceeds server run budget"):
        svc.create_repo_admin(
            name="too-big-repo",
            git_url="https://github.com/example/big.git",
            default_ram_mb=8192,
        )
    with pytest.raises(ValidationApiError, match="exceeds server CPU budget"):
        svc.create_repo_admin(
            name="too-many-cpus",
            git_url="https://github.com/example/big.git",
            default_cpus=8.0,
        )

    repo = svc.create_repo_admin(
        name="good-repo",
        git_url="https://github.com/example/good.git",
        default_ram_mb=2048,
        default_cpus=2.0,
    )
    with pytest.raises(ValidationApiError, match="exceeds server run budget"):
        svc.set_workflow_resource_limit_admin(
            repo["id"], ".github/workflows/ci.yml", ram_mb=8192
        )
    with pytest.raises(ValidationApiError, match="At least one"):
        svc.set_workflow_resource_limit_admin(
            repo["id"], ".github/workflows/ci.yml", ram_mb=None, cpus=None
        )

    # Clearing ONLY default_ram_mb while preserving default_cpus
    updated = svc.update_repo_admin(
        repo["id"],
        name="good-repo",
        git_url="https://github.com/example/good.git",
        credential_type="global",
        default_ram_mb=None,
    )
    assert updated["default_ram_mb"] is None
    assert updated["default_cpus"] == 2.0


def test_partial_limit_precedence_workflow_delete_and_replacement_workflow(
    tmp_path: Path,
) -> None:
    app = create_app(
        _make_settings(
            tmp_path,
            ram_budget_mb=6144,
            cpu_budget=4.0,
            default_run_ram_mb=1024,
            default_run_cpus=1.0,
        )
    )
    svc = app.state.service
    repo = svc.create_repo_admin(
        name="partial-repo",
        git_url="https://github.com/example/partial.git",
        default_ram_mb=2048,
        default_cpus=2.5,
    )
    # Workflow overrides RAM only; CPU must fall back to repo default (2.5)
    svc.set_workflow_resource_limit_admin(
        repo["id"], ".github/workflows/heavy.yml", ram_mb=5120, cpus=None
    )
    r_wf = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(
            repo="partial-repo",
            ref="main",
            workflow="./.github/workflows/heavy.yml",
        ),
    )
    assert r_wf.resources is not None
    assert r_wf.resources.requested_ram_mb == 5120
    assert r_wf.resources.ram_limit_source == "workflow"
    assert r_wf.resources.requested_cpus == 2.5
    assert r_wf.resources.cpu_limit_source == "repo"

    # replacement_workflow ignores stored workflow_path limit and falls back to repo
    r_repl = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(
            repo="partial-repo",
            ref="main",
            workflow=".github/workflows/heavy.yml",
            replacement_workflow="name: Adhoc\non: [push]\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        ),
    )
    assert r_repl.resources is not None
    assert r_repl.resources.requested_ram_mb == 2048
    assert r_repl.resources.ram_limit_source == "repo"

    # Deleting workflow limit reverts back to repo
    assert svc.delete_workflow_resource_limit_admin(repo["id"], ".github/workflows/heavy.yml")
    r_after = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(
            repo="partial-repo",
            ref="main",
            workflow=".github/workflows/heavy.yml",
        ),
    )
    assert r_after.resources is not None
    assert r_after.resources.requested_ram_mb == 2048
    assert r_after.resources.ram_limit_source == "repo"


def test_viewer_private_run_redaction_for_3c_fields_and_blockers(
    tmp_path: Path,
) -> None:
    app = create_app(
        _make_settings(
            tmp_path,
            docker_hosts=("unix:///tmp/s0.sock", "unix:///tmp/s1.sock"),
            ram_budget_mb=6144,
            cpu_budget=4.0,
            allow_dind_jobs=True,
        )
    )
    svc = app.state.service
    db: Database = app.state.db
    dind_repo = svc.create_repo_admin(
        name="sec-dind",
        git_url="https://github.com/example/sec-dind.git",
        allow_dind=True,
    )
    svc.set_workflow_resource_limit_admin(
        dind_repo["id"], ".github/workflows/secret.yml", ram_mb=2048, cpus=2.0
    )
    svc.create_repo_admin(
        name="pub-repo",
        git_url="https://github.com/example/pub.git",
        allow_dind=False,
    )
    _, op_tok = svc.create_token(name="op", role="operator")
    _, vw_tok = svc.create_token(name="vw", role="viewer")

    client = TestClient(app)
    op_h = {"Authorization": f"Bearer {op_tok}"}
    vw_h = {"Authorization": f"Bearer {vw_tok}"}

    # Trigger a private DinD run and claim it so it holds the server
    r_priv_dind = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(
            repo="sec-dind",
            ref="main",
            workflow=".github/workflows/secret.yml",
            group="cve-2026-secret",
            private=True,
        ),
    )
    claimed = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert claimed is not None and claimed["id"] == r_priv_dind.id
    db.upsert_run_resources(
        r_priv_dind.id,
        slot_id="slot-0",
        peak_ram_bytes=256 * 1024 * 1024,
        cpu_seconds=4.2,
        measurement_source="cgroup_v2",
        oom_killed=True,
    )

    # Queue a private run AND a public run behind the active private DinD run
    r_priv_q = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(
            repo="sec-dind",
            ref="main",
            workflow=".github/workflows/secret.yml",
            group="secret-branch-pr-99",
            private=True,
        ),
    )
    r_pub_q = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(repo="pub-repo", ref="main", private=False, ram_mb=1024, cpus=1.0),
    )

    # Viewer inspecting private queued run gets NO resources, NO wait_reason, NO group, NO workflow
    resp_vw_priv = client.get(f"/api/v1/runs/{r_priv_q.id}", headers=vw_h)
    assert resp_vw_priv.status_code == 200
    body_vw_priv = resp_vw_priv.json()
    assert body_vw_priv["private"] is True
    assert body_vw_priv["resources"] is None
    assert body_vw_priv["wait_reason"] is None
    assert body_vw_priv["group"] is None
    assert body_vw_priv["workflow"] is None

    # Viewer inspecting private active run gets NO resources / oom_killed / slot_id / group
    resp_vw_active = client.get(f"/api/v1/runs/{r_priv_dind.id}", headers=vw_h)
    assert resp_vw_active.status_code == 200
    body_vw_active = resp_vw_active.json()
    assert body_vw_active["resources"] is None
    assert body_vw_active["group"] is None

    # Viewer inspecting PUBLIC queued run blocked by PRIVATE DinD run does NOT see private run's ID
    resp_vw_pub = client.get(f"/api/v1/runs/{r_pub_q.id}", headers=vw_h)
    assert resp_vw_pub.status_code == 200
    vw_pub_reason = resp_vw_pub.json()["wait_reason"]
    assert vw_pub_reason is not None
    assert r_priv_dind.id not in vw_pub_reason
    assert "Docker-enabled run" in vw_pub_reason

    # Operator inspecting the same PUBLIC run DOES see the blocking run ID
    resp_op_pub = client.get(f"/api/v1/runs/{r_pub_q.id}", headers=op_h)
    assert resp_op_pub.status_code == 200
    assert r_priv_dind.id in resp_op_pub.json()["wait_reason"]

    # MCP get_run_status for viewer on private run also strips resources, wait_reason, and group
    mcp_resp = client.post(
        "/mcp",
        headers={**vw_h, "Accept": "application/json"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_run_status", "arguments": {"run_id": r_priv_q.id}},
        },
    )
    assert mcp_resp.status_code == 200
    mcp_payload = json.loads(mcp_resp.json()["result"]["content"][0]["text"])
    assert "resources" not in mcp_payload
    assert "wait_reason" not in mcp_payload
    assert "group" not in mcp_payload


def test_allow_dind_not_shadowed_and_dind_anti_starvation(tmp_path: Path) -> None:
    app = create_app(
        _make_settings(
            tmp_path,
            ram_budget_mb=6144,
            cpu_budget=4.0,
            max_skip_wait_seconds=900,
            allow_dind_jobs=True,
        )
    )
    svc = app.state.service
    db: Database = app.state.db
    svc.create_repo_admin(
        name="norm", git_url="https://github.com/example/norm.git", allow_dind=False
    )
    dind_repo = svc.create_repo_admin(
        name="dind", git_url="https://github.com/example/dind.git", allow_dind=True
    )

    r1 = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="norm", ref="main", ram_mb=1024, cpus=1.0)
    )
    # Create a DinD run directly with rr.allow_dind=0 (testing repo_allow_dind fallback isn't shadowed!)
    r_dind = db.create_run(
        repo_id=dind_repo["id"],
        repo_name="dind",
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
    db.upsert_run_resources(r_dind["id"], requested_ram_mb=1024, requested_cpus=1.0, allow_dind=False)
    r2 = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="norm", ref="main", ram_mb=1024, cpus=1.0)
    )

    c1 = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert c1 is not None and c1["id"] == r1.id

    # Before 900s: r_dind is recognized as DinD despite rr.allow_dind=0, so r2 skips ahead
    c2 = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
    )
    assert c2 is not None and c2["id"] == r2.id
    db.release_run_reservation(r2.id)

    # Queue r3; after 900s wait on r_dind, r3 must NOT skip ahead (server drains for DinD!)
    r3 = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="norm", ref="main", ram_mb=1024, cpus=1.0)
    )
    future = datetime.now(timezone.utc) + timedelta(seconds=950)
    c_starve = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
        now_dt=future,
    )
    assert c_starve is None

    reasons = db.explain_queued_runs(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        allow_dind_jobs_enabled=True,
        now_dt=future,
    )
    assert f"Space is being saved for {r_dind['id']}" == reasons[r3.id]


def test_anti_starvation_does_not_deadlock_on_idle_or_overbudget_queued_run(
    tmp_path: Path,
) -> None:
    app = create_app(
        _make_settings(
            tmp_path,
            ram_budget_mb=6144,
            cpu_budget=4.0,
            max_skip_wait_seconds=60,
        )
    )
    svc = app.state.service
    db: Database = app.state.db
    repo = svc.create_repo_admin(name="r", git_url="https://github.com/example/r.git")

    # Simulate an old queued run that exceeds server budget after a budget downgrade
    r_oversize = db.create_run(
        repo_id=repo["id"],
        repo_name="r",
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
    db.upsert_run_resources(r_oversize["id"], requested_ram_mb=8192, requested_cpus=2.0)

    r_small = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="r", ref="main", ram_mb=1024, cpus=1.0)
    )
    future = datetime.now(timezone.utc) + timedelta(seconds=120)

    # Even after > max_skip_wait_seconds, oversized run must NOT wedge r_small
    reasons = db.explain_queued_runs(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=60,
        now_dt=future,
    )
    assert "exceeds 6144 MB server budget" in reasons[r_oversize["id"]]
    assert reasons[r_small.id] == "Ready to start"

    c_small = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=60,
        now_dt=future,
    )
    assert c_small is not None and c_small["id"] == r_small.id
    db.release_run_reservation(r_small.id)

    # Idle server + live host RAM check: big run (4096 MB) blocked when only 2048 MB host RAM free,
    # must NOT deadlock a 1024 MB run behind it even after max_skip_wait_seconds!
    r_big = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="r", ref="main", ram_mb=4096, cpus=1.0)
    )
    r_tiny = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="r", ref="main", ram_mb=1024, cpus=1.0)
    )
    c_tiny = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=60,
        live_available_ram_mb=2048,
        now_dt=future,
    )
    assert c_tiny is not None and c_tiny["id"] == r_tiny.id
    assert db.get_run(r_big.id)["status"] == "queued"


def test_cancel_run_unblocks_starved_queue_and_cancel_outdated_holds_reservation(
    tmp_path: Path,
) -> None:
    app = create_app(
        _make_settings(
            tmp_path,
            ram_budget_mb=6144,
            cpu_budget=4.0,
            max_skip_wait_seconds=60,
        )
    )
    svc = app.state.service
    db: Database = app.state.db
    svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")

    r1 = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(repo="app", ref="main", group="pr-1", ram_mb=2048, cpus=1.0),
    )
    r_starved = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main", ram_mb=5120, cpus=1.0)
    )
    r_small = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main", ram_mb=1024, cpus=1.0)
    )

    c1 = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=60,
    )
    assert c1 is not None and c1["id"] == r1.id

    future = datetime.now(timezone.utc) + timedelta(seconds=120)
    assert (
        db.claim_next_run(
            healthy_slots=("slot-0", "slot-1"),
            ram_budget_mb=6144,
            cpu_budget=4.0,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=60,
            now_dt=future,
        )
        is None
    )

    # Cancelling the starved queued run immediately unblocks r_small
    svc.cancel_run(ADMIN_PRINCIPAL, r_starved.id)
    c_small = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=60,
        now_dt=future,
    )
    assert c_small is not None and c_small["id"] == r_small.id
    db.release_run_reservation(r_small.id)

    # cancel_outdated on running r1 sets cancel_requested=1 but MUST keep r1's reservation active
    r_new = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(
            repo="app",
            ref="main",
            group="pr-1",
            cancel_outdated=True,
            ram_mb=5120,
            cpus=1.0,
        ),
    )
    assert db.get_run(r1.id)["cancel_requested"] == 1
    assert any(a["run_id"] == r1.id for a in db.list_active_reservations())
    # r_new cannot claim 5120 MB while r1 still holds 2048 MB
    assert (
        db.claim_next_run(
            healthy_slots=("slot-0", "slot-1"),
            ram_budget_mb=6144,
            cpu_budget=4.0,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=60,
        )
        is None
    )
    # Releasing r1's reservation after cleanup lets r_new claim immediately
    db.release_run_reservation(r1.id)
    c_new = db.claim_next_run(
        healthy_slots=("slot-0", "slot-1"),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=60,
    )
    assert c_new is not None and c_new["id"] == r_new.id


@pytest.mark.asyncio
async def test_slow_callback_does_not_block_or_clobber_next_slot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify slow callback delivery for run 1 does not race with or clobber run 2 on the same slot."""
    settings = _make_settings(
        tmp_path,
        docker_hosts=("unix:///tmp/slot0.sock",),
        ram_budget_mb=4096,
        cpu_budget=2.0,
        default_run_ram_mb=1024,
        default_run_cpus=1.0,
        allow_loopback_callbacks=True,
        enable_worker=True,
    )
    app = create_app(settings)
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    svc.create_repo_admin(name="cb-repo", git_url="https://github.com/example/cb.git")

    cb1_started = asyncio.Event()
    cb1_release = asyncio.Event()
    run2_started = asyncio.Event()
    run2_release = asyncio.Event()
    delivered: list[str] = []

    async def fake_cleanup(slot=None, ignore_errors=True):
        return True

    async def fake_clone(*, run_id, **kwargs):
        if run_id == r2.id:
            run2_started.set()
            await run2_release.wait()
        return "abc123"

    async def fake_invoke(*args, **kwargs):
        return 0

    async def fake_deliver(callback_url, run_id, status):
        if run_id == r1.id:
            cb1_started.set()
            await cb1_release.wait()
        delivered.append(run_id)

    monkeypatch.setattr(worker, "_cleanup_slot_daemon_containers", fake_cleanup)
    monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
    monkeypatch.setattr(worker, "_invoke_act", fake_invoke)
    monkeypatch.setattr(worker, "_deliver_callback", fake_deliver)

    r1 = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(
            repo="cb-repo",
            ref="main",
            callback_url="http://127.0.0.1:9999/cb",
        ),
    )
    r2 = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(repo="cb-repo", ref="main"),
    )

    await worker.start()
    try:
        await asyncio.wait_for(cb1_started.wait(), timeout=5.0)
        # Run 2 MUST start on slot-0 even while Run 1's HTTP callback is still in flight!
        await asyncio.wait_for(run2_started.wait(), timeout=5.0)
        assert worker.slots[0].active_run_id == r2.id
        assert worker.slots[0].task is not None

        # Finish Run 1's callback while Run 2 is active — must NOT clobber slot-0 state!
        cb1_release.set()
        await asyncio.sleep(0.1)
        assert worker.slots[0].active_run_id == r2.id
        assert worker.slots[0].task is not None

        run2_release.set()
        for _ in range(50):
            if svc.get_run_status(ADMIN_PRINCIPAL, r2.id).status == "passed":
                break
            await asyncio.sleep(0.05)
        assert svc.get_run_status(ADMIN_PRINCIPAL, r1.id).status == "passed"
        assert svc.get_run_status(ADMIN_PRINCIPAL, r2.id).status == "passed"
        assert r1.id in delivered
    finally:
        await worker.stop()


def test_upsert_run_resources_preserves_cgroup_v2_source(tmp_path: Path) -> None:
    db = Database(tmp_path / "cg.db")
    repo = db.create_repo(
        name="r",
        git_url="https://github.com/example/r.git",
        credential_type="none",
        encrypted_credential="",
        default_image="node:20",
        timeout_seconds=60,
        encrypted_secrets="",
        secret_keys_json="[]",
    )
    run = db.create_run(
        repo_id=repo["id"],
        repo_name="r",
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
    db.upsert_run_resources(
        run["id"],
        peak_ram_bytes=123456,
        measurement_source="cgroup_v2",
    )
    # Late sampled update must not downgrade measurement_source
    db.upsert_run_resources(
        run["id"],
        sample_count=3,
        measurement_source="sampled_docker_stats",
    )
    rr = db.get_run_resources(run["id"])
    assert rr is not None
    assert rr["measurement_source"] == "cgroup_v2"


def test_cgroup_ctl_rejects_bad_arguments_and_non_finite_cpus(tmp_path: Path) -> None:
    ctl = CgroupCtlClient(tmp_path)
    with pytest.raises(CgroupCtlError):
        ctl._call_sync()
    with pytest.raises(CgroupCtlError):
        ctl._call_sync("ping\nconfigure 1 1 1")
    with pytest.raises(CgroupCtlError):
        asyncio.run(ctl.configure(ram_mb=512, cpus=float("nan")))
    with pytest.raises(CgroupCtlError):
        asyncio.run(ctl.configure(ram_mb=512, cpus=True))  # type: ignore[arg-type]


def test_artifact_server_port_distinct_per_slot(tmp_path: Path) -> None:
    app = create_app(
        _make_settings(
            tmp_path,
            docker_hosts=("unix:///tmp/slot0.sock", "unix:///tmp/slot1.sock"),
            ram_budget_mb=6144,
            cpu_budget=4.0,
        )
    )
    worker: RunnerWorker = app.state.worker
    cmd0 = worker.build_act_command(
        default_image="node:20",
        event_name="push",
        workflow_arg=None,
        workspace_dir=tmp_path / "ws0",
        secret_file=tmp_path / "s0",
        artifact_dir=tmp_path / "art0",
        slot=worker.slots[0].slot,
    )
    cmd1 = worker.build_act_command(
        default_image="node:20",
        event_name="push",
        workflow_arg=None,
        workspace_dir=tmp_path / "ws1",
        secret_file=tmp_path / "s1",
        artifact_dir=tmp_path / "art1",
        slot=worker.slots[1].slot,
    )
    idx0 = cmd0.index("--artifact-server-port")
    idx1 = cmd1.index("--artifact-server-port")
    assert cmd0[idx0 + 1] != cmd1[idx1 + 1]


def test_ui_runs_and_run_detail_live_3c_fields(tmp_path: Path) -> None:
    app = create_app(
        _make_settings(tmp_path, ram_budget_mb=6144, cpu_budget=4.0)
    )
    svc = app.state.service
    db: Database = app.state.db
    svc.create_repo_admin(name="ui-repo", git_url="https://github.com/example/ui.git")

    r_run = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(repo="ui-repo", ref="main", ram_mb=4096, cpus=2.0, group="pr-7"),
    )
    r_wait = svc.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(repo="ui-repo", ref="main", ram_mb=4096, cpus=2.0),
    )
    claimed = db.claim_next_run(
        healthy_slots=("slot-1",),
        ram_budget_mb=6144,
        cpu_budget=4.0,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
    )
    assert claimed is not None and claimed["id"] == r_run.id
    db.upsert_run_resources(
        r_run.id,
        slot_id="slot-1",
        peak_ram_bytes=512 * 1024 * 1024,
        cpu_seconds=9.5,
        measurement_source="cgroup_v2",
        oom_killed=True,
    )

    client = TestClient(app)
    runs_html = client.get("/runs").text
    assert "Needs 4096 MB RAM; 2048 MB available" in runs_html
    assert f'data-href="/runs/{r_run.id}"' in runs_html

    detail_html = client.get(f"/runs/{r_run.id}").text
    assert "slot-1" in detail_html
    assert "Measured (cgroup v2)" in detail_html
    assert "OOM killed" in detail_html
    assert "4096 MB" in detail_html
    assert "2 CPU" in detail_html
    assert 'name="ram_mb" value="4096"' in detail_html
    assert 'name="group" value="pr-7"' in detail_html

    live_json = client.get(f"/runs/{r_run.id}/live").json()
    assert live_json["run"]["resources"]["slot_id"] == "slot-1"
    assert live_json["run"]["resources"]["sampled"] is False
    assert live_json["run"]["resources"]["oom_killed"] is True
    assert live_json["run"]["resources"]["requested_ram_mb"] == 4096

    # Queued run detail page renders pending slot (not hardcoded slot-0) and wait reason
    wait_html = client.get(f"/runs/{r_wait.id}").text
    assert "pending slot" in wait_html
    assert "Needs 4096 MB RAM; 2048 MB available" in wait_html


def test_review2_polish_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Non-integer float ram_mb rejected with ValidationApiError (not silently truncated or OverflowError)
    app = create_app(_make_settings(tmp_path, ram_budget_mb=6144, cpu_budget=4.0))
    svc = app.state.service
    for bad_ram in (128.9, float("inf"), float("nan")):
        with pytest.raises(ValidationApiError):
            svc.create_repo_admin(
                name="bad-ram-float",
                git_url="https://github.com/example/bad.git",
                default_ram_mb=bad_ram,  # type: ignore[arg-type]
            )

    # 2) ACT_CI_CGROUP_CTL_DIRS="/ctl0," for 2 hosts preserves (Path('/ctl0'), None)
    monkeypatch.setenv("ACT_CI_DOCKER_HOSTS", "unix:///a.sock,unix:///b.sock")
    monkeypatch.setenv("ACT_CI_CGROUP_CTL_DIRS", "/var/run/actci-ctl-0,")
    monkeypatch.setenv("ACT_CI_RAM_BUDGET_MB", "6144")
    monkeypatch.setenv("ACT_CI_CPU_BUDGET", "4")
    loaded = load_settings()
    assert loaded.cgroup_ctl_dirs == (Path("/var/run/actci-ctl-0"), None)
    validate_scheduler_settings(loaded)

    # 3) Cancelled _deliver_callback releases claim back to NULL so retry is possible
    repo = svc.create_repo_admin(name="r-cb", git_url="https://github.com/example/r-cb.git")
    run = app.state.db.create_run(
        repo_id=repo["id"],
        repo_name="r-cb",
        requested_ref="main",
        workflow_path=None,
        event_name=None,
        is_private=False,
        has_overlay=False,
        has_replacement_workflow=False,
        encrypted_payload="",
        callback_url="http://127.0.0.1:9999/hook",
        triggered_by="admin-ui",
    )
    app.state.db.finish_run(run["id"], status="passed", exit_code=0)

    async def _cancel_during_callback() -> None:
        worker: RunnerWorker = app.state.worker
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        async def slow_getaddrinfo(*args, **kwargs):
            started.set()
            await asyncio.sleep(30)

        monkeypatch.setattr(loop, "getaddrinfo", slow_getaddrinfo)
        task = asyncio.create_task(
            worker._deliver_callback("http://127.0.0.1:9999/hook", run["id"], "passed")
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert app.state.db.get_run(run["id"])["callback_status"] == "sending"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    app2 = create_app(
        _make_settings(
            tmp_path / "cb2",
            ram_budget_mb=6144,
            cpu_budget=4.0,
            allow_loopback_callbacks=True,
        )
    )
    app2.state.db = app.state.db
    app2.state.worker.db = app.state.db
    app = app2
    asyncio.run(_cancel_during_callback())
    assert app.state.db.get_run(run["id"])["callback_status"] is None
    assert any(item["id"] == run["id"] for item in app.state.db.list_runs_needing_callback())
