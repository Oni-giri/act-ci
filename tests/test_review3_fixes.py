"""Regression tests for the third review's findings (fork runs, workflow checks, statuses,
branch groups and smaller fixes). Fake GitHub and a stub act only."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import github_store as store
from act_ci.models import Principal, TriggerRunRequest, ValidationApiError
from tests.conftest import init_local_git_fixture
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pull, sha
from tests.test_github_fork_approval import STUB_ACT

ADMIN = Principal(role="admin", token_id=None, token_name="admin-ui", source="admin")
OPERATOR = Principal(role="operator", token_id=1, token_name="ops", source="token")
WF = ".github/workflows/ci.yml"


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


async def _wait_finished(app, run_id: str) -> dict:
    for _ in range(200):
        row = app.state.db.get_run(run_id)
        if row["status"] in ("passed", "failed", "cancelled", "timed_out"):
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"{run_id} did not finish")


def _stub_act(tmp_path: Path) -> tuple[Path, Path]:
    out = tmp_path / "act-calls.jsonl"
    stub = tmp_path / "stub_act.py"
    stub.write_text(STUB_ACT % {"out": str(out)})
    stub.chmod(os.stat(stub).st_mode | stat.S_IEXEC)
    return stub, out


# ---- 1. A fork pull request commit only runs through approval (ACT-3) ----


async def _approved_fork_run(tmp_path: Path):
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    gh = app.state.github
    add_github_repo(app)
    await gh.poll_once()
    head = sha("evil")
    fake.pulls["example/app"] = [pull(9, head, head_repo="stranger/app", head_ref="evil")]
    await gh.poll_once()
    commit = [c for c in store.list_pr_commits(app.state.db) if c["head_sha"] == head][0]
    return app, head, gh.approve_commit_admin(commit["id"], "Alice")


@pytest.mark.asyncio
async def test_fork_run_page_has_no_rerun_commit_form(tmp_path: Path) -> None:
    app, head, run = await _approved_fork_run(tmp_path)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000)) as client:
        page = client.get(f"/runs/{run['id']}")
        assert page.status_code == 200
        assert 'action="/runs/trigger"' not in page.text
        assert "Re-run commit" not in page.text
        # Posting the old form's fields by hand is refused too.
        resp = client.post(
            "/runs/trigger",
            data={"csrf_token": _csrf(page.text), "repo": "app", "ref": head,
                  "event": "pull_request", "group": "pr-9"},
            follow_redirects=False,
        )
        assert resp.status_code != 303
    assert len(app.state.db.list_runs(repo_name="app", limit=50)) == 1


@pytest.mark.asyncio
async def test_same_repo_pr_run_keeps_rerun_commit_form(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app)
    await app.state.github.poll_once()
    fake.pulls["example/app"] = [pull(4, sha("own"))]
    await app.state.github.poll_once()
    run = app.state.db.list_runs(repo_name="app", limit=5)[0]
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000)) as client:
        assert "Re-run commit" in client.get(f"/runs/{run['id']}").text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref",
    ["{head}", "{HEAD}", "{short}", "refs/pull/9/head", "pull/9/merge", "refs/pull/123/head"],
)
async def test_trigger_refuses_fork_commits_and_pull_refs(tmp_path: Path, ref: str) -> None:
    app, head, _ = await _approved_fork_run(tmp_path)
    ref = ref.format(head=head, HEAD=head.upper(), short=head[:8])
    svc = app.state.service
    for who in (ADMIN, OPERATOR):
        with pytest.raises(ValidationApiError, match="fork pull request"):
            svc.trigger_run(who, TriggerRunRequest(repo="app", ref=ref))


def test_pull_refs_still_work_without_the_github_integration(tmp_path: Path) -> None:
    app = make_app(tmp_path, FakeGitHub())
    app.state.service.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    run = app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="refs/pull/3/head"))
    assert run.ref == "refs/pull/3/head"


@pytest.mark.asyncio
async def test_runner_refuses_a_fork_commit_it_checked_out_by_hand(tmp_path: Path) -> None:
    repo_dir = tmp_path / "origin"
    head = init_local_git_fixture(repo_dir, {".github/workflows/ci.yml": "jobs: {}\n"})
    stub, out = _stub_act(tmp_path)
    app = make_app(tmp_path, FakeGitHub(), act_binary=str(stub), enable_worker=True)
    repo = app.state.service.create_repo_admin(
        name="app", git_url=str(repo_dir), secrets_dict={"TOKEN": "TRUSTED_SECRET_1"}
    )
    # Queued before Act-CI saw the commit in a fork pull request.
    run = app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref=head))
    store.add_pr_commit(
        app.state.db, repo_id=repo["id"], pr_number=9, head_sha=head, head_ref="evil",
        base_ref="main", head_repo="stranger/app", is_fork=True,
        state="awaiting_approval", source="poll",
    )
    await app.state.worker.start()
    try:
        row = await _wait_finished(app, run.id)
    finally:
        await app.state.worker.stop()
    assert row["status"] == "failed"
    assert "fork pull request" in row["error_message"]
    assert not out.exists(), "act must not start"
