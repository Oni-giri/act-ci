"""Level 1 tests for step durations and peak RAM per container (ACT-29)."""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import load_settings
from act_ci.db import Database
from act_ci.metrics import DockerStatsSampler, SampledRunMetrics
from act_ci.models import Principal, TriggerRunRequest

GB = 1024 * 1024 * 1024
MB = 1024 * 1024
OPERATOR = Principal(role="operator", token_id=1, token_name="op", source="api")


def _stats(usage: int, inactive_file: int = 0, cpu_ns: int = 1_000_000_000) -> dict:
    return {
        "memory_stats": {"usage": usage, "stats": {"inactive_file": inactive_file}},
        "cpu_stats": {
            "cpu_usage": {"total_usage": cpu_ns},
            "system_cpu_usage": 10_000_000_000,
            "online_cpus": 2,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": cpu_ns // 2},
            "system_cpu_usage": 8_000_000_000,
        },
    }


def test_record_tick_keeps_peak_ram_per_container() -> None:
    m = SampledRunMetrics()
    info = {"a": ("act-CI-build", "node:20"), "b": ("postgres-svc", "postgres:16")}
    m.record_tick([("a", 300 * MB, 50.0, 1), ("b", 100 * MB, 10.0, 1)], info)
    m.record_tick([("a", 200 * MB, 80.0, 2), ("b", 400 * MB, 5.0, 2)], info)
    assert m.peak_ram_bytes == 600 * MB  # whole-slot peak, per tick
    a, b = m.containers["a"], m.containers["b"]
    assert (a.name, a.image, a.peak_ram_bytes, a.peak_cpu_percent) == (
        "act-CI-build",
        "node:20",
        300 * MB,
        80.0,
    )
    assert (b.name, b.image, b.peak_ram_bytes, b.peak_cpu_percent) == (
        "postgres-svc",
        "postgres:16",
        400 * MB,
        10.0,
    )


def test_sampler_reads_container_names_and_leaves_out_page_cache() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(
                200,
                json=[
                    {"Id": "c1", "Names": ["/act-CI-test-1"], "Image": "catthehacker/ubuntu:act-22.04"},
                    {"Id": "c2abcdef0123456789"},
                ],
            )
        if request.url.path == "/containers/c1/stats":
            return httpx.Response(200, json=_stats(900 * MB, inactive_file=600 * MB))
        return httpx.Response(200, json=_stats(50 * MB))

    sampler = DockerStatsSampler(
        "unix:///unused.sock",
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://docker"
        ),
    )

    async def _run() -> SampledRunMetrics:
        async with sampler._make_client() as client:
            assert await sampler.sample_once(client)
        return sampler.metrics

    metrics = asyncio.run(_run())
    assert metrics.containers["c1"].name == "act-CI-test-1"
    assert metrics.containers["c1"].image == "catthehacker/ubuntu:act-22.04"
    assert metrics.containers["c1"].peak_ram_bytes == 300 * MB
    assert metrics.containers["c2abcdef0123456789"].name == "c2abcdef0123"


def _run_with_steps_and_peaks(app) -> str:
    svc = app.state.service
    db = app.state.db
    svc.create_repo_admin(
        name="ram-app",
        git_url="https://github.com/example/ram-app.git",
        credential_type="none",
        secrets_dict={"TOKEN": "supersecretvalue123"},
    )
    run = svc.trigger_run(OPERATOR, TriggerRunRequest(repo="ram-app", ref="main"))
    assert db.claim_next_queued_run() is not None
    step = dict(run_id=run.id, job_id="test", job_name="Test")
    db.upsert_step_log(
        **step, step_id="1", step_name="Install", append_text="a\n",
        timestamp="2026-12-01T10:00:00Z",
    )
    db.upsert_step_log(
        **step, step_id="1", step_name="Install", status="passed", exit_code=0,
        timestamp="2026-12-01T10:03:05+00:00",
    )
    db.upsert_step_log(
        **step, step_id="2", step_name="Quick", status="passed", exit_code=0,
        timestamp="2026-12-01T10:03:05Z",
    )
    db.upsert_step_log(
        **step, step_id="3", step_name="Browser tests", append_text="running\n",
        timestamp="2026-12-01T10:03:06Z",
    )
    # A cgroup v2 run: the cgroup peak counts page cache, the sampled peak doesn't.
    db.upsert_run_resources(
        run.id,
        slot_id="slot-0",
        peak_ram_bytes=int(6.7 * GB),
        sample_count=40,
        measurement_source="cgroup_v2",
    )
    db.record_sampled_peaks(
        run.id,
        sampled_peak_ram_bytes=2 * GB,
        containers=[
            {"container_id": "c1", "name": "act-CI-test-supersecretvalue123", "image": "node:20",
             "peak_ram_bytes": 512 * MB, "peak_cpu_percent": 120.0},
            {"container_id": "c2", "name": "chromium", "image": "browser:1",
             "peak_ram_bytes": int(1.5 * GB), "peak_cpu_percent": 250.0},
        ],
    )
    # A later, lower sample never lowers a recorded peak.
    db.record_sampled_peaks(
        run.id,
        sampled_peak_ram_bytes=GB,
        containers=[{"container_id": "c2", "name": "chromium", "image": "browser:1",
                     "peak_ram_bytes": 100 * MB, "peak_cpu_percent": 1.0}],
    )
    return run.id


def test_api_and_mcp_return_step_durations_and_container_peaks(app_instance, client: TestClient) -> None:
    run_id = _run_with_steps_and_peaks(app_instance)
    _, token = app_instance.state.service.create_token(name="op", role="operator")
    headers = {"Authorization": f"Bearer {token}"}

    logs = client.get(f"/api/v1/runs/{run_id}/logs", headers=headers).json()
    steps = logs["jobs"][0]["steps"]
    assert [s["duration_seconds"] for s in steps] == [185.0, 0.0, None]

    res = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()["resources"]
    assert res["measurement_source"] == "cgroup_v2"
    assert res["peak_ram_bytes"] == int(6.7 * GB)
    assert res["sampled_peak_ram_bytes"] == 2 * GB
    assert res["containers"] == [
        {"name": "chromium", "image": "browser:1", "peak_ram_bytes": int(1.5 * GB),
         "peak_cpu_percent": 250.0},
        {"name": "act-CI-test-***", "image": "node:20", "peak_ram_bytes": 512 * MB,
         "peak_cpu_percent": 120.0},
    ]

    rpc = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_run_status", "arguments": {"run_id": run_id}},
    }
    mcp = client.post("/mcp", json=rpc, headers=headers).json()["result"]["structuredContent"]
    assert mcp["resources"]["sampled_peak_ram_bytes"] == 2 * GB
    assert mcp["resources"]["containers"][0]["name"] == "chromium"

    rpc["params"] = {"name": "get_run_log", "arguments": {"run_id": run_id}}
    mcp_logs = client.post("/mcp", json=rpc, headers=headers).json()["result"]["structuredContent"]
    assert mcp_logs["jobs"][0]["steps"][0]["duration_seconds"] == 185.0

    details = client.get(f"/admin/api/runs/{run_id}").json()
    assert details["run"]["resources"]["containers"][0]["name"] == "chromium"
    assert details["jobs"][0]["steps"][0]["duration_seconds"] == 185.0


def test_run_details_give_step_durations_and_both_ram_peaks(app_instance, client: TestClient) -> None:
    """What the run page shows: step durations, the sampled and the cgroup RAM peaks (labelled
    by the React app, frontend/src/pages/runs/RunParts.tsx), and masked container names."""
    run_id = _run_with_steps_and_peaks(app_instance)
    resp = client.get(f"/admin/api/runs/{run_id}")
    data = resp.json()
    steps = data["jobs"][0]["steps"]
    assert [s["duration_seconds"] for s in steps] == [185.0, 0.0, None]  # the last still runs

    res = data["run"]["resources"]
    assert res["measurement_source"] == "cgroup_v2"
    assert (res["sampled_peak_ram_bytes"], res["peak_ram_bytes"]) == (2 * GB, int(6.7 * GB))
    assert [(c["name"], c["peak_ram_bytes"]) for c in res["containers"]] == [
        ("chromium", int(1.5 * GB)), ("act-CI-test-***", 512 * MB),
    ]
    assert "supersecretvalue123" not in resp.text


def test_container_peaks_hidden_from_viewers_on_private_runs(app_instance, client: TestClient) -> None:
    svc = app_instance.state.service
    db = app_instance.state.db
    svc.create_repo_admin(
        name="priv", git_url="https://github.com/example/priv.git", credential_type="none"
    )
    run = svc.trigger_run(OPERATOR, TriggerRunRequest(repo="priv", ref="main", private=True))
    db.upsert_run_resources(run.id, slot_id="slot-0")
    db.record_sampled_peaks(
        run.id,
        sampled_peak_ram_bytes=GB,
        containers=[{"container_id": "c1", "name": "secret-job", "image": "x",
                     "peak_ram_bytes": GB, "peak_cpu_percent": 1.0}],
    )
    _, viewer = svc.create_token(name="v", role="viewer")
    body = client.get(f"/api/v1/runs/{run.id}", headers={"Authorization": f"Bearer {viewer}"}).json()
    assert body["resources"] is None
    assert "secret-job" not in str(body)


def test_migration10_adds_sampled_peak_column(tmp_path: Path) -> None:
    db_path = tmp_path / "act.db"
    Database(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM schema_migrations WHERE version = 10")
    conn.execute("DROP TABLE run_container_peaks")
    conn.execute("ALTER TABLE run_resources DROP COLUMN sampled_peak_ram_bytes")
    conn.commit()
    conn.close()

    db = Database(db_path)
    conn = sqlite3.connect(str(db_path))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(run_resources)")}
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    versions = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    conn.close()
    assert "sampled_peak_ram_bytes" in cols
    assert "run_container_peaks" in tables
    assert 10 in versions
    assert db.list_run_container_peaks("run_missing") == []


def test_polled_run_details_update_durations_and_container_peaks(
    app_instance, client: TestClient
) -> None:
    """The run page polls run details: a finished step gets its duration, and a new container
    peak shows up, with no page reload."""
    run_id = _run_with_steps_and_peaks(app_instance)
    db = app_instance.state.db
    db.upsert_step_log(
        run_id, job_id="test", job_name="Test", step_id="3", step_name="Browser tests",
        status="passed", exit_code=0, timestamp="2026-12-01T10:03:16Z",
    )
    db.record_sampled_peaks(
        run_id,
        sampled_peak_ram_bytes=3 * GB,
        containers=[{"container_id": "c3", "name": "postgres", "image": "postgres:16",
                     "peak_ram_bytes": 3 * GB, "peak_cpu_percent": 10.0}],
    )
    data = client.get(f"/admin/api/runs/{run_id}").json()
    assert data["jobs"][0]["steps"][2]["duration_seconds"] == 10.0
    res = data["run"]["resources"]
    assert res["sampled_peak_ram_bytes"] == 3 * GB
    assert [c["name"] for c in res["containers"]] == ["postgres", "chromium", "act-CI-test-***"]


def test_runner_records_container_peaks_during_a_run(tmp_path: Path, monkeypatch) -> None:
    settings = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        metrics_sample_interval_seconds=0.2,
        docker_binary="nonexistent-docker-cli",  # a fake act runs here, not Docker
    )
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="demo", git_url="https://github.com/example/demo.git", credential_type="none"
    )
    run = svc.trigger_run(OPERATOR, TriggerRunRequest(repo="demo", ref="main"))
    claimed = app.state.db.claim_next_queued_run()
    worker = app.state.worker

    async def fake_clone(*args, **kwargs):
        return "abc123def456"

    async def fake_invoke_act(*args, **kwargs):
        await asyncio.sleep(0.25)
        return 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(
                200, json=[{"Id": "job1", "Names": ["/act-CI-demo-test"], "Image": "node:20"}]
            )
        return httpx.Response(200, json=_stats(300 * MB, inactive_file=44 * MB))

    orig_factory = worker._create_stats_sampler

    def mock_create_sampler(run_id: str, queue_seconds, slot=None):
        s = orig_factory(run_id, queue_seconds, slot=slot)
        s._client_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://docker"
        )
        return s

    monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
    monkeypatch.setattr(worker, "_invoke_act", fake_invoke_act)
    monkeypatch.setattr(worker, "_create_stats_sampler", mock_create_sampler)
    asyncio.run(worker.execute_claimed_run(claimed))

    res = svc.get_run_status(OPERATOR, run.id).resources
    assert res.sampled_peak_ram_bytes == 256 * MB
    assert res.peak_ram_bytes == 256 * MB
    assert [(c.name, c.image, c.peak_ram_bytes) for c in res.containers] == [
        ("act-CI-demo-test", "node:20", 256 * MB)
    ]
