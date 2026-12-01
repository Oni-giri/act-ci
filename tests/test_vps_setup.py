"""Level 1 tests for 0.2 VPS setup: published-host auth guard, VPS compose, and LICENSE."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from act_ci.app import create_app
from act_ci.config import (
    is_loopback_publish_host,
    load_settings,
    validate_published_host_auth,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "host,expected",
    [
        (None, True),
        ("", True),
        ("   ", True),
        ("127.0.0.1", True),
        ("127.0.1.1", True),
        ("::1", True),
        ("[::1]", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("::ffff:127.0.0.1", True),
        ("0.0.0.0", False),
        ("::", False),
        ("[::]", False),
        ("100.113.57.90", False),
        ("192.168.1.25", False),
        ("ci.example.com", False),
    ],
)
def test_is_loopback_publish_host(host: str | None, expected: bool) -> None:
    assert is_loopback_publish_host(host) is expected


def test_create_app_refuses_non_loopback_without_admin_password(tmp_path: Path) -> None:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        admin_password_env=None,
    )

    # Non-loopback without password must refuse to start
    with pytest.raises(RuntimeError, match="ACT_CI_ADMIN_PASSWORD"):
        create_app(dataclasses.replace(base, published_host="0.0.0.0"))

    with pytest.raises(RuntimeError, match="ACT_CI_ADMIN_PASSWORD"):
        validate_published_host_auth(dataclasses.replace(base, published_host="100.113.57.90"))

    # Non-loopback WITH admin password starts cleanly
    app_pw = create_app(
        dataclasses.replace(base, published_host="0.0.0.0", admin_password_env="s3cr3t-pass")
    )
    assert app_pw.state.admin_session is not None

    # Loopback without password starts cleanly (local / behind Tailscale Serve)
    app_lo = create_app(dataclasses.replace(base, published_host="127.0.0.1"))
    assert app_lo.state.admin_session is None

    # Unset published_host without password starts cleanly (Umbrel app_proxy mode)
    app_umbrel = create_app(dataclasses.replace(base, published_host=None))
    assert app_umbrel.state.admin_session is None


def test_vps_compose_and_license_files_present() -> None:
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text

    vps_compose = (REPO_ROOT / "docker-compose.vps.yml").read_text(encoding="utf-8")
    assert "ghcr.io/oni-giri/act-ci:" in vps_compose
    assert "build:" not in vps_compose
    assert "ACT_CI_PUBLISHED_HOST" in vps_compose

    dev_compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "ACT_CI_PUBLISHED_HOST" in dev_compose

    vps_doc = (REPO_ROOT / "docs" / "vps.md").read_text(encoding="utf-8")
    assert "master.key" in vps_doc
    assert "ACT_CI_MASTER_KEY" in vps_doc
    assert "Tailscale" in vps_doc
    assert "Rollback" in vps_doc
