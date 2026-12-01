"""Level 2 runner tests against a REAL isolated Docker daemon + pinned nektos/act v0.2.98.

Every test uses local git fixture repositories created on the fly (no GitHub access required).
Covers all required Level 2 checks:
1. A passing commit ends "passed"; a failing commit ends "failed" with the failing step's log stored.
2. The repo's own workflow runs unchanged; a replacement workflow and overlay files are applied when given.
3. A step that hangs is killed at the timeout and the run is "timed_out".
4. Cancelling a running job stops it and leaves no containers.
5. A workflow with a Postgres service container passes.
6. Two runs submitted together execute one after the other on one slot.
7. The callback URL receives the run ID and final status.
8. After each run nothing is left behind: no workspace directory, and `docker ps -a` on the slot's
   daemon shows no job containers.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.models import TriggerRunRequest
from act_ci.runner import RunnerWorker
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture

# Lightweight Alpine/Debian image with bash + node/sh or standard tools for fast local runner tests
TEST_RUNNER_IMAGE = os.environ.get("ACT_CI_TEST_RUNNER_IMAGE", "node:20-bookworm-slim")


def _slot_docker_host() -> str | None:
    """Require an explicit isolated slot Docker daemon URI (e.g. DinD sidecar) for Level 2 tests."""
    host = os.environ.get("ACT_CI_TEST_DOCKER_HOST")
    if not host:
        return None
    docker_bin = shutil.which("docker")
    act_bin = os.environ.get("ACT_CI_ACT_BINARY") or shutil.which("act")
    if not docker_bin or not act_bin:
        return None
    res = subprocess.run(
        [docker_bin, "-H", host, "info"],
        capture_output=True,
        timeout=10,
    )
    return host if res.returncode == 0 else None


pytestmark = pytest.mark.docker


@pytest.fixture
def real_docker_env(tmp_path: Path) -> tuple[Settings, str]:
    docker_host = _slot_docker_host()
    if not docker_host:
        pytest.skip(
            "Level 2 requires ACT_CI_TEST_DOCKER_HOST pointing to an isolated Docker/DinD daemon plus `docker` and `act`"
        )
    act_bin = os.environ.get("ACT_CI_ACT_BINARY") or shutil.which("act")
    assert act_bin is not None
    settings = Settings(
        data_dir=tmp_path / "data",
        host="127.0.0.1",
        port=8080,
        docker_host=docker_host,
        act_binary=act_bin,
        git_binary="git",
        docker_binary="docker",
        master_key_env="level2-real-docker-master-key-0123456789abcdef",
        csrf_secret_env="level2-real-docker-csrf-secret-0123456789abcdef",
        allow_local_repos=True,
        prune_interval_seconds=0,
        prune_until="168h",
        enable_worker=True,
        allow_loopback_callbacks=True,
    )
    return settings, docker_host


def _assert_slot_clean(
    settings: Settings, docker_host: str, *, slot_index: int = 0
) -> None:
    """Verify no workspace directory and zero containers remain on the slot daemon (`docker ps -a`)."""
    _, ws_root, tmp_root = settings.slot_dirs(slot_index)
    if ws_root.exists():
        leftover_ws = list(ws_root.iterdir())
        assert leftover_ws == [], f"slot-{slot_index} workspace directory left behind: {leftover_ws}"
    if tmp_root.exists():
        leftover_tmp = list(tmp_root.iterdir())
        assert leftover_tmp == [], f"slot-{slot_index} temp directory left behind: {leftover_tmp}"

    ps_out = subprocess.run(
        ["docker", "-H", docker_host, "ps", "-a", "--format", "{{.ID}} {{.Names}} {{.Status}}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert ps_out == "", f"Leftover containers on slot-{slot_index} daemon:\n{ps_out}"


async def _wait_for_callback(
    received: list[dict[str, Any]], run_id: str, status: str, timeout_s: float = 20.0
) -> None:
    """The callback is fired right after the terminal status is written, so wait for it."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if {"run_id": run_id, "status": status} in received:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(
        f"Callback for {run_id} with status {status} never arrived; got {received}"
    )


async def _wait_for_run(svc, run_id: str, timeout_s: float = 180.0):
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        st = svc.get_run_status(ADMIN_PRINCIPAL, run_id)
        if st.status in ("passed", "failed", "cancelled", "timed_out"):
            return st
        await asyncio.sleep(0.25)
    raise TimeoutError(f"Run {run_id} did not reach terminal state within {timeout_s}s")


@pytest.mark.asyncio
async def test_level2_passing_failing_overlay_replacement_and_callback(
    real_docker_env: tuple[Settings, str], tmp_path: Path
) -> None:
    settings, docker_host = real_docker_env

    # Start a tiny local callback receiver
    received_callbacks: list[dict[str, Any]] = []

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received_callbacks.append(json.loads(raw.decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    cb_server = HTTPServer(("127.0.0.1", 0), CallbackHandler)
    cb_port = cb_server.server_address[1]
    cb_thread = threading.Thread(target=cb_server.serve_forever, daemon=True)
    cb_thread.start()

    repo_dir = tmp_path / "repo-basic"
    sha_pass = init_local_git_fixture(
        repo_dir,
        {
            "greeting.txt": "UNCHANGED_REPO_CONTENT\n",
            ".github/workflows/ci.yml": (
                "name: RepoCI\n"
                "on: [push]\n"
                "jobs:\n"
                "  verify:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - uses: actions/checkout@v4\n"
                "      - name: Print greeting\n"
                "        run: cat greeting.txt\n"
            ),
        },
    )
    # Create a second commit that fails
    (repo_dir / ".github/workflows/ci.yml").write_text(
        "name: RepoCI\n"
        "on: [push]\n"
        "jobs:\n"
        "  verify:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - name: Intentional failure\n"
        "        run: |\n"
        "          echo 'ABOUT_TO_FAIL_MARKER'\n"
        "          exit 42\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "failing commit"], cwd=repo_dir, check=True)
    sha_fail = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    app = create_app(settings)
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    svc.create_repo_admin(
        name="basic",
        git_url=str(repo_dir),
        default_image=TEST_RUNNER_IMAGE,
        timeout_seconds=120,
        secrets_dict={"SUPER_SECRET": "MASK_ME_IN_REAL_ACT_778899"},
    )

    await worker.start()
    try:
        # 1. Passing commit (repo's own workflow unchanged) + callback URL
        r1 = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="basic",
                ref=sha_pass,
                callback_url=f"http://127.0.0.1:{cb_port}/hook",
            ),
        )
        res1 = await _wait_for_run(svc, r1.id)
        logs1 = svc.get_run_logs(ADMIN_PRINCIPAL, r1.id)
        assert res1.status == "passed", f"r1 failed ({res1.error_message}):\n{logs1.raw_log}"
        await _wait_for_callback(received_callbacks, r1.id, "passed")
        assert res1.commit_sha == sha_pass
        assert res1.queue_seconds is not None
        assert res1.resources is not None
        assert res1.resources.slot_id == "slot-0"
        assert res1.resources.sampled is True
        assert res1.resources.run_seconds is not None
        if res1.resources.sample_count > 0:
            assert res1.resources.peak_ram_bytes is not None and res1.resources.peak_ram_bytes > 0
        assert "UNCHANGED_REPO_CONTENT" in logs1.raw_log
        _assert_slot_clean(settings, docker_host)
        assert received_callbacks[-1] == {"run_id": r1.id, "status": "passed"}

        # 2. Failing commit -> ends "failed" with failing step's log stored
        r2 = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="basic",
                ref=sha_fail,
                callback_url=f"http://127.0.0.1:{cb_port}/hook",
            ),
        )
        res2 = await _wait_for_run(svc, r2.id)
        logs2 = svc.get_run_logs(ADMIN_PRINCIPAL, r2.id)
        assert res2.status == "failed", f"r2 unexpected status ({res2.status}):\n{logs2.raw_log}"
        assert "ABOUT_TO_FAIL_MARKER" in logs2.raw_log
        _assert_slot_clean(settings, docker_host)
        await _wait_for_callback(received_callbacks, r2.id, "failed")
        assert received_callbacks[-1] == {"run_id": r2.id, "status": "failed"}

        # 3. Overlay files + replacement workflow applied on top of failing commit -> passes!
        r3 = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="basic",
                ref=sha_fail,
                overlay={"extra/added_test.txt": "OVERLAY_APPLIED_OK\n"},
                replacement_workflow=(
                    "name: ReplacementCI\n"
                    "on: [push]\n"
                    "jobs:\n"
                    "  check-overlay:\n"
                    "    runs-on: ubuntu-latest\n"
                    "    steps:\n"
                    "      - uses: actions/checkout@v4\n"
                    "      - name: Verify overlay and secret masking\n"
                    "        env:\n"
                    "          S: ${{ secrets.SUPER_SECRET }}\n"
                    "        run: |\n"
                    "          grep -q 'OVERLAY_APPLIED_OK' extra/added_test.txt\n"
                    "          echo \"OVERLAY_VERIFIED secret=$S\"\n"
                ),
            ),
        )
        res3 = await _wait_for_run(svc, r3.id)
        logs3 = svc.get_run_logs(ADMIN_PRINCIPAL, r3.id)
        assert res3.status == "passed", f"r3 failed ({res3.error_message}):\n{logs3.raw_log}"
        assert "OVERLAY_VERIFIED" in logs3.raw_log
        assert "MASK_ME_IN_REAL_ACT_778899" not in logs3.raw_log
        _assert_slot_clean(settings, docker_host)
    finally:
        cb_server.shutdown()
        await worker.stop()


@pytest.mark.asyncio
async def test_level2_timeout_and_cancel_and_two_runs_queue(
    real_docker_env: tuple[Settings, str], tmp_path: Path
) -> None:
    settings, docker_host = real_docker_env
    repo_dir = tmp_path / "repo-timing"
    init_local_git_fixture(repo_dir)

    app = create_app(settings)
    svc = app.state.service
    worker: RunnerWorker = app.state.worker

    svc.create_repo_admin(
        name="short-timeout-repo",
        git_url=str(repo_dir),
        default_image=TEST_RUNNER_IMAGE,
        timeout_seconds=8,
    )
    svc.create_repo_admin(
        name="normal-repo",
        git_url=str(repo_dir),
        default_image=TEST_RUNNER_IMAGE,
        timeout_seconds=120,
    )

    await worker.start()
    try:
        # 1. Hanging step killed at timeout -> "timed_out" and zero leftover containers
        r_timeout = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="short-timeout-repo",
                ref="main",
                replacement_workflow=(
                    "name: Hang\n"
                    "on: [push]\n"
                    "jobs:\n"
                    "  hang:\n"
                    "    runs-on: ubuntu-latest\n"
                    "    steps:\n"
                    "      - name: Sleep forever\n"
                    "        run: sleep 120\n"
                ),
            ),
        )
        res_to = await _wait_for_run(svc, r_timeout.id, timeout_s=45.0)
        assert res_to.status == "timed_out"
        _assert_slot_clean(settings, docker_host)

        # 2. Cancel a running job -> stops it and leaves zero containers on slot daemon
        r_cancel = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="normal-repo",
                ref="main",
                replacement_workflow=(
                    "name: CancelMe\n"
                    "on: [push]\n"
                    "jobs:\n"
                    "  long:\n"
                    "    runs-on: ubuntu-latest\n"
                    "    steps:\n"
                    "      - name: Running marker\n"
                    "        run: |\n"
                    "          echo 'CONTAINER_IS_LIVE'\n"
                    "          sleep 90\n"
                ),
            ),
        )
        # Wait until container is genuinely running inside DinD
        for _ in range(80):
            ps = subprocess.run(
                ["docker", "-H", docker_host, "ps", "-q"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            if ps:
                break
            await asyncio.sleep(0.25)
        svc.cancel_run(ADMIN_PRINCIPAL, r_cancel.id)
        res_cancel = await _wait_for_run(svc, r_cancel.id, timeout_s=45.0)
        assert res_cancel.status == "cancelled"
        _assert_slot_clean(settings, docker_host)

        # 3. Two runs submitted together execute one after the other on one slot
        run_a = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="normal-repo",
                ref="main",
                replacement_workflow=(
                    "name: SeqA\n"
                    "on: [push]\n"
                    "jobs:\n"
                    "  same-job-name:\n"
                    "    runs-on: ubuntu-latest\n"
                    "    steps:\n"
                    "      - name: Work A\n"
                    "        run: |\n"
                    "          sleep 2\n"
                    "          echo 'DONE_A'\n"
                ),
            ),
        )
        run_b = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="normal-repo",
                ref="main",
                replacement_workflow=(
                    "name: SeqB\n"
                    "on: [push]\n"
                    "jobs:\n"
                    "  same-job-name:\n"
                    "    runs-on: ubuntu-latest\n"
                    "    steps:\n"
                    "      - name: Work B\n"
                    "        run: echo 'DONE_B'\n"
                ),
            ),
        )
        done_a = await _wait_for_run(svc, run_a.id, timeout_s=90.0)
        done_b = await _wait_for_run(svc, run_b.id, timeout_s=90.0)
        assert done_a.status == "passed"
        assert done_b.status == "passed"
        assert done_a.finished_at is not None and done_b.started_at is not None
        assert done_b.started_at >= done_a.finished_at
        _assert_slot_clean(settings, docker_host)
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_level2_postgres_service_container_workflow(
    real_docker_env: tuple[Settings, str], tmp_path: Path
) -> None:
    settings, docker_host = real_docker_env
    repo_dir = tmp_path / "repo-pg"
    init_local_git_fixture(
        repo_dir,
        {
            ".github/workflows/postgres.yml": (
                "name: PostgresServiceCheck\n"
                "on: [push]\n"
                "jobs:\n"
                "  db-integration:\n"
                "    runs-on: ubuntu-latest\n"
                "    services:\n"
                "      postgres:\n"
                "        image: postgres:16-alpine\n"
                "        env:\n"
                "          POSTGRES_USER: ciuser\n"
                "          POSTGRES_PASSWORD: cipassword\n"
                "          POSTGRES_DB: cidb\n"
                "        ports:\n"
                "          - 5432:5432\n"
                "        options: >-\n"
                "          --health-cmd=\"pg_isready -U ciuser -d cidb\"\n"
                "          --health-interval=2s\n"
                "          --health-timeout=3s\n"
                "          --health-retries=15\n"
                "    steps:\n"
                "      - name: Query Postgres service container\n"
                "        run: |\n"
                "          node -e '\n"
                "            const net = require(\"net\");\n"
                "            const hosts = [\"postgres\", \"localhost\", \"127.0.0.1\"];\n"
                "            (async () => {\n"
                "              for (let attempt = 0; attempt < 20; attempt++) {\n"
                "                for (const h of hosts) {\n"
                "                  const ok = await new Promise((res) => {\n"
                "                    const s = net.createConnection({host: h, port: 5432}, () => { s.end(); res(true); });\n"
                "                    s.on(\"error\", () => res(false));\n"
                "                  });\n"
                "                  if (ok) { console.log(\"POSTGRES_CONNECTED_ON=\" + h); process.exit(0); }\n"
                "                }\n"
                "                await new Promise(r => setTimeout(r, 1000));\n"
                "              }\n"
                "              process.exit(1);\n"
                "            })();\n"
                "          '\n"
            )
        },
    )

    app = create_app(settings)
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    svc.create_repo_admin(
        name="pg-repo",
        git_url=str(repo_dir),
        default_image=TEST_RUNNER_IMAGE,
        timeout_seconds=180,
    )

    await worker.start()
    try:
        r_pg = svc.trigger_run(
            ADMIN_PRINCIPAL, TriggerRunRequest(repo="pg-repo", ref="main")
        )
        res_pg = await _wait_for_run(svc, r_pg.id, timeout_s=180.0)
        logs_pg = svc.get_run_logs(ADMIN_PRINCIPAL, r_pg.id)
        assert res_pg.status == "passed", f"Postgres service run failed:\n{logs_pg.raw_log}"
        assert "POSTGRES_CONNECTED_ON=" in logs_pg.raw_log
        _assert_slot_clean(settings, docker_host)
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_level2_two_slots_overlap_identical_jobs_and_service_ports(
    real_docker_env: tuple[Settings, str], tmp_path: Path
) -> None:
    """Level 2 3C check: two real runs overlap across two DinD sidecars with identical
    job names and service ports (5432), and finishing one does not affect the other."""
    base_settings, docker_host_1 = real_docker_env
    docker_host_2 = os.environ.get("ACT_CI_TEST_DOCKER_HOST_2", "").strip()
    if not docker_host_2:
        pytest.skip("Set ACT_CI_TEST_DOCKER_HOST_2 to run the two-slot Level 2 overlap test")
    assert docker_host_2 != docker_host_1, (
        "ACT_CI_TEST_DOCKER_HOST_2 must point to a distinct second Docker daemon"
    )
    info2 = subprocess.run(
        ["docker", "-H", docker_host_2, "info"],
        capture_output=True,
        text=True,
    )
    assert info2.returncode == 0, f"Second DinD daemon {docker_host_2} unreachable: {info2.stderr}"

    settings = dataclasses.replace(
        base_settings,
        data_dir=tmp_path / "data-multi",
        docker_host=docker_host_1,
        docker_hosts=(docker_host_1, docker_host_2),
        ram_budget_mb=4096,
        cpu_budget=4.0,
        default_run_ram_mb=1024,
        default_run_cpus=1.0,
        check_live_host_ram=False,
    )

    repo_dir = tmp_path / "repo-overlap"
    init_local_git_fixture(repo_dir)

    def make_pg_workflow(sleep_seconds: int, marker: str) -> str:
        return (
            "name: OverlapServiceCheck\n"
            "on: [push]\n"
            "jobs:\n"
            "  db-integration:\n"
            "    runs-on: ubuntu-latest\n"
            "    services:\n"
            "      postgres:\n"
            "        image: postgres:16-alpine\n"
            "        env:\n"
            "          POSTGRES_USER: ciuser\n"
            "          POSTGRES_PASSWORD: cipassword\n"
            "          POSTGRES_DB: cidb\n"
            "        ports:\n"
            "          - 5432:5432\n"
            "        options: >-\n"
            "          --health-cmd=\"pg_isready -U ciuser -d cidb\"\n"
            "          --health-interval=2s\n"
            "          --health-timeout=3s\n"
            "          --health-retries=15\n"
            "    steps:\n"
            "      - name: Hold and verify Postgres on port 5432\n"
            "        run: |\n"
            f"          sleep {sleep_seconds}\n"
            "          node -e '\n"
            "            const net = require(\"net\");\n"
            "            const hosts = [\"postgres\", \"localhost\", \"127.0.0.1\"];\n"
            "            (async () => {\n"
            "              for (let attempt = 0; attempt < 20; attempt++) {\n"
            "                for (const h of hosts) {\n"
            "                  const ok = await new Promise((res) => {\n"
            "                    const s = net.createConnection({host: h, port: 5432}, () => { s.end(); res(true); });\n"
            "                    s.on(\"error\", () => res(false));\n"
            "                  });\n"
            f"                  if (ok) {{ console.log(\"{marker}=\" + h); process.exit(0); }}\n"
            "                }\n"
            "                await new Promise(r => setTimeout(r, 500));\n"
            "              }\n"
            "              process.exit(1);\n"
            "            })();\n"
            "          '\n"
        )

    app = create_app(settings)
    svc = app.state.service
    worker: RunnerWorker = app.state.worker
    svc.create_repo_admin(
        name="overlap-repo",
        git_url=str(repo_dir),
        default_image=TEST_RUNNER_IMAGE,
        timeout_seconds=180,
    )

    await worker.start()
    try:
        r_fast = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="overlap-repo",
                ref="main",
                ram_mb=1024,
                cpus=1.0,
                replacement_workflow=make_pg_workflow(1, "FAST_PG_OK"),
            ),
        )
        r_slow = svc.trigger_run(
            ADMIN_PRINCIPAL,
            TriggerRunRequest(
                repo="overlap-repo",
                ref="main",
                ram_mb=1024,
                cpus=1.0,
                replacement_workflow=make_pg_workflow(15, "SLOW_PG_OK"),
            ),
        )

        # Wait until BOTH runs are concurrently in 'running' state on different slots!
        overlapped = False
        for _ in range(60):
            s_fast = svc.get_run_status(ADMIN_PRINCIPAL, r_fast.id)
            s_slow = svc.get_run_status(ADMIN_PRINCIPAL, r_slow.id)
            if s_fast.status == "running" and s_slow.status == "running":
                overlapped = True
                break
            if s_fast.status in ("passed", "failed") and s_slow.status in ("passed", "failed"):
                break
            await asyncio.sleep(0.5)
        assert overlapped, "Expected both runs to overlap concurrently on slot-0 and slot-1"

        res_fast = await _wait_for_run(svc, r_fast.id, timeout_s=180.0)
        res_slow = await _wait_for_run(svc, r_slow.id, timeout_s=180.0)
        logs_fast = svc.get_run_logs(ADMIN_PRINCIPAL, r_fast.id)
        logs_slow = svc.get_run_logs(ADMIN_PRINCIPAL, r_slow.id)
        assert res_fast.status == "passed", f"Fast run failed:\n{logs_fast.raw_log}"
        assert res_slow.status == "passed", f"Slow run failed:\n{logs_slow.raw_log}"
        assert "FAST_PG_OK=" in logs_fast.raw_log
        assert "SLOW_PG_OK=" in logs_slow.raw_log
        assert res_fast.resources is not None and res_slow.resources is not None
        assert res_fast.resources.slot_id != res_slow.resources.slot_id
        assert res_fast.finished_at is not None and res_slow.finished_at is not None
        assert res_fast.finished_at < res_slow.finished_at, (
            f"Expected fast run ({res_fast.finished_at}) to finish and clean up while slow run "
            f"({res_slow.finished_at}) was still executing"
        )
        assert app.state.db.list_active_reservations() == []
        _assert_slot_clean(settings, docker_host_1, slot_index=0)
        _assert_slot_clean(settings, docker_host_2, slot_index=1)
    finally:
        await worker.stop()


async def test_image_cleanup_keeps_a_new_download_until_it_is_old(
    real_docker_env: tuple[Settings, str],
) -> None:
    """Docker's `until` filter would delete this image right away, because its build is old."""
    settings, docker_host = real_docker_env
    app = create_app(dataclasses.replace(settings, enable_worker=False))
    worker: RunnerWorker = app.state.worker
    image = "busybox:1.36.0"  # built in 2023

    def docker(*args: str) -> str:
        return subprocess.run(
            ["docker", "-H", docker_host, *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    docker("pull", "-q", image)
    image_id = docker("image", "inspect", "--format", "{{.Id}}", image)
    assert docker("image", "inspect", "--format", "{{.Created}}", image) < "2025"
    others = set(docker("image", "ls", "-q", "--no-trunc").split()) - {image_id}

    rc, out = await worker.prune_old_images()
    assert rc == 0, out
    assert image_id in docker("image", "ls", "-q", "--no-trunc").split()

    path = worker.slot.images_first_seen_path
    first_seen = json.loads(path.read_text())
    first_seen[image_id] -= 169 * 3600
    path.write_text(json.dumps(first_seen))
    rc, out = await worker.prune_old_images()
    assert rc == 0, out
    assert set(docker("image", "ls", "-q", "--no-trunc").split()) == others


async def test_runs_cannot_change_the_tools_of_later_runs(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    """act mounts a writable act-toolcache volume in every job, so it must not outlive a run."""
    settings, docker_host = real_docker_env
    tools = "/opt/hostedtoolcache"

    def workflow(*commands: str) -> dict[str, str]:
        steps = "".join(f"      - run: {command}\n" for command in commands)
        return {
            ".github/workflows/ci.yml": (
                "on: [push]\njobs:\n  job:\n    runs-on: ubuntu-latest\n"
                "    env:\n      TOKEN: ${{ secrets.TOKEN }}\n    steps:\n" + steps
            )
        }

    no_marker = f"test ! -e {tools}/marker"
    repos = {
        "writer": workflow(no_marker, f"mkdir -p {tools} && touch {tools}/marker"),
        "reader": workflow('test -n "$TOKEN"', no_marker),
    }

    def docker(*args: str) -> str:
        return subprocess.run(
            ["docker", "-H", docker_host, *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    # Left by an older version: one with a marker, and one with another name.
    docker(
        "run", "--rm", "-v", f"act-toolcache:{tools}", TEST_RUNNER_IMAGE,
        "touch", f"{tools}/marker",
    )
    docker("volume", "create", "left-by-an-older-version")

    app = create_app(settings)
    svc = app.state.service
    for name, files in repos.items():
        init_local_git_fixture(tmp_path / name, files)
        svc.create_repo_admin(
            name=name, git_url=str(tmp_path / name), default_image=TEST_RUNNER_IMAGE,
            timeout_seconds=120, secrets_dict={"TOKEN": f"{name}-test-value"},
        )
    worker: RunnerWorker = app.state.worker
    await worker.start()
    try:
        for name in ("reader", "writer", "reader", "writer"):
            run = svc.trigger_run(
                ADMIN_PRINCIPAL, TriggerRunRequest(repo=name, ref="main", event="push")
            )
            for _ in range(600):
                status = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
                if status.status not in ("queued", "running"):
                    break
                await asyncio.sleep(0.2)
            logs = svc.get_run_logs(ADMIN_PRINCIPAL, run.id).raw_log
            assert status.status == "passed", f"{name}: {status.error_message}\n{logs}"
            assert docker("volume", "ls", "-q") == ""
    finally:
        await worker.stop()


CACHE_SCRIPT = """
const base = process.env.ACTIONS_CACHE_URL + "_apis/artifactcache/";
const json = { "Content-Type": "application/json" };
async function load(key) {
  const found = await fetch(`${base}cache?keys=${key}&version=v`);
  if (found.status !== 200) return "missing";
  return (await fetch((await found.json()).archiveLocation)).text();
}
async function save(key, value) {
  const body = JSON.stringify({ key, version: "v", cacheSize: value.length });
  const reserved = await fetch(base + "caches", { method: "POST", headers: json, body });
  if (reserved.status === 409) return console.log(`REFUSED ${key}`);
  const url = base + "caches/" + (await reserved.json()).cacheId;
  const range = `bytes 0-${value.length - 1}/*`;
  await fetch(url, { method: "PATCH", headers: { "Content-Range": range }, body: value });
  const size = JSON.stringify({ size: value.length });
  const done = await fetch(url, { method: "POST", headers: json, body: size });
  if (done.status !== 200) throw new Error("save failed: " + done.status);
}
(async () => {
  console.log(`BEFORE shared=${await load("shared")} extra=${await load("extra")}`);
  for (const key of KEYS) await save(key, VALUE);
  console.log(`AFTER shared=${await load("shared")} extra=${await load("extra")}`);
})();
"""


async def test_cache_is_shared_safely_between_real_runs(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    """With real act and Docker, try to change another run's or repository's cache."""
    address = os.environ.get("ACT_CI_TEST_CACHE_ADDRESS")
    if not address:
        pytest.skip("Set ACT_CI_TEST_CACHE_ADDRESS to an address on this machine jobs can reach")
    settings, _ = real_docker_env
    settings = dataclasses.replace(settings, cache_max_mb=50, cache_address=address)

    def files(keys: str, value: str) -> dict[str, str]:
        script = CACHE_SCRIPT.replace("KEYS", keys).replace("VALUE", json.dumps(value))
        return {
            "cache.js": script,
            ".github/workflows/ci.yml": (
                "on: [push]\njobs:\n  job:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/checkout@v4\n"
                '      - run: echo "address $ACTIONS_CACHE_URL"\n'
                "      - run: node cache.js\n"
            ),
        }

    def git(repo: Path, *args: str) -> str:
        identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
        return subprocess.run(
            ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    app = create_app(settings)
    svc = app.state.service
    for name in ("app", "other"):
        repo = tmp_path / name
        init_local_git_fixture(repo, files('["shared"]', f"from {name}"))
        svc.create_repo_admin(
            name=name, git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=120
        )
    repo = tmp_path / "app"
    main = git(repo, "symbolic-ref", "--short", "HEAD")
    git(repo, "checkout", "-q", "-b", "feature")
    for path, text in files('["shared", "extra"]', "poison").items():
        (repo / path).write_text(text)
    git(repo, "commit", "-q", "-am", "try to change the shared cache")
    git(repo, "checkout", "-q", main)

    worker: RunnerWorker = app.state.worker
    await worker.start()

    async def run(name: str, ref: str, refused: bool, **request: Any) -> str:
        started = svc.trigger_run(
            ADMIN_PRINCIPAL, TriggerRunRequest(repo=name, ref=ref, event="push", **request)
        )
        for _ in range(600):
            status = svc.get_run_status(ADMIN_PRINCIPAL, started.id)
            if status.status not in ("queued", "running"):
                break
            await asyncio.sleep(0.2)
        logs = svc.get_run_logs(ADMIN_PRINCIPAL, started.id).raw_log
        assert status.status == "passed", f"{status.error_message}\n{logs}"
        assert f"address http://{address}:" in logs and "/***/" in logs  # the token is hidden
        # A key is refused if it's already saved where this run saves.
        assert ("REFUSED shared" in logs) is refused, logs
        return next(line.strip() for line in logs.splitlines() if "BEFORE" in line)

    try:
        assert "shared=missing extra=missing" in await run("app", main, False)
        # A branch reads the default branch's entries, then saves its own.
        assert "shared=from app extra=missing" in await run("app", "feature", False)
        poison = files('["shared", "extra"]', "poison")["cache.js"]
        overlay = {"cache.js": poison}
        assert "shared=from app extra=missing" in await run("app", main, True, overlay=overlay)
        assert "shared=poison extra=poison" in await run("app", "feature", True)
        # Neither the branch nor the overlay run changed what the default branch uses.
        assert "shared=from app extra=missing" in await run("app", main, True)
        assert "shared=missing extra=missing" in await run("other", main, False)
    finally:
        await worker.stop()
    assert not list((settings.dependency_cache_dir / "runs").iterdir())


@pytest.mark.parametrize(
    "line",
    ["-P custom=-self-hosted", "--cache-server-path /tmp/x", "--trust-project-actrc"],
)
def test_act_ignores_dangerous_options_in_a_repositorys_actrc(
    tmp_path: Path, real_docker_env: tuple[Settings, str], line: str
) -> None:
    """Act-CI starts act in the repository's folder, so this protection must stay in place."""
    settings, _ = real_docker_env
    repo, home = tmp_path / "repo", tmp_path / "home"
    home.mkdir()
    init_local_git_fixture(
        repo,
        {
            ".actrc": f"{line}\n",
            ".github/workflows/ci.yml": (
                "on: [push]\njobs:\n  job:\n    runs-on: custom\n"
                "    steps:\n      - run: touch ran-on-host\n"
            ),
        },
    )
    result = subprocess.run(
        [settings.act_binary, "push", "-C", str(repo), "--no-cache-server", "-P", "ubuntu=x"],
        cwd=repo,
        env={"PATH": os.environ["PATH"], "HOME": str(home), "DOCKER_HOST": "unix:///none.sock"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "Ignoring" in result.stdout + result.stderr
    assert not list(tmp_path.rglob("ran-on-host"))
