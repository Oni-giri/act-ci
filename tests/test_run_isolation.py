"""A run never starts on a slot that could still hold another run's files."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from act_ci import runner as runner_module
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.models import TriggerRunRequest
from act_ci.runner import RunnerWorker
from act_ci.ui_routes import ADMIN_PRINCIPAL

BUDGETS = {"ram_budget_mb": 4096, "cpu_budget": 2.0}


class FakeDocker:
    """Keeps track of containers and volumes, and can fail or leave volumes behind."""

    def __init__(self) -> None:
        self.containers: list[str] = []
        self.named = {"act-toolcache", "other"}
        self.unnamed = {"f" * 64}
        self.stuck: set[str] = set()
        self.fail: str | None = None
        self.warning = ""
        self.calls: list[str] = []

    async def run(self, cmd: list[str], *, timeout: float = 15.0) -> tuple[int, str]:
        rc, out = await self._run(cmd)
        return rc, self.warning + out  # Act-CI reads warnings and output together

    async def _run(self, cmd: list[str]) -> tuple[int, str]:
        call = " ".join(cmd[3:])
        self.calls.append(call)
        if self.fail and call.startswith(self.fail):
            return 1, "error\n"
        if call == "ps -aq":
            return 0, "".join(f"{c}\n" for c in self.containers)
        if call.startswith("rm -f -v "):
            self.containers = []
        if call.startswith("volume prune"):
            self.unnamed &= self.stuck
            if call == "volume prune -af":
                self.named &= self.stuck
        if call == "volume ls -q":
            return 0, "".join(f"{v}\n" for v in sorted(self.named | self.unnamed))
        return 0, ""


def _worker(
    settings: Settings, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, **overrides: Any
) -> RunnerWorker:
    overrides = {"metrics_sample_interval_seconds": 0.0, "check_live_host_ram": False, **overrides}
    app = create_app(dataclasses.replace(settings, **overrides))
    worker: RunnerWorker = app.state.worker
    monkeypatch.setattr(runner_module.shutil, "which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(worker, "_run_short_cmd", docker.run)
    app.state.service.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    worker.service = app.state.service  # type: ignore[attr-defined]
    return worker


@pytest.fixture
def docker() -> FakeDocker:
    return FakeDocker()


async def test_cleanup_removes_named_and_unnamed_volumes(
    test_settings: Settings, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(test_settings, docker, monkeypatch)
    docker.containers = ["0123456789ab"]
    assert await worker._cleanup_slot_daemon_containers(ignore_errors=False)
    assert docker.named | docker.unnamed == set()
    # Volumes can't be removed while a container uses them, and the check comes last.
    removed = docker.calls.index("rm -f -v 0123456789ab")
    assert removed < docker.calls.index("volume prune -af") < docker.calls.index("volume ls -q")
    assert docker.calls[-1] == "volume ls -q"


@pytest.mark.parametrize("problem", ["act-toolcache", "volume ls", "ps"])
@pytest.mark.parametrize("budgets", [{}, BUDGETS], ids=["no budgets", "budgets"])
async def test_run_does_not_start_if_the_slot_is_not_clean(
    test_settings: Settings,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    budgets: dict[str, Any],
    problem: str,
) -> None:
    worker = _worker(test_settings, docker, monkeypatch, **budgets)
    svc = worker.service  # type: ignore[attr-defined]
    if problem == "act-toolcache":
        docker.stuck = {problem}
    else:
        docker.fail = problem
    started: list[str] = []

    async def record(*args: Any, **kwargs: Any) -> Any:
        started.append("clone or act")
        return 0

    monkeypatch.setattr(worker, "_clone_and_checkout", record)
    monkeypatch.setattr(worker, "_invoke_act", record)
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app"))
    claimed = worker.db.claim_next_run(
        healthy_slots=worker.healthy_slot_ids(),
        ram_budget_mb=worker.settings.ram_budget_mb,
        cpu_budget=worker.settings.cpu_budget,
        default_run_ram_mb=1024,
        default_run_cpus=1.0,
        max_skip_wait_seconds=900,
    )
    assert claimed is not None and claimed["id"] == run.id
    await worker.execute_claimed_run(claimed)

    status = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    assert status.status == "failed"
    assert "could not be cleaned" in (status.error_message or "")
    assert started == []
    assert worker.healthy_slot_ids() == []

    # The slot is used again only once it's clean.
    await worker._recover_unhealthy_slots()
    assert worker.healthy_slot_ids() == []
    docker.stuck, docker.fail = set(), None
    await worker._recover_unhealthy_slots()
    assert worker.healthy_slot_ids() == ["slot-0"]
    assert docker.named | docker.unnamed == set()


@pytest.mark.parametrize("stuck", [set(), {"act-toolcache"}])
async def test_startup_clears_old_volumes_before_any_run(
    test_settings: Settings,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    stuck: set[str],
) -> None:
    worker = _worker(test_settings, docker, monkeypatch)
    docker.stuck = stuck

    async def idle() -> None:
        return None

    monkeypatch.setattr(worker, "_worker_loop", idle)
    await worker.start()
    try:
        assert docker.named | docker.unnamed == stuck
        assert worker.healthy_slot_ids() == ([] if stuck else ["slot-0"])
    finally:
        await worker.stop()


async def test_slot_is_not_used_after_an_internal_error_until_it_is_clean(
    test_settings: Settings, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(test_settings, docker, monkeypatch)
    svc = worker.service  # type: ignore[attr-defined]
    docker.stuck = {"act-toolcache"}

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise ValueError("internal error")

    monkeypatch.setattr(worker, "execute_claimed_run", broken)
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app"))
    await worker._execute_on_slot(worker.slots[0], worker.db.get_run(run.id))
    assert worker.healthy_slot_ids() == []


async def test_docker_warnings_are_ignored_but_leftovers_are_not(
    test_settings: Settings, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(test_settings, docker, monkeypatch)
    docker.warning = (
        "WARNING: Error loading config file: /root/.docker/config.json: permission denied\n"
    )
    docker.containers = ["0123456789ab", "f" * 64]
    assert await worker._cleanup_slot_daemon_containers(ignore_errors=False)
    assert f"rm -f -v 0123456789ab {'f' * 64}" in docker.calls
    assert docker.named | docker.unnamed == set()

    for name in ("act-toolcache", "a", "x_1.2-y"):
        docker.named, docker.stuck = {name}, {name}
        assert not await worker._cleanup_slot_daemon_containers(ignore_errors=False)
    docker.named, docker.stuck = set(), set()
    for command in ("ps", "volume ls"):
        docker.fail = command
        assert not await worker._cleanup_slot_daemon_containers(ignore_errors=False)


async def test_a_container_that_cannot_be_removed_keeps_the_slot_out_of_use(
    test_settings: Settings, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(test_settings, docker, monkeypatch)
    docker.warning = "WARNING: something is deprecated\n"
    real = docker._run

    async def keep_container(cmd: list[str]) -> tuple[int, str]:
        docker.containers = ["0123456789ab"]
        return await real(cmd)

    monkeypatch.setattr(docker, "_run", keep_container)
    assert not await worker._cleanup_slot_daemon_containers(ignore_errors=False)
