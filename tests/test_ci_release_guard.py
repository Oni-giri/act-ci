"""Unit tests for CI release guard and Level 4 image verification helpers."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_script("ci_release_guard")
level4 = _load_script("level4_umbrelos_verify")


def _write_fake_repo(root: Path, py_ver: str, init_ver: str) -> None:
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "act-ci"\nversion = "{py_ver}"\n',
        encoding="utf-8",
    )
    init_file = root / "src" / "act_ci" / "__init__.py"
    init_file.parent.mkdir(parents=True, exist_ok=True)
    init_file.write_text(f'__version__ = "{init_ver}"\n', encoding="utf-8")


def test_real_repo_version_is_consistent() -> None:
    version = guard.check_version(REPO_ROOT)
    assert guard.SEMVER_RE.match(version)


def test_check_version_matches_tag(tmp_path: Path) -> None:
    _write_fake_repo(tmp_path, "0.1.7", "0.1.7")
    assert guard.check_version(tmp_path, tag="v0.1.7") == "0.1.7"


def test_check_version_rejects_mismatch_between_files(tmp_path: Path) -> None:
    _write_fake_repo(tmp_path, "0.1.7", "0.1.6")
    with pytest.raises(ValueError, match="Version mismatch"):
        guard.check_version(tmp_path)


def test_check_version_rejects_tag_mismatch_or_bad_format(tmp_path: Path) -> None:
    _write_fake_repo(tmp_path, "0.1.7", "0.1.7")
    with pytest.raises(ValueError, match="does not match package version"):
        guard.check_version(tmp_path, tag="v0.1.6")
    with pytest.raises(ValueError, match="must match vX.Y.Z"):
        guard.check_version(tmp_path, tag="0.1.7")


def _completed(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_check_not_published_passes_when_neither_exists() -> None:
    calls: list[list[str]] = []

    def runner(cmd):
        calls.append(list(cmd))
        if cmd[0] == "docker":
            return _completed(1, stderr="ERROR: ghcr.io/oni-giri/act-ci:0.1.7: not found")
        return _completed(1, stderr="gh: Not Found (HTTP 404)")

    guard.check_not_published(
        image="ghcr.io/oni-giri/act-ci",
        version="0.1.7",
        repo="Oni-giri/act-ci",
        runner=runner,
    )
    assert len(calls) == 2


def test_check_not_published_blocks_existing_ghcr_tag() -> None:
    def runner(cmd):
        assert cmd[0] == "docker"
        return _completed(0, stdout="Name: ghcr.io/oni-giri/act-ci:0.1.6\n")

    with pytest.raises(RuntimeError, match="Refusing to publish: ghcr.io/oni-giri/act-ci:0.1.6 already exists"):
        guard.check_not_published(
            image="ghcr.io/oni-giri/act-ci",
            version="0.1.6",
            repo="Oni-giri/act-ci",
            runner=runner,
        )


def test_check_not_published_fails_closed_on_registry_error() -> None:
    def runner(cmd):
        return _completed(1, stderr="ERROR: unauthorized: authentication required")

    with pytest.raises(RuntimeError, match="Failed to verify whether"):
        guard.check_not_published(
            image="ghcr.io/oni-giri/act-ci",
            version="0.1.7",
            runner=runner,
        )


def test_check_not_published_blocks_existing_github_release() -> None:
    def runner(cmd):
        if cmd[0] == "docker":
            return _completed(1, stderr="manifest unknown")
        return _completed(0, stdout='{"tag_name": "v0.1.7"}')

    with pytest.raises(RuntimeError, match="GitHub Release 'v0.1.7' already exists"):
        guard.check_not_published(
            image="ghcr.io/oni-giri/act-ci",
            version="0.1.7",
            repo="Oni-giri/act-ci",
            runner=runner,
        )


def test_check_not_published_fails_closed_on_gh_error() -> None:
    def runner(cmd):
        if cmd[0] == "docker":
            return _completed(1, stderr="not found")
        return _completed(1, stderr="HTTP 502 Bad Gateway")

    with pytest.raises(RuntimeError, match="Failed to verify whether GitHub Release"):
        guard.check_not_published(
            image="ghcr.io/oni-giri/act-ci",
            version="0.1.7",
            repo="Oni-giri/act-ci",
            runner=runner,
        )


SAMPLE_UMBREL_COMPOSE = """version: "3.7"

services:
  app_proxy:
    environment:
      APP_HOST: yakitori-act-ci_web_1
      # Keep comments intact
      PROXY_AUTH_WHITELIST: "/api/*,/mcp,/mcp/*"

  docker:
    image: docker:27.2.0-dind@sha256:d1d6d5265119696d8fa9b883f813953c560c5d87ea128a57681239b576f62997
    privileged: true

  web:
    image: ghcr.io/oni-giri/act-ci:0.1.5@sha256:729e1288f8f21585489020e080826e32bdc5415c5aa244c6aa18dcc8d59f4335
    user: "1000:1000"
    volumes:
      - ${APP_DATA_DIR}/data/app:/data
"""

SAMPLE_UMBREL_MANIFEST = """manifestVersion: 2
id: yakitori-act-ci
name: Act-CI
version: "0.1.5"
port: 8755
"""


def test_patch_umbrel_package_rewrites_only_web_image_and_version(tmp_path: Path) -> None:
    pkg = tmp_path / "yakitori-act-ci"
    pkg.mkdir()
    (pkg / "docker-compose.yml").write_text(SAMPLE_UMBREL_COMPOSE, encoding="utf-8")
    (pkg / "umbrel-app.yml").write_text(SAMPLE_UMBREL_MANIFEST, encoding="utf-8")

    new_img = "ghcr.io/oni-giri/act-ci:0.1.7@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    guard.patch_umbrel_package(pkg, image_ref=new_img, version="0.1.7")

    patched_compose = (pkg / "docker-compose.yml").read_text(encoding="utf-8")
    assert f"    image: {new_img}\n" in patched_compose
    # DinD sidecar image and comments stay untouched
    assert "docker:27.2.0-dind@sha256:d1d6d5265119696d8fa9b883f813953c560c5d87ea128a57681239b576f62997" in patched_compose
    assert "# Keep comments intact" in patched_compose
    assert "${APP_DATA_DIR}/data/app:/data" in patched_compose
    assert "0.1.5" not in patched_compose

    patched_manifest = (pkg / "umbrel-app.yml").read_text(encoding="utf-8")
    assert 'version: "0.1.7"\n' in patched_manifest


def test_level4_assert_web_container_matches_passes_and_catches_stale_image() -> None:
    digest = "sha256:" + "a" * 64
    expected_img = f"127.0.0.1:5000/oni-giri/act-ci:level4-test@{digest}"
    sha = "deadbeef" * 5

    container_info = {"Config": {"Image": expected_img}}
    image_info = {
        "RepoDigests": [f"127.0.0.1:5000/oni-giri/act-ci@{digest}"],
        "Config": {"Labels": {"org.opencontainers.image.revision": sha}},
    }

    level4.assert_web_container_matches(
        container_info=container_info,
        image_info=image_info,
        installed_version="0.1.7",
        expected_image=expected_img,
        expected_version="0.1.7",
        expected_revision=sha,
    )

    # Stale 0.1.5 store image must fail loudly
    with pytest.raises(AssertionError, match="Config.Image mismatch"):
        level4.assert_web_container_matches(
            container_info={"Config": {"Image": "ghcr.io/oni-giri/act-ci:0.1.5@sha256:729e1288"}},
            image_info=image_info,
            installed_version="0.1.7",
            expected_image=expected_img,
            expected_version="0.1.7",
            expected_revision=sha,
        )

    # Wrong digest in RepoDigests must fail
    with pytest.raises(AssertionError, match="RepoDigests"):
        level4.assert_web_container_matches(
            container_info=container_info,
            image_info={
                "RepoDigests": ["127.0.0.1:5000/oni-giri/act-ci@sha256:" + "b" * 64],
                "Config": {"Labels": {"org.opencontainers.image.revision": sha}},
            },
            installed_version="0.1.7",
            expected_image=expected_img,
            expected_version="0.1.7",
            expected_revision=sha,
        )

    # Wrong revision label must fail
    with pytest.raises(AssertionError, match="revision mismatch"):
        level4.assert_web_container_matches(
            container_info=container_info,
            image_info={
                "RepoDigests": [f"127.0.0.1:5000/oni-giri/act-ci@{digest}"],
                "Config": {"Labels": {"org.opencontainers.image.revision": "0" * 40}},
            },
            installed_version="0.1.7",
            expected_image=expected_img,
            expected_version="0.1.7",
            expected_revision=sha,
        )

    # Wrong installed act_ci.__version__ must fail
    with pytest.raises(AssertionError, match="__version__ mismatch"):
        level4.assert_web_container_matches(
            container_info=container_info,
            image_info=image_info,
            installed_version="0.1.5",
            expected_image=expected_img,
            expected_version="0.1.7",
            expected_revision=sha,
        )
