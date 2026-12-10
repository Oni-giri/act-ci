"""Docker inside jobs is off in the VPS setup, and the Repos page says what turning it on risks."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings
from tests.admin_api_client import AdminApi

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_vps_setup_turns_off_docker_inside_jobs() -> None:
    compose = (REPO_ROOT / "docker-compose.vps.yml").read_text(encoding="utf-8")
    assert 'ACT_CI_ALLOW_DIND_JOBS: "${ACT_CI_ALLOW_DIND_JOBS:-0}"' in compose
    guide = (REPO_ROOT / "docs" / "vps.md").read_text(encoding="utf-8")
    assert "ACT_CI_ALLOW_DIND_JOBS=0" in guide


def test_multi_slot_setup_also_turns_off_docker_inside_jobs() -> None:
    # docker-compose.multi.yml is used on servers too, so it gets the VPS default.
    multi = (REPO_ROOT / "docker-compose.multi.yml").read_text(encoding="utf-8")
    assert 'ACT_CI_ALLOW_DIND_JOBS: "${ACT_CI_ALLOW_DIND_JOBS:-0}"' in multi
    # The single-slot local setup keeps it on, as before.
    local = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert 'ACT_CI_ALLOW_DIND_JOBS: "${ACT_CI_ALLOW_DIND_JOBS:-1}"' in local


def test_repos_page_gets_the_docker_switch_only_where_docker_is_turned_on(
    test_settings: Settings,
) -> None:
    """The Repositories page shows the Docker switch, with its risk note, only when the server
    allows Docker inside jobs: it reads that from ``defaults.allow_dind_jobs``. The switch is
    checked in frontend/src/pages/repos/repos.test.tsx ("shows the Docker switch only if the
    server allows it")."""
    app = create_app(dataclasses.replace(test_settings, allow_dind_jobs=True))
    with TestClient(app) as client:
        assert AdminApi(client).get("/repos").json()["defaults"]["allow_dind_jobs"] is True

    # Without the server setting there's no switch, so no warning either.
    off = create_app(
        dataclasses.replace(test_settings, data_dir=test_settings.data_dir / "off")
    )
    with TestClient(off) as client:
        assert AdminApi(client).get("/repos").json()["defaults"]["allow_dind_jobs"] is False
