"""Level 1 tests for 3C resource-aware multi-slot scheduler and cgroup v2 enforcement."""

from __future__ import annotations

import asyncio
import dataclasses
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
from act_ci.models import Principal, TriggerRunRequest
from act_ci.runner import RunnerWorker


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

    async def fake_cleanup_and_reset(slot_state, *, strict=False):
        return cleanup_should_succeed

    monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    monkeypatch.setattr(worker, "_cleanup_and_reset_slot", fake_cleanup_and_reset)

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

        monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
        monkeypatch.setattr(worker, "_invoke_act", fake_act)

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
