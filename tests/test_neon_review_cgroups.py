"""A runner image build OOM in fail mode is recorded (F-11), and reused runs record no measurement (N-01)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from act_ci import insights, runner as runner_module
from act_ci.app import create_app
from act_ci.cgroup_ctl import CgroupStats, MEASUREMENT_SOURCE_CGROUP_V2
from act_ci.config import load_settings
from act_ci.models import TriggerRunRequest
from act_ci.runner_build import RunnerBuildError
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.test_dep_cache import MAIN


def _app(tmp_path: Path, **overrides: Any) -> Any:
    cfg = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        docker_binary="nonexistent-docker-cli",
        master_key_env="neon-probe-master-key-minimum-32-bytes",
        csrf_secret_env="neon-probe-csrf-secret-minimum-32-bytes",
        **overrides,
    )
    return create_app(cfg)


class _FakeCgroupCtl:
    def __init__(self) -> None:
        self.peak_bytes = 0
        self.oom_kills = 0
        self.cpu_usec = 0
        self.events: list[str] = []

    async def reset(self) -> dict[str, str]:
        self.events.append("reset")
        self.peak_bytes = 0
        self.oom_kills = 0
        self.cpu_usec = 0
        return {"ok": "1"}

    async def configure(self, *, ram_mb: int, cpus: float) -> dict[str, str]:
        self.events.append(f"configure:{ram_mb}")
        return {"ok": "1"}

    async def stats(self) -> CgroupStats:
        self.events.append("stats")
        return CgroupStats(
            memory_current_bytes=0,
            memory_peak_bytes=self.peak_bytes,
            oom_events=self.oom_kills,
            oom_kill_count=self.oom_kills,
            cpu_usage_usec=self.cpu_usec,
            memory_max=str(2048 * 1024 * 1024),
            memory_swap_max="0",
            cpu_max="200000 100000",
        )

    async def kill(self) -> None:
        self.events.append("kill")


@pytest.mark.asyncio
async def test_f11_build_oom_in_fail_mode_must_record_oom_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-11 defect 3: when runner_build='fail' and the build is OOM-killed by cgroup v2,
    the failed run must record oom_killed=True so status/UI and insights.ram_suggestions see it."""
    mib = 1024 * 1024
    ctl_dir = tmp_path / "ctl-0"
    ctl_dir.mkdir()
    app = _app(
        tmp_path,
        docker_hosts=("unix:///tmp/fake-dind-0.sock",),
        cgroup_ctl_dirs=(ctl_dir,),
        ram_budget_mb=4096,
        cpu_budget=4.0,
        default_run_ram_mb=2048,
        default_run_cpus=2.0,
        check_live_host_ram=False,
        metrics_sample_interval_seconds=0.0,
    )
    svc, worker = app.state.service, app.state.worker
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    svc.set_runner_build_admin(repo["id"], "fail")
    ctl = _FakeCgroupCtl()
    monkeypatch.setattr(type(worker.slots[0].slot), "cgroup_ctl", property(lambda _s: ctl))

    async def ok(*_args: Any, **_kwargs: Any) -> Any:
        return True

    monkeypatch.setattr(worker, "_cleanup_slot_daemon_containers", ok)
    monkeypatch.setattr(runner_module, "apply_allowed_networks", ok)
    monkeypatch.setattr(worker, "_record_image_use", ok)

    async def clone(**kwargs: Any) -> str:
        ws: Path = kwargs["workspace_dir"]
        (ws / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (ws / ".act-ci").mkdir(parents=True, exist_ok=True)
        (ws / ".act-ci" / "runner.Dockerfile").write_text("FROM scratch\n")
        return MAIN

    async def oom_build(**_kwargs: Any) -> str:
        ctl.peak_bytes = 2048 * mib
        ctl.oom_kills = 1
        ctl.cpu_usec = 800_000
        raise RunnerBuildError("docker build failed with exit code 137")

    monkeypatch.setattr(worker, "_clone_and_checkout", clone)
    monkeypatch.setattr(worker, "_build_runner_image", oom_build)

    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
    claimed = svc.db.claim_next_run(
        healthy_slots=["slot-0"],
        ram_budget_mb=4096,
        cpu_budget=4.0,
        default_run_ram_mb=2048,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
    )
    assert claimed is not None
    await worker.execute_claimed_run(claimed)

    status = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    assert status.status == "failed"
    assert status.resources is not None
    assert status.resources.peak_ram_bytes == 2048 * mib
    # BUG: build_oom_kills was captured, but cgroup_oom_killed stayed False!
    assert status.resources.oom_killed is True, (
        f"Expected oom_killed=True on OOM-killed runner build in fail mode, got {status.resources}"
    )
    # Also check insights.ram_suggestions sees the OOM!
    sugs = insights.ram_suggestions(svc.db, app.state.settings, svc.db.get_repo_by_id(repo["id"]))
    assert any(s.get("oom_warning") and s.get("oom_runs") == 1 for s in sugs), sugs


@pytest.mark.asyncio
async def test_n01_result_reused_with_runner_build_pollutes_cgroup_metrics_and_insights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N-01 regression from F-11 fix: when runner_build is enabled and a run reuses a recent
    passing result (_ResultReused), the finally block around _runner_image_for_run() already
    set used_cgroup_v2=True and cgroup_peak_ram (either 0 or a fallback build peak), so the
    reused run records cgroup_v2 metrics instead of None, and in fallback mode can even count
    as a measured cgroup_v2 run in insights.ram_suggestions."""
    mib = 1024 * 1024
    ctl_dir = tmp_path / "ctl-0"
    ctl_dir.mkdir()
    app = _app(
        tmp_path,
        docker_hosts=("unix:///tmp/fake-dind-0.sock",),
        cgroup_ctl_dirs=(ctl_dir,),
        ram_budget_mb=4096,
        cpu_budget=4.0,
        default_run_ram_mb=2048,
        default_run_cpus=2.0,
        check_live_host_ram=False,
        metrics_sample_interval_seconds=0.0,
    )
    svc, worker = app.state.service, app.state.worker
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    svc.set_runner_build_admin(repo["id"], "fallback")
    svc.db.set_repo_reuse_max_age_hours(repo["id"], 24)
    ctl = _FakeCgroupCtl()
    monkeypatch.setattr(type(worker.slots[0].slot), "cgroup_ctl", property(lambda _s: ctl))

    async def ok(*_args: Any, **_kwargs: Any) -> Any:
        return True

    monkeypatch.setattr(worker, "_cleanup_slot_daemon_containers", ok)
    monkeypatch.setattr(runner_module, "apply_allowed_networks", ok)
    monkeypatch.setattr(worker, "_record_image_use", ok)

    async def clone(**kwargs: Any) -> str:
        ws: Path = kwargs["workspace_dir"]
        (ws / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (ws / ".act-ci").mkdir(parents=True, exist_ok=True)
        (ws / ".act-ci" / "runner.Dockerfile").write_text("FROM scratch\n")
        return MAIN

    async def failing_build(**_kwargs: Any) -> str:
        # Build fails after using 200 MiB, falls back to default_image.
        ctl.peak_bytes = 200 * mib
        ctl.cpu_usec = 100_000
        raise RunnerBuildError("docker build failed with exit code 1")

    async def reuse_immediately(**_kwargs: Any) -> bool:
        raise runner_module._ResultReused("run_previous_pass", "2026-12-09T00:00:00Z")

    monkeypatch.setattr(worker, "_clone_and_checkout", clone)
    monkeypatch.setattr(worker, "_build_runner_image", failing_build)
    monkeypatch.setattr(worker, "_check_for_reusable_result", reuse_immediately)

    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
    claimed = svc.db.claim_next_run(
        healthy_slots=["slot-0"],
        ram_budget_mb=4096,
        cpu_budget=4.0,
        default_run_ram_mb=2048,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
    )
    assert claimed is not None
    await worker.execute_claimed_run(claimed)

    status = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    assert status.status == "passed"
    assert status.reused is True
    assert status.resources is not None
    # A reused run never ran act: it must NOT record whole-run cgroup_v2 peak_ram_bytes!
    assert status.resources.measurement_source != MEASUREMENT_SOURCE_CGROUP_V2, (
        f"Reused run falsely recorded cgroup_v2 measurement: {status.resources}"
    )
    assert status.resources.peak_ram_bytes is None, (
        f"Reused run falsely recorded peak_ram_bytes={status.resources.peak_ram_bytes}"
    )
