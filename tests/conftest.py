"""Shared test fixtures for Level 1 (no Docker) and Level 2/3 (Docker + act) tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import admin_access
from act_ci.app import create_app
from act_ci.config import Settings


def pytest_addoption(parser: pytest.Parser) -> None:
    # Here, not in tests/browser/conftest.py: pytest reads options only from conftests it loads at
    # startup, which that one isn't when pytest runs on tests/ (the default).
    parser.addoption("--browser-name", action="append", default=[], metavar="NAME",
                     help="browser tests' engine: chromium (default), firefox or webkit; "
                          "repeat it or separate names with commas to run several")


# Settings that could point a test at the user's own Docker or Podman.
CONTAINER_ENV_VARS = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "CONTAINER_HOST",
    "CONTAINER_CONNECTION",
    "ACT_CI_DOCKER_HOST",
    "ACT_CI_DOCKER_HOSTS",
    "ACT_CI_DOCKER_BINARY",
    "ACT_CI_CGROUP_CTL_DIRS",
)


@pytest.fixture(scope="session")
def blocked_container_clis(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A folder with fake ``docker`` and ``podman`` commands that always fail."""
    folder = tmp_path_factory.mktemp("blocked-container-clis")
    for name in ("docker", "podman"):
        script = folder / name
        script.write_text(f"#!/bin/sh\necho 'Tests cannot use the real {name}' >&2\nexit 1\n")
        script.chmod(0o755)
    return folder


@pytest.fixture(autouse=True)
def keep_tests_away_from_the_users_containers(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    blocked_container_clis: Path,
) -> None:
    """Act-CI deletes every container on its Docker, so tests must never use the user's.

    Tests marked ``docker`` use the real command, but only with ACT_CI_TEST_DOCKER_HOST.
    """
    for name in CONTAINER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    if request.node.get_closest_marker("docker") is None:
        path = os.environ.get("PATH", os.defpath)
        monkeypatch.setenv("PATH", f"{blocked_container_clis}{os.pathsep}{path}")


@pytest.fixture(autouse=True)
def connect_from_this_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make TestClient connect like someone on this computer, unless a test says otherwise.

    Without a password, the admin pages refuse any other connection. TestClient's own address
    isn't a real IP address, and its host name is "testserver".
    """
    original = TestClient.__init__

    def init(self: TestClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("client", ("127.0.0.1", 50000))
        original(self, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", init)
    monkeypatch.setattr(admin_access, "LOCAL_HOST_NAMES", frozenset({"localhost", "testserver"}))


def init_local_git_fixture(repo_dir: Path, files: dict[str, str] | None = None) -> str:
    """Create a real local git repository with an initial commit and return its commit SHA."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    default_files = {
        "README.md": "# Fixture Repo\n",
        ".github/workflows/ci.yml": (
            "name: CI\n"
            "on: [push]\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - name: Greeting\n"
            "        run: echo 'Hello from fixture CI'\n"
        ),
    }
    if files:
        default_files.update(files)
    for rel, content in default_files.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Fixture Bot"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "fixture@example.invalid"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial fixture commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        host="127.0.0.1",
        port=8080,
        docker_host="unix:///nonexistent/docker.sock",
        act_binary="/tmp/act-bin/act" if Path("/tmp/act-bin/act").exists() else "act",
        git_binary="git",
        docker_binary="docker",
        master_key_env="unit-test-master-key-32-chars-minimum-012345",
        csrf_secret_env="unit-test-csrf-secret-32-chars-minimum-012345",
        allow_local_repos=True,
        prune_interval_seconds=0,
        prune_until="168h",
        enable_worker=False,
    )


@pytest.fixture
def app_instance(test_settings: Settings, tmp_path: Path):
    """The app, serving a small fake React build (``tests/spa_build.py``): every page URL
    returns its ``index.html`` after the admin access check, as with a real build."""
    from tests.spa_build import serve_fake_build

    app = create_app(test_settings)
    serve_fake_build(app, tmp_path / "spa-build")
    return app


@pytest.fixture
def client(app_instance) -> TestClient:
    with TestClient(app_instance) as c:
        yield c
