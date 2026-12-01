"""Act-CI and its tests never use the user's own Docker or Podman."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from act_ci.config import load_settings
from tests.conftest import CONTAINER_ENV_VARS

USERS_DOCKER = "unix:///run/user/1000/podman/podman.sock"
PRIVATE_DOCKER = "unix:///var/run/dind/docker.sock"


def test_docker_host_is_never_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_HOST", USERS_DOCKER)
    monkeypatch.setenv("CONTAINER_HOST", USERS_DOCKER)
    settings = load_settings()
    assert settings.docker_host == PRIVATE_DOCKER
    assert settings.effective_docker_hosts() == (PRIVATE_DOCKER,)


def test_act_ci_settings_still_choose_the_docker_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_HOST", USERS_DOCKER)
    monkeypatch.setenv("ACT_CI_DOCKER_HOST", "tcp://dind:2375")
    assert load_settings().effective_docker_hosts() == ("tcp://dind:2375",)
    monkeypatch.setenv("ACT_CI_DOCKER_HOSTS", "unix:///a.sock, unix:///b.sock")
    assert load_settings().effective_docker_hosts() == ("unix:///a.sock", "unix:///b.sock")


@pytest.mark.parametrize("name", ["docker", "podman"])
def test_tests_only_find_fake_container_commands(
    name: str, blocked_container_clis: Path
) -> None:
    found = shutil.which(name)
    assert found == str(blocked_container_clis / name)
    result = subprocess.run([name, "ps"], capture_output=True, text=True)
    assert result.returncode == 1
    assert "Tests cannot use the real" in result.stderr


def test_tests_do_not_get_container_settings_from_the_user() -> None:
    assert [name for name in CONTAINER_ENV_VARS if name in os.environ] == []
