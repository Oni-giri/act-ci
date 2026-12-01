"""Runs can check out every kind of ref, using real Git."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.security import SecretMasker
from tests.conftest import init_local_git_fixture


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.parametrize(
    ("ref", "commit", "branch"),
    [
        ("HEAD", "latest", "act-ci"),
        ("other", "other", "other"),
        ("v1", "first", "v1"),
        ("<first commit>", "first", "act-ci"),
    ],
)
async def test_each_kind_of_ref_is_checked_out_on_a_local_branch(
    test_settings: Settings, tmp_path: Path, ref: str, commit: str, branch: str
) -> None:
    source = tmp_path / "source"
    commits = {"first": init_local_git_fixture(source)}
    default_branch = _git(source, "symbolic-ref", "--short", "HEAD")
    _git(source, "tag", "v1")
    _git(source, "commit", "--allow-empty", "-m", "latest on the default branch")
    commits["latest"] = _git(source, "rev-parse", "HEAD")
    _git(source, "checkout", "-b", "other")
    _git(source, "commit", "--allow-empty", "-m", "on another branch")
    commits["other"] = _git(source, "rev-parse", "HEAD")
    _git(source, "checkout", default_branch)

    workspace, run_tmp = tmp_path / "workspace", tmp_path / "run-tmp"
    workspace.mkdir()
    run_tmp.mkdir()
    worker = create_app(test_settings).state.worker
    checked_out = await worker._clone_and_checkout(
        run_id="run_test",
        git_url=str(source),
        requested_ref=commits["first"] if ref == "<first commit>" else ref,
        credential_type="none",
        credential="",
        workspace_dir=workspace,
        run_tmp_dir=run_tmp,
        masker=SecretMasker([]),
        deadline=asyncio.get_running_loop().time() + 30,
    )
    assert checked_out == commits[commit]
    assert _git(workspace, "rev-parse", "HEAD") == commits[commit]
    # act needs a branch to work out GITHUB_REF.
    # Not --short: that gives "heads/v1" when there's also a tag named v1.
    assert _git(workspace, "symbolic-ref", "HEAD") == f"refs/heads/{branch}"
