"""Secrets marked "default branch only" reach only runs of the default branch's latest commit."""

from __future__ import annotations

import dataclasses
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import runner as runner_module
from act_ci.app import create_app
from act_ci.branch_secrets import choose_run_secrets, default_branch_sha
from act_ci.config import Settings
from act_ci.db import Database
from act_ci.models import TriggerRunRequest
from act_ci.runner import RunnerWorker
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture

MAIN = "a" * 40
BRANCH = "b" * 40
REFS = f"{MAIN}\tHEAD\n{MAIN}\trefs/heads/main\n{BRANCH}\trefs/heads/feature\n"
SECRETS = {"DEPLOY_TOKEN": "deploy-value", "TEST_KEY": "test-value"}


def _choose(commit: str, *, refs: str = REFS, changed: bool = False) -> Any:
    return choose_run_secrets(
        SECRETS, {"DEPLOY_TOKEN"}, remote_refs=refs, commit_sha=commit, changed=changed
    )


def test_default_branch_commit_gets_every_secret() -> None:
    assert default_branch_sha(REFS) == MAIN
    chosen = _choose(MAIN)
    assert chosen.given == SECRETS and chosen.withheld == []


@pytest.mark.parametrize(
    ("commit", "refs", "changed", "reason"),
    [
        (BRANCH, REFS, False, "isn't the latest commit"),
        ("c" * 40, REFS, False, "isn't the latest commit"),
        (MAIN, REFS, True, "overlay or a replacement workflow"),
        (MAIN, "", False, "couldn't be read"),
        # Only the server's HEAD counts, not a branch that happens to be called main.
        (MAIN, f"{MAIN}\trefs/heads/main\n", False, "couldn't be read"),
        (MAIN, f"{MAIN}\trefs/remotes/origin/HEAD\n", False, "couldn't be read"),
        (MAIN, f"not-a-sha\tHEAD\n{MAIN}\trefs/heads/main\n", False, "couldn't be read"),
    ],
)
def test_other_runs_do_not_get_default_branch_secrets(
    commit: str, refs: str, changed: bool, reason: str
) -> None:
    chosen = _choose(commit, refs=refs, changed=changed)
    assert chosen.given == {"TEST_KEY": "test-value"}
    assert chosen.withheld == ["DEPLOY_TOKEN"]
    assert reason in chosen.reason


def test_unmarked_secrets_go_to_every_run() -> None:
    chosen = choose_run_secrets(SECRETS, set(), remote_refs="", commit_sha=BRANCH, changed=True)
    assert chosen.given == SECRETS


# ---- Whole runs, with real Git ----


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


async def _docker_ok(cmd: list[str], *, timeout: float = 15.0) -> tuple[int, str]:
    return 0, ""  # a clean slot: no containers, no volumes


@pytest.fixture
def source(tmp_path: Path) -> dict[str, Any]:
    repo = tmp_path / "source"
    first = init_local_git_fixture(repo)
    _git(repo, "commit", "--allow-empty", "-m", "latest on main")
    main = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    _git(repo, "commit", "--allow-empty", "-m", "on a branch")
    feature = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return {"path": repo, "first": first, "main": main, "feature": feature}


@pytest.fixture
def worker(
    test_settings: Settings, source: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> RunnerWorker:
    app = create_app(
        dataclasses.replace(
            test_settings, metrics_sample_interval_seconds=0.0, check_live_host_ram=False
        )
    )
    worker: RunnerWorker = app.state.worker
    monkeypatch.setattr(runner_module.shutil, "which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(worker, "_run_short_cmd", _docker_ok)
    svc = app.state.service
    repo = svc.create_repo_admin(
        name="app", git_url=str(source["path"]), credential_type="none", secrets_dict=SECRETS
    )
    svc.set_default_branch_secret_keys_admin(repo["id"], ["DEPLOY_TOKEN"])
    worker.service = svc  # type: ignore[attr-defined]
    return worker


async def _run(worker: RunnerWorker, **request: Any) -> tuple[dict[str, str], str, str]:
    """Run to the end with a fake act. Returns the secrets act got, the commit, and the log."""
    received: dict[str, str] = {}

    async def fake_act(**kwargs: Any) -> int:
        received.update(kwargs["secrets_dict"])
        return 0

    worker._invoke_act = fake_act  # type: ignore[method-assign]
    svc = worker.service  # type: ignore[attr-defined]
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", **request))
    claimed = worker.db.claim_next_queued_run()
    assert claimed is not None and claimed["id"] == run.id
    await worker.execute_claimed_run(claimed)
    status = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    assert status.status == "passed", status.error_message
    log = "".join(step["log_text"] for step in worker.db.list_run_steps(run.id))
    return received, status.commit_sha or "", log


async def test_default_branch_run_gets_the_secret(
    worker: RunnerWorker, source: dict[str, Any]
) -> None:
    for ref in ("main", "HEAD", source["main"]):
        received, commit, log = await _run(worker, ref=ref)
        assert commit == source["main"]
        assert received == SECRETS
        assert "default branch only" not in log


@pytest.mark.parametrize("ref", ["feature", "<feature commit>", "<first commit>"])
async def test_branch_and_old_commit_runs_do_not_get_the_secret(
    worker: RunnerWorker, source: dict[str, Any], ref: str
) -> None:
    ref = {"<feature commit>": source["feature"], "<first commit>": source["first"]}.get(ref, ref)
    received, commit, log = await _run(worker, ref=ref)
    assert commit in (source["feature"], source["first"])
    assert received == {"TEST_KEY": "test-value"}
    assert "DEPLOY_TOKEN" in log and "isn't the latest commit" in log
    assert "deploy-value" not in log


@pytest.mark.parametrize(
    "change",
    [
        {"overlay": {"extra.txt": "hello\n"}},
        {"replacement_workflow": "on: push\njobs: {}\n"},
    ],
)
async def test_changed_default_branch_run_does_not_get_the_secret(
    worker: RunnerWorker, source: dict[str, Any], change: dict[str, Any]
) -> None:
    received, commit, log = await _run(worker, ref="main", **change)
    assert commit == source["main"]
    assert received == {"TEST_KEY": "test-value"}
    assert "overlay or a replacement workflow" in log


async def test_old_default_branch_commit_loses_the_secret_when_the_branch_moves(
    worker: RunnerWorker, source: dict[str, Any]
) -> None:
    """Moving the default branch on the server takes the secret away from the old commit."""
    _git(source["path"], "commit", "--allow-empty", "-m", "newer on main")
    received, _, _ = await _run(worker, ref=source["main"])
    assert received == {"TEST_KEY": "test-value"}


# ---- Repos page ----


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def test_admin_marks_secrets_on_the_repos_page(test_settings: Settings) -> None:
    app = create_app(test_settings)
    client = TestClient(app)
    db = app.state.db
    csrf = _csrf(client.get("/repos").text)
    base = {
        "csrf_token": csrf,
        "name": "ui-app",
        "git_url": "https://github.com/example/ui-app.git",
        "credential_type": "none",
        "default_image": "catthehacker/ubuntu:act-22.04",
        "timeout_seconds": "600",
    }
    client.post(
        "/repos",
        data={
            **base,
            "secrets_text": "A=1\n",
            "default_branch_secrets_text": "DEPLOY=deploy-secret-value\n",
        },
    )
    repo = db.get_repo_by_name("ui-app")
    assert repo["default_branch_secret_keys_json"] == '["DEPLOY"]'
    secrets = app.state.service.secret_box.decrypt_dict(repo["encrypted_secrets"])
    assert secrets == {"A": "1", "DEPLOY": "deploy-secret-value"}

    page = client.get(f"/repos?edit={repo['id']}").text
    assert 'value="DEPLOY" checked' in page
    assert "1 default branch only" in page
    assert "deploy-secret-value" not in page

    # Saving without the tick boxes, such as from an older page, keeps the marks.
    client.post(f"/repos/{repo['id']}/edit", data={**base, "secrets_text": "B=3\n"})
    assert db.get_repo_by_id(repo["id"])["default_branch_secret_keys_json"] == '["DEPLOY"]'

    # Ticking A and unticking DEPLOY swaps them.
    client.post(
        f"/repos/{repo['id']}/edit",
        data={**base, "default_branch_marks_shown": "1", "default_branch_secrets": ["A"]},
    )
    assert db.get_repo_by_id(repo["id"])["default_branch_secret_keys_json"] == '["A"]'

    # A new value for a marked secret keeps its mark.
    client.post(
        f"/repos/{repo['id']}/edit",
        data={
            **base,
            "secrets_text": "A=new\n",
            "default_branch_marks_shown": "1",
            "default_branch_secrets": ["A"],
        },
    )
    assert db.get_repo_by_id(repo["id"])["default_branch_secret_keys_json"] == '["A"]'

    # Marks only stay on secrets that exist.
    client.post(
        f"/repos/{repo['id']}/edit",
        data={
            **base,
            "clear_secrets": "1",
            "secrets_text": "C=4\n",
            "default_branch_marks_shown": "1",
            "default_branch_secrets": ["A"],
        },
    )
    assert db.get_repo_by_id(repo["id"])["default_branch_secret_keys_json"] == "[]"


def test_migration_adds_the_columns_to_an_existing_database(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    Database(path)
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM schema_migrations WHERE version = 12")
    conn.execute("ALTER TABLE repos DROP COLUMN default_branch_secret_keys_json")
    conn.execute("ALTER TABLE repos DROP COLUMN job_allowed_networks")
    conn.commit()
    conn.close()

    Database(path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(repos)")}
    assert {"default_branch_secret_keys_json", "job_allowed_networks"} <= cols
    assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = 12").fetchone()
    conn.close()
