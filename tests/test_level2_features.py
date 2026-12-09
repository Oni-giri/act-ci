"""Level 2 tests of the 0.4 features against a REAL isolated Docker daemon and nektos/act v0.2.98.

They follow ``test_level2_docker_runner.py``: same fixture, same runner image, local git fixture
repositories, and they need the internet as much as those do (act clones ``actions/checkout``
and ``actions/upload-artifact`` from GitHub, and the runner image is pulled from Docker Hub;
runner image builds use ``docker build --pull``, which pulls the ``FROM`` image the other tests
use anyway).

Covered:
1. Kept artifacts (ACT-36): upload-artifact v4 (and v3) files are kept, listed and downloadable by
   operators, viewers get 403 on download by default, and the per-run limit cuts an oversized
   upload.
2. get_run_failures reads a kept JUnit XML artifact (ACT-35 with ACT-36).
3. A fork pull request run keeps nothing.
4. The runner image built from ``.act-ci/runner.Dockerfile`` (ACT-41): built, reused, rebuilt after
   a change, at most two built images kept per repository, fallback and fail modes, size limit.
5. Rerun failed jobs on a two-job workflow reruns only the failed job (ACT-37).

Run (never against a Docker daemon that holds anything you want to keep: Act-CI removes every
container and volume on it):

    ACT_CI_TEST_DOCKER_HOST=tcp://127.0.0.1:2375 \\
    ACT_CI_TEST_CACHE_ADDRESS=<IPv4 of this machine that jobs on that daemon can reach> \\
    ACT_CI_ACT_BINARY=/path/to/act-0.2.98 \\
    pytest -m docker tests/test_level2_features.py -rs

- ``ACT_CI_TEST_DOCKER_HOST`` (required): the isolated Docker/DinD daemon; ``docker`` and ``act``
  must be on PATH (or ``ACT_CI_ACT_BINARY``). Without it, everything here is skipped.
- ``ACT_CI_TEST_CACHE_ADDRESS`` (artifact tests 1 to 3): as in the cache test, an address on this
  machine that jobs can reach. The tests run the real artifact proxy (``act-ci-artifact-proxy``'s
  code) in-process on that address, so uploads go proxy -> relay -> act, as in Compose.
- The fork test also needs a sidecar with the job firewall (``unix://`` Docker socket with an
  ``egress`` folder next to it, as in the Compose files), because Act-CI refuses to run fork code
  without it. It's skipped otherwise.
- ``ACT_CI_TEST_RUNNER_IMAGE`` (optional): the runner image, default ``node:20-bookworm-slim``.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import io
import os
import socket
import subprocess
import zipfile
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from fastapi.testclient import TestClient

from act_ci import github_store
from act_ci.app import create_app
from act_ci.cache_proxy import ARTIFACTS, CacheProxy, address_path
from act_ci.config import Settings
from act_ci.job_network import firewall_dir
from act_ci.models import TriggerRunRequest
from act_ci.runner import RunnerWorker
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture
from tests.test_level2_docker_runner import (  # noqa: F401 - real_docker_env is a fixture
    TEST_RUNNER_IMAGE,
    _assert_slot_clean,
    _wait_for_run,
    real_docker_env,
)

pytestmark = pytest.mark.docker

MIB = 1024 * 1024


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _job_address() -> str:
    address = os.environ.get("ACT_CI_TEST_CACHE_ADDRESS", "").strip()
    if not address:
        pytest.skip(
            "Set ACT_CI_TEST_CACHE_ADDRESS to an address on this machine jobs can reach "
            "(the artifact proxy listens there)"
        )
    return address


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("0.0.0.0", 0))
        return int(probe.getsockname()[1])


@contextlib.asynccontextmanager
async def _artifact_proxy(folder: Path, address: str) -> AsyncIterator[str]:
    """Run slot 0's artifact proxy in this process, like the Compose ``artifacts`` service."""
    folder.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    proxy = CacheProxy(folder, 0, port, ARTIFACTS)
    task = asyncio.create_task(proxy.serve(address))
    written = address_path(folder, 0, ARTIFACTS)
    try:
        for _ in range(200):
            if written.exists() or task.done():
                break
            await asyncio.sleep(0.05)
        if task.done():
            task.result()  # raises the reason it stopped
        assert written.exists(), "the artifact proxy never wrote its address"
        yield f"{address}:{port}"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


def _artifact_settings(settings: Settings, tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "cache_dir": tmp_path / "proxy-folder",
        "artifacts_max_mb": 50,
        "artifacts_run_max_mb": 20,
        "artifacts_days": 7,
    }
    values.update(overrides)
    return dataclasses.replace(settings, **values)


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    for rel, text in files.items():
        target = repo / rel
        if text is None:
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


async def _run(svc: Any, repo: str, ref: str = "main", timeout_s: float = 300.0) -> tuple[Any, str]:
    started = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo, ref=ref, event="push"))
    status = await _wait_for_run(svc, started.id, timeout_s=timeout_s)
    return status, svc.get_run_logs(ADMIN_PRINCIPAL, started.id).raw_log


def _workflow(*steps: str, jobs: str | None = None) -> str:
    if jobs is not None:
        return "on: [push, pull_request]\njobs:\n" + jobs
    return (
        "on: [push, pull_request]\njobs:\n  job:\n    runs-on: ubuntu-latest\n    steps:\n"
        + "".join(steps)
    )


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _docker(docker_host: str, *args: str) -> str:
    return subprocess.run(
        ["docker", "-H", docker_host, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


# ---------------------------------------------------------------------------
# 1. Kept artifacts: upload-artifact v4 and v3, downloads, viewer access, per-run limit
# ---------------------------------------------------------------------------


UPLOAD_V4 = (
    "      - run: mkdir -p out && echo KEPT_ARTIFACT_V4 > out/hello.txt\n"
    "      - uses: actions/upload-artifact@v4\n"
    "        with:\n"
    "          name: hello-v4\n"
    "          path: out/hello.txt\n"
)


async def test_upload_artifact_v4_is_kept_and_operators_download_it(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    address = _job_address()
    base, docker_host = real_docker_env
    settings = _artifact_settings(base, tmp_path)
    repo = tmp_path / "repo-v4"
    init_local_git_fixture(repo, {".github/workflows/ci.yml": _workflow(UPLOAD_V4)})

    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="art", git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=300
    )
    worker: RunnerWorker = app.state.worker
    async with _artifact_proxy(settings.cache_dir, address):
        await worker.start()
        try:
            status, logs = await _run(svc, "art")
        finally:
            await worker.stop()
    assert status.status == "passed", f"{status.error_message}\n{logs}"
    assert "Kept 1 artifact file" in logs, logs
    _assert_slot_clean(settings, docker_host)

    listing = svc.list_run_artifacts(ADMIN_PRINCIPAL, status.id)
    assert listing.keeping_enabled and not listing.truncated
    assert [f.artifact for f in listing.files] == ["hello-v4"], listing
    kept = listing.files[0]
    assert kept.path.endswith(".zip") and 0 < kept.size_bytes < MIB

    # Over HTTP with bearer tokens: operators download, viewers only list (by default).
    api_app = create_app(dataclasses.replace(settings, enable_worker=False))
    api_svc = api_app.state.service
    _, operator = api_svc.create_token(name="op", role="operator")
    _, viewer = api_svc.create_token(name="viewer", role="viewer")
    with TestClient(api_app) as client:
        seen = client.get(f"/api/v1/runs/{status.id}/artifacts", headers=_headers(viewer))
        assert seen.status_code == 200 and len(seen.json()["files"]) == 1
        url = seen.json()["files"][0]["download_url"]
        assert client.get(url, headers=_headers(viewer)).status_code == 403
        got = client.get(url, headers=_headers(operator))
        assert got.status_code == 200
        assert got.headers["content-disposition"].startswith("attachment")
        assert got.content[:2] == b"PK" and len(got.content) == kept.size_bytes
        with zipfile.ZipFile(io.BytesIO(got.content)) as archive:
            assert archive.read("hello.txt").strip() == b"KEPT_ARTIFACT_V4"


async def test_upload_artifact_v3_is_kept_file_by_file(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    """upload-artifact v3 sends each file separately; act v0.2.98 still serves that API."""
    address = _job_address()
    base, docker_host = real_docker_env
    settings = _artifact_settings(base, tmp_path)
    repo = tmp_path / "repo-v3"
    init_local_git_fixture(
        repo,
        {
            ".github/workflows/ci.yml": _workflow(
                "      - run: mkdir -p out/sub && echo V3_A > out/a.txt && echo V3_B > out/sub/b.txt\n"
                "      - uses: actions/upload-artifact@v3\n"
                "        with:\n"
                "          name: hello-v3\n"
                "          path: out\n"
            )
        },
    )
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="art3", git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=300
    )
    worker: RunnerWorker = app.state.worker
    async with _artifact_proxy(settings.cache_dir, address):
        await worker.start()
        try:
            status, logs = await _run(svc, "art3")
        finally:
            await worker.stop()
    assert status.status == "passed", f"{status.error_message}\n{logs}"
    _assert_slot_clean(settings, docker_host)
    listing = svc.list_run_artifacts(ADMIN_PRINCIPAL, status.id)
    paths = sorted(f.path for f in listing.files if f.artifact == "hello-v3")
    assert paths == ["a.txt", "sub/b.txt"], listing
    store = svc.artifact_store()
    kept = {f.path: f for f in store.list_files(status.id)}
    with store.open_file(kept["sub/b.txt"]) as handle:
        assert handle.read().strip() == b"V3_B"


async def test_the_per_run_limit_cuts_an_oversized_upload(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    """A 3 MB incompressible upload with a 1 MiB per-run limit: nothing over the limit is kept
    (cut at the relay, by the upload watcher, or when keeping), and the run's log says why."""
    address = _job_address()
    base, docker_host = real_docker_env
    settings = _artifact_settings(base, tmp_path, artifacts_run_max_mb=1)
    repo = tmp_path / "repo-big"
    init_local_git_fixture(
        repo,
        {
            ".github/workflows/ci.yml": _workflow(
                "      - run: mkdir -p big && head -c 3000000 /dev/urandom > big/big.bin\n"
                "      - uses: actions/upload-artifact@v4\n"
                "        continue-on-error: true\n"
                "        with:\n"
                "          name: big\n"
                "          path: big/big.bin\n"
                "          compression-level: 0\n"
                "      - run: echo AFTER_UPLOAD\n"
            )
        },
    )
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="big", git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=300
    )
    worker: RunnerWorker = app.state.worker
    async with _artifact_proxy(settings.cache_dir, address):
        await worker.start()
        try:
            status, logs = await _run(svc, "big")
        finally:
            await worker.stop()
    # The run may pass (continue-on-error) or be stopped: only the limit matters here.
    assert status.status in ("passed", "failed"), f"{status.status}: {status.error_message}\n{logs}"
    _assert_slot_clean(settings, docker_host)

    store = svc.artifact_store()
    files = store.list_files(status.id)
    assert sum(f.size_bytes for f in files) <= MIB, files
    assert all(f.size_bytes < 3_000_000 for f in files), files
    summary = store.run_summary(status.id)
    assert summary is None or int(summary.get("total_bytes") or 0) <= MIB
    assert "ACT_CI_ARTIFACTS_RUN_MAX_MB" in logs, logs
    # Nothing is left in the run's temporary folder, so the data disk holds no more than kept.
    _, _, tmp_root = settings.slot_dirs(0)
    assert not tmp_root.exists() or not list(tmp_root.iterdir())


# ---------------------------------------------------------------------------
# 2. get_run_failures reads a kept JUnit XML artifact
# ---------------------------------------------------------------------------


JUNIT = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<testsuite name="suite" tests="2" failures="1">\n'
    '  <testcase classname="pkg.Calc" name="test_passes"/>\n'
    '  <testcase classname="pkg.Calc" name="test_the_answer_from_artifact">\n'
    '    <failure message="expected 42 but got 41">assert 41 == 42</failure>\n'
    "  </testcase>\n"
    "</testsuite>\n"
)


async def test_failures_summary_reads_a_kept_junit_artifact(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    address = _job_address()
    base, docker_host = real_docker_env
    settings = _artifact_settings(base, tmp_path)
    repo = tmp_path / "repo-junit"
    # The report is copied from the repository, so it never appears in a step log: the summary
    # can only find the test in the kept artifact.
    init_local_git_fixture(
        repo,
        {
            "fixtures/report.data": JUNIT,
            ".github/workflows/ci.yml": _workflow(
                "      - uses: actions/checkout@v4\n"
                "      - run: mkdir -p reports && cp fixtures/report.data reports/junit.xml\n"
                "      - name: Run tests\n"
                "        run: exit 1\n"
                "      - uses: actions/upload-artifact@v4\n"
                "        if: always()\n"
                "        with:\n"
                "          name: junit\n"
                "          path: reports/junit.xml\n"
            ),
        },
    )
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="junit", git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=300
    )
    worker: RunnerWorker = app.state.worker
    async with _artifact_proxy(settings.cache_dir, address):
        await worker.start()
        try:
            status, logs = await _run(svc, "junit")
        finally:
            await worker.stop()
    assert status.status == "failed", f"{status.status}: {status.error_message}\n{logs}"
    assert "test_the_answer_from_artifact" not in logs
    _assert_slot_clean(settings, docker_host)
    assert [f.artifact for f in svc.list_run_artifacts(ADMIN_PRINCIPAL, status.id).files] == [
        "junit"
    ]

    view = svc.get_run_failures(ADMIN_PRINCIPAL, status.id)
    found = [t for t in view.failed_tests if "test_the_answer_from_artifact" in t.name]
    assert len(found) == 1, view
    assert found[0].artifact and found[0].artifact.startswith("junit/"), found[0]
    assert "expected 42 but got 41" in found[0].error
    assert "junit" in view.formats
    assert not any("test_passes" in t.name for t in view.failed_tests)


# ---------------------------------------------------------------------------
# 3. A fork pull request run keeps nothing
# ---------------------------------------------------------------------------


async def test_a_fork_pull_request_run_keeps_no_artifacts(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    address = _job_address()
    base, docker_host = real_docker_env
    folder = firewall_dir(docker_host)
    if folder is None or not folder.is_dir():
        pytest.skip(
            "Fork pull request runs need a sidecar with the job firewall: use a unix:// "
            "ACT_CI_TEST_DOCKER_HOST with an egress folder next to the socket (Compose sidecar)"
        )
    settings = _artifact_settings(base, tmp_path)
    repo = tmp_path / "repo-fork"
    sha = init_local_git_fixture(
        repo,
        {
            ".github/workflows/ci.yml": _workflow(
                "      - run: mkdir -p out && echo FORK_FILE > out/fork.txt\n"
                "      - uses: actions/upload-artifact@v4\n"
                "        continue-on-error: true\n"
                "        with:\n"
                "          name: from-fork\n"
                "          path: out/fork.txt\n"
            )
        },
    )
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="forked", git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=300
    )
    repo_row = app.state.db.get_repo_by_name("forked")

    def claim(conn: Any, run_row: dict[str, Any]) -> None:
        github_store.insert_pr_commit(
            conn, repo_id=repo_row["id"], pr_number=7, head_sha=sha, head_ref="feature",
            base_ref="main", head_repo="stranger/forked", is_fork=True, state="approved",
            source="poll", run_id=run_row["id"],
        )

    worker: RunnerWorker = app.state.worker
    async with _artifact_proxy(settings.cache_dir, address):
        await worker.start()
        try:
            run = app.state.github._queue_pr_run(
                repo_row, 7, sha, untrusted=True, triggered_by="test", in_transaction=claim
            )
            status = await _wait_for_run(svc, run["id"], timeout_s=300.0)
        finally:
            await worker.stop()
    logs = svc.get_run_logs(ADMIN_PRINCIPAL, run["id"]).raw_log
    assert status.status in ("passed", "failed"), f"{status.status}: {status.error_message}\n{logs}"
    assert "Untrusted fork pull request" in logs, logs
    _assert_slot_clean(settings, docker_host)

    store = svc.artifact_store()
    assert store.list_files(run["id"]) == []
    assert store.run_summary(run["id"]) is None
    assert not (settings.artifacts_dir / run["id"]).exists()
    assert svc.list_run_artifacts(ADMIN_PRINCIPAL, run["id"]).files == []


# ---------------------------------------------------------------------------
# 4. Runner image built from .act-ci/runner.Dockerfile
# ---------------------------------------------------------------------------


def _dockerfile(marker: str, extra: str = "") -> str:
    return f"FROM {TEST_RUNNER_IMAGE}\nRUN echo {marker} > /act-ci-marker\n{extra}"


MARKER_WORKFLOW = _workflow(
    "      - run: |\n"
    "          if [ -e /act-ci-marker ]; then echo \"MARKER=$(cat /act-ci-marker)\"; "
    "else echo NO_MARKER; fi\n"
)


def _remove_built_images(docker_host: str, repo_id: int) -> None:
    """Each test starts with a new database, so repository IDs repeat on the shared Docker."""
    for tag in _built_tags(docker_host, repo_id):
        _docker(docker_host, "image", "rm", "-f", tag)


def _built_tags(docker_host: str, repo_id: int) -> list[str]:
    out = _docker(
        docker_host, "image", "ls", "--format", "{{.Repository}}:{{.Tag}}",
        f"act-ci-runner/{repo_id}",
    )
    return [line for line in out.splitlines() if line and not line.endswith(":<none>")]


async def test_runner_image_is_built_reused_rebuilt_and_falls_back(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    settings, docker_host = real_docker_env
    repo = tmp_path / "repo-build"
    first = init_local_git_fixture(
        repo,
        {
            ".github/workflows/ci.yml": MARKER_WORKFLOW,
            ".act-ci/runner.Dockerfile": _dockerfile("BUILT_ONE"),
        },
    )
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="build", git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=900
    )
    repo_id = int(app.state.db.get_repo_by_name("build")["id"])
    _remove_built_images(docker_host, repo_id)
    svc.set_runner_build_admin(repo_id, "fallback")
    worker: RunnerWorker = app.state.worker
    await worker.start()
    try:
        # Built on the first run, and jobs run in it.
        status, logs = await _run(svc, "build", first, timeout_s=900)
        assert status.status == "passed", f"{status.error_message}\n{logs}"
        assert "MARKER=BUILT_ONE" in logs and "Built act-ci-runner/" in logs, logs
        _assert_slot_clean(settings, docker_host)
        tags_after_first = _built_tags(docker_host, repo_id)
        assert len(tags_after_first) == 1, tags_after_first

        # Same files: reused, not built again.
        status, logs = await _run(svc, "build", first, timeout_s=900)
        assert status.status == "passed", f"{status.error_message}\n{logs}"
        assert "MARKER=BUILT_ONE" in logs
        assert "built earlier on this slot from the same files" in logs, logs
        assert "Built act-ci-runner/" not in logs

        # A change in .act-ci builds a new image; then once more: only the newest two stay.
        second = _commit(repo, {".act-ci/runner.Dockerfile": _dockerfile("BUILT_TWO")}, "two")
        status, logs = await _run(svc, "build", second, timeout_s=900)
        assert status.status == "passed", f"{status.error_message}\n{logs}"
        assert "MARKER=BUILT_TWO" in logs and "Built act-ci-runner/" in logs, logs
        third = _commit(repo, {".act-ci/runner.Dockerfile": _dockerfile("BUILT_THREE")}, "three")
        status, logs = await _run(svc, "build", third, timeout_s=900)
        assert status.status == "passed", f"{status.error_message}\n{logs}"
        assert "MARKER=BUILT_THREE" in logs
        tags = _built_tags(docker_host, repo_id)
        assert len(tags) <= 2, f"older built images weren't removed: {tags}"
        assert tags_after_first[0] not in tags, tags

        # A broken Dockerfile with fallback: the default runner image, and the run passes.
        broken = _commit(
            repo, {".act-ci/runner.Dockerfile": _dockerfile("NEVER", "RUN exit 3\n")}, "broken"
        )
        status, logs = await _run(svc, "build", broken, timeout_s=900)
        assert status.status == "passed", f"{status.error_message}\n{logs}"
        assert "NO_MARKER" in logs and "WARNING: jobs use the repository's default" in logs, logs

        # The same commit with fail mode: the run fails before any job starts.
        svc.set_runner_build_admin(repo_id, "fail")
        status, logs = await _run(svc, "build", broken, timeout_s=900)
        assert status.status == "failed", f"{status.status}\n{logs}"
        assert "NO_MARKER" not in logs and "MARKER=" not in logs
        assert "couldn't be built" in (status.error_message or "") + logs
        _assert_slot_clean(settings, docker_host)
    finally:
        await worker.stop()


async def test_runner_image_over_the_size_limit_is_not_used(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    """ACT_CI_RUNNER_BUILD_MAX_MB: an image larger than the limit is refused and removed, and the
    repository's fallback mode applies."""
    settings, docker_host = real_docker_env
    if "runner_build_max_mb" not in {f.name for f in dataclasses.fields(Settings)}:
        pytest.skip("This Act-CI has no ACT_CI_RUNNER_BUILD_MAX_MB setting")
    settings = dataclasses.replace(settings, runner_build_max_mb=1)  # any real image is bigger
    repo = tmp_path / "repo-size"
    init_local_git_fixture(
        repo,
        {
            ".github/workflows/ci.yml": MARKER_WORKFLOW,
            ".act-ci/runner.Dockerfile": _dockerfile("TOO_BIG"),
        },
    )
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="size", git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=900
    )
    repo_id = int(app.state.db.get_repo_by_name("size")["id"])
    _remove_built_images(docker_host, repo_id)
    svc.set_runner_build_admin(repo_id, "fallback")
    worker: RunnerWorker = app.state.worker
    await worker.start()
    try:
        status, logs = await _run(svc, "size", timeout_s=900)
        assert status.status == "passed", f"{status.error_message}\n{logs}"
        assert "NO_MARKER" in logs and "ACT_CI_RUNNER_BUILD_MAX_MB" in logs, logs
        assert _built_tags(docker_host, repo_id) == []
        svc.set_runner_build_admin(repo_id, "fail")
        status, logs = await _run(svc, "size", timeout_s=900)
        assert status.status == "failed", f"{status.status}\n{logs}"
        assert "MARKER=" not in logs and "NO_MARKER" not in logs
        _assert_slot_clean(settings, docker_host)
    finally:
        await worker.stop()


# ---------------------------------------------------------------------------
# 5. Rerun failed jobs on a two-job workflow
# ---------------------------------------------------------------------------


TWO_JOBS = _workflow(
    jobs=(
        "  good:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: echo GOOD_JOB_RAN\n"
        "  bad:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: |\n"
        "          echo BAD_JOB_RAN\n"
        "          exit 1\n"
    )
)


async def test_rerun_failed_jobs_reruns_only_the_failed_job(
    tmp_path: Path, real_docker_env: tuple[Settings, str]
) -> None:
    settings, docker_host = real_docker_env
    repo = tmp_path / "repo-rerun"
    init_local_git_fixture(repo, {".github/workflows/ci.yml": TWO_JOBS})
    app = create_app(settings)
    svc = app.state.service
    svc.create_repo_admin(
        name="rerun", git_url=str(repo), default_image=TEST_RUNNER_IMAGE, timeout_seconds=300
    )
    worker: RunnerWorker = app.state.worker
    await worker.start()
    try:
        original, logs = await _run(svc, "rerun")
        assert original.status == "failed", f"{original.status}\n{logs}"
        assert "GOOD_JOB_RAN" in logs and "BAD_JOB_RAN" in logs, logs

        result = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original.id)
        assert result.jobs == ["bad"], result  # never act's own "__act__" output
        assert len(result.runs) == 1, result
        rerun = result.runs[0]
        assert rerun.job == "bad" and rerun.partial is True
        assert rerun.rerun_of_run_id == original.id

        done = await _wait_for_run(svc, rerun.id, timeout_s=300.0)
        rerun_logs = svc.get_run_logs(ADMIN_PRINCIPAL, rerun.id).raw_log
        assert done.status == "failed", f"{done.status}\n{rerun_logs}"
        assert "BAD_JOB_RAN" in rerun_logs and "GOOD_JOB_RAN" not in rerun_logs, rerun_logs
        assert done.commit_sha == original.commit_sha
        _assert_slot_clean(settings, docker_host)

        # The original now links to exactly that one rerun.
        again = svc.get_run_status(ADMIN_PRINCIPAL, original.id)
        assert [r.run_id for r in (again.reruns or [])] == [rerun.id]
    finally:
        await worker.stop()
