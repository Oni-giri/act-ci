"""Level 1 tests for 3A timing & sampled RAM/CPU resource measurement."""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.db import Database
from act_ci.metrics import (
    MEASUREMENT_SOURCE_SAMPLED,
    DockerStatsSampler,
    SampledRunMetrics,
    parse_docker_container_stats,
)
from act_ci.models import Principal, TriggerRunRequest


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        metrics_sample_interval_seconds=0.2,
        docker_binary="nonexistent-docker-cli",  # these runs use a fake act, not Docker
    )
    return dataclasses.replace(base, **overrides)


def test_parse_docker_container_stats_cgroup_v2_and_v1() -> None:
    # cgroup v2 payload (inactive_file subtracted from usage)
    v2_payload = {
        "memory_stats": {
            "usage": 500 * 1024 * 1024,
            "stats": {"inactive_file": 100 * 1024 * 1024},
        },
        "cpu_stats": {
            "cpu_usage": {"total_usage": 3_500_000_000},
            "system_cpu_usage": 10_000_000_000,
            "online_cpus": 4,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": 2_500_000_000},
            "system_cpu_usage": 8_000_000_000,
        },
    }
    ram, cpu_pct, total_ns = parse_docker_container_stats(v2_payload)
    assert ram == 400 * 1024 * 1024
    # (1e9 / 2e9) * 4 * 100 = 200.0%
    assert cpu_pct == 200.0
    assert total_ns == 3_500_000_000

    # cgroup v1 payload (total_inactive_file subtracted)
    v1_payload = {
        "memory_stats": {
            "usage": 256 * 1024 * 1024,
            "stats": {"total_inactive_file": 56 * 1024 * 1024},
        },
        "cpu_stats": {
            "cpu_usage": {"total_usage": 1_000_000_000, "percpu_usage": [500, 500]},
            "system_cpu_usage": 5_000_000_000,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": 1_000_000_000},
            "system_cpu_usage": 4_000_000_000,
        },
    }
    ram1, cpu1, ns1 = parse_docker_container_stats(v1_payload)
    assert ram1 == 200 * 1024 * 1024
    assert cpu1 == 0.0
    assert ns1 == 1_000_000_000


def test_sampled_run_metrics_aggregates_multi_container_peaks() -> None:
    m = SampledRunMetrics()
    # Tick 1: job + postgres service running simultaneously
    assert m.record_tick(
        [
            ("c_job", 300 * 1024 * 1024, 150.0, 2_000_000_000),
            ("c_pg", 100 * 1024 * 1024, 25.0, 500_000_000),
        ]
    )
    assert m.peak_ram_bytes == 400 * 1024 * 1024
    assert m.peak_cpu_percent == 175.0
    assert m.cpu_seconds == 2.5
    assert m.sample_count == 1

    # Tick 2: job RAM dips, CPU spikes, cumulative CPU grows
    assert m.record_tick(
        [
            ("c_job", 200 * 1024 * 1024, 220.5, 4_500_000_000),
            ("c_pg", 100 * 1024 * 1024, 10.0, 750_000_000),
        ]
    )
    assert m.peak_ram_bytes == 400 * 1024 * 1024
    assert m.peak_cpu_percent == 230.5
    assert m.cpu_seconds == 5.25
    assert m.sample_count == 2


def test_docker_stats_sampler_handles_mock_api_and_disappearing_containers() -> None:
    observed: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=[{"Id": "cid1"}, {"Id": "cid_gone"}])
        if request.url.path == "/containers/cid1/stats":
            return httpx.Response(
                200,
                json={
                    "memory_stats": {
                        "usage": 128 * 1024 * 1024,
                        "stats": {"inactive_file": 28 * 1024 * 1024},
                    },
                    "cpu_stats": {
                        "cpu_usage": {"total_usage": 1_500_000_000},
                        "system_cpu_usage": 10_000_000_000,
                        "online_cpus": 2,
                    },
                    "precpu_stats": {
                        "cpu_usage": {"total_usage": 1_000_000_000},
                        "system_cpu_usage": 8_000_000_000,
                    },
                },
            )
        if request.url.path == "/containers/cid_gone/stats":
            return httpx.Response(404, json={"message": "No such container"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    sampler = DockerStatsSampler(
        "unix:///unused.sock",
        interval_seconds=0.2,
        on_sample=lambda m: observed.append(m.sample_count),
        client_factory=lambda: httpx.AsyncClient(transport=transport, base_url="http://docker"),
    )

    async def _run() -> SampledRunMetrics:
        async with sampler._make_client() as client:
            ok = await sampler.sample_once(client)
            assert ok is True
        return sampler.metrics

    metrics = asyncio.run(_run())
    assert observed == [1]
    assert metrics.peak_ram_bytes == 100 * 1024 * 1024
    assert metrics.peak_cpu_percent == 50.0
    assert metrics.cpu_seconds == 1.5
    assert metrics.measurement_source == MEASUREMENT_SOURCE_SAMPLED


def test_runner_records_timing_and_sampled_metrics_in_api_and_admin_api(
    tmp_path: Path, monkeypatch
) -> None:
    app = create_app(_make_settings(tmp_path))
    svc = app.state.service
    svc.create_repo_admin(
        name="demo",
        git_url="https://github.com/example/demo.git",
        credential_type="none",
    )
    _, op_token = svc.create_token(name="op", role="operator")
    _, view_token = svc.create_token(name="view", role="viewer")

    principal = Principal(role="operator", token_id=1, token_name="op", source="api")
    run = svc.trigger_run(principal, TriggerRunRequest(repo="demo", ref="main"))
    claimed = app.state.db.claim_next_queued_run()
    assert claimed is not None

    worker = app.state.worker

    async def fake_clone(*args, **kwargs):
        return "abc123def456"

    async def fake_invoke_act(*args, **kwargs):
        # Give the sampler task enough time to collect at least one tick
        await asyncio.sleep(0.25)
        return 0

    def fake_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=[{"Id": "job1"}])
        return httpx.Response(
            200,
            json={
                "memory_stats": {
                    "usage": 256 * 1024 * 1024,
                    "stats": {"inactive_file": 0},
                },
                "cpu_stats": {
                    "cpu_usage": {"total_usage": 2_000_000_000},
                    "system_cpu_usage": 10_000_000_000,
                    "online_cpus": 4,
                },
                "precpu_stats": {
                    "cpu_usage": {"total_usage": 1_500_000_000},
                    "system_cpu_usage": 8_000_000_000,
                },
            },
        )

    orig_factory = worker._create_stats_sampler

    def mock_create_sampler(run_id: str, queue_seconds: float | None, slot=None):
        s = orig_factory(run_id, queue_seconds, slot=slot)
        s._client_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(fake_handler),
            base_url="http://docker",
        )
        return s

    monkeypatch.setattr(worker, "_clone_and_checkout", fake_clone)
    monkeypatch.setattr(worker, "_invoke_act", fake_invoke_act)
    monkeypatch.setattr(worker, "_create_stats_sampler", mock_create_sampler)

    asyncio.run(worker.execute_claimed_run(claimed))

    with TestClient(app) as client:
        # API single run
        api_run = client.get(
            f"/api/v1/runs/{run.id}",
            headers={"Authorization": f"Bearer {op_token}"},
        ).json()
        assert api_run["status"] == "passed"
        assert api_run["queue_seconds"] is not None
        assert api_run["duration_seconds"] is not None
        res = api_run["resources"]
        assert res is not None
        assert res["slot_id"] == "slot-0"
        assert res["sampled"] is True
        assert res["measurement_source"] == "sampled_docker_stats"
        assert res["peak_ram_bytes"] == 256 * 1024 * 1024
        assert res["peak_cpu_percent"] == 100.0
        assert res["cpu_seconds"] == 2.0
        assert res["sample_count"] >= 1

        # API list runs (batched query)
        listed = client.get(
            "/api/v1/runs",
            headers={"Authorization": f"Bearer {view_token}"},
        ).json()
        assert listed[0]["resources"]["peak_ram_bytes"] == 256 * 1024 * 1024

        # The run page's data: the same sampled values, marked as sampled for its labels
        details = client.get(f"/admin/api/runs/{run.id}").json()["run"]
        res = details["resources"]
        assert res["sampled"] is True
        assert res["measurement_source"] == "sampled_docker_stats"
        assert res["peak_ram_bytes"] == 256 * 1024 * 1024
        assert res["peak_cpu_percent"] == 100.0
        assert details["queue_seconds"] is not None
        assert details["duration_seconds"] is not None


def test_migration6_upgrades_v5_database(tmp_path: Path) -> None:
    db_path = tmp_path / "v5.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (2, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (3, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (4, '2026-01-01T00:00:00Z');
        INSERT INTO schema_migrations VALUES (5, '2026-01-01T00:00:00Z');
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
        VALUES ('r1', 'https://github.com/example/r1.git', 'node:20', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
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
        INSERT INTO runs (id, repo_id, repo_name, requested_ref, status, triggered_by, created_at)
        VALUES ('run_old', 1, 'r1', 'main', 'passed', 'admin-ui', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    assert db.get_run_resources("run_old") is None
    saved = db.upsert_run_resources(
        "run_old",
        slot_id="slot-0",
        queue_seconds=1.5,
        run_seconds=42.0,
        peak_ram_bytes=64 * 1024 * 1024,
        peak_cpu_percent=75.0,
        cpu_seconds=12.5,
        sample_count=5,
    )
    assert saved["peak_ram_bytes"] == 64 * 1024 * 1024
    assert db.get_run_resources_map(["run_old"])["run_old"]["queue_seconds"] == 1.5
