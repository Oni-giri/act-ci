"""Docker inside jobs is off in the VPS setup, and the Repos page says what turning it on risks."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import Settings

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


def test_repos_page_explains_the_risk_where_docker_is_turned_on(
    test_settings: Settings,
) -> None:
    app = create_app(dataclasses.replace(test_settings, allow_dind_jobs=True))
    html = TestClient(app).get("/repos").text
    assert 'id="dind-risk"' in html
    assert "take over the server" in html
    assert "master key" in html

    # Without the server setting there's no switch, so no warning either.
    off = create_app(
        dataclasses.replace(test_settings, data_dir=test_settings.data_dir / "off")
    )
    assert 'id="dind-risk"' not in TestClient(off).get("/repos").text
