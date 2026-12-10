"""ACT-3: fork PR commits need an admin's approval, and approved runs get no secrets,
saved credentials or Docker access. Fake GitHub and a stub act only."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import github_store as store
from act_ci.admin_auth import CSRF_HEADER
from act_ci.models import ValidationApiError
from act_ci.runner import _CloneFailed
from act_ci.untrusted import (
    UntrustedCodeRefused,
    check_workflow_document,
    prepare_untrusted_workspace,
)
from tests.conftest import init_local_git_fixture
from tests.spa_build import INDEX_MARKER, serve_fake_build
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pr_runs, pull, sha


def _csrf(client: TestClient) -> str:
    return client.get("/admin/api/session").json()["csrf_token"]


async def _fork_commit_waiting(app, fake: FakeGitHub, head: str, number: int = 9) -> dict:
    fake.pulls["example/app"] = [pull(number, head, head_repo="stranger/app", head_ref="evil")]
    await app.state.github.poll_once()
    rows = [c for c in store.list_pr_commits(app.state.db) if c["head_sha"] == head]
    assert rows and rows[0]["state"] == "awaiting_approval"
    return rows[0]


@pytest.mark.asyncio
async def test_each_fork_commit_needs_its_own_approval(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    gh = app.state.github
    add_github_repo(app)
    await gh.poll_once()  # baseline

    first = await _fork_commit_waiting(app, fake, sha("f1"))
    assert pr_runs(app) == []

    with pytest.raises(ValidationApiError):
        gh.approve_commit_admin(first["id"], "   ")
    run = gh.approve_commit_admin(first["id"], "Alice  Admin")
    assert run["requested_ref"] == sha("f1")
    assert run["run_group"] == "pr-9"
    assert run["triggered_by"] == "github-fork-pr (approved by Alice Admin)"
    approved = store.get_pr_commit(app.state.db, first["id"])
    assert approved["state"] == "approved"
    assert approved["approved_by"] == "Alice Admin" and approved["approved_at"]
    assert approved["run_id"] == run["id"]
    # Fork runs never get Docker, even if the repository allows it.
    assert not (app.state.db.get_run_resources(run["id"]) or {}).get("allow_dind")

    # Approving twice doesn't start a second run.
    with pytest.raises(ValidationApiError):
        gh.approve_commit_admin(first["id"], "Bob")
    assert len(pr_runs(app)) == 1

    # A new commit (or a force-push) needs a new approval, and doesn't start by itself.
    second = await _fork_commit_waiting(app, fake, sha("f2"))
    await gh.poll_once()
    assert len(pr_runs(app)) == 1

    # A force-push replacing an unapproved commit: the old one can no longer be approved.
    third = await _fork_commit_waiting(app, fake, sha("f3-force-pushed"))
    assert store.get_pr_commit(app.state.db, second["id"])["state"] == "superseded"
    with pytest.raises(ValidationApiError):
        gh.approve_commit_admin(second["id"], "Alice")
    assert len(pr_runs(app)) == 1

    gh.approve_commit_admin(third["id"], "Alice")
    assert len(pr_runs(app)) == 2


@pytest.mark.asyncio
async def test_unapproved_fork_commits_never_start_after_a_restart(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app)
    await app.state.github.poll_once()
    await _fork_commit_waiting(app, fake, sha("waiting"))

    restarted = make_app(tmp_path, fake)
    for _ in range(3):
        await restarted.state.github.poll_once()
    assert pr_runs(restarted) == []


@pytest.mark.asyncio
async def test_closed_fork_prs_can_no_longer_be_approved(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app)
    await app.state.github.poll_once()
    commit = await _fork_commit_waiting(app, fake, sha("closed"))
    fake.pulls["example/app"] = []
    await app.state.github.poll_once()
    assert store.get_pr_commit(app.state.db, commit["id"])["state"] == "closed"
    with pytest.raises(ValidationApiError):
        app.state.github.approve_commit_admin(commit["id"], "Alice")


@pytest.mark.asyncio
async def test_approval_records_who_approved_which_commit(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    serve_fake_build(app, tmp_path / "spa")
    add_github_repo(app)
    await app.state.github.poll_once()
    commit = await _fork_commit_waiting(app, fake, sha("ui"))
    # The branch name comes from a stranger: the API returns it as plain data, unchanged
    # (React renders it as text).
    with app.state.db.connection(write=True) as conn:
        conn.execute(
            "UPDATE github_pr_commits SET head_ref = '<script>alert(1)</script>' WHERE id = ?",
            (commit["id"],),
        )
    approve = f"/admin/api/github/commits/{commit['id']}/approve"

    with TestClient(app) as client:
        page = client.get("/github")
        assert page.status_code == 200 and INDEX_MARKER in page.text
        assert sha("ui") not in page.text  # the page is the app's shell, no data
        waiting = client.get("/admin/api/github").json()["waiting"]
        assert [(c["id"], c["head_sha"], c["head_ref"]) for c in waiting] == [
            (commit["id"], sha("ui"), "<script>alert(1)</script>")
        ]
        csrf = _csrf(client)

        no_csrf = client.post(approve, json={"approved_by": "x"})
        assert no_csrf.status_code == 403 and no_csrf.json()["code"] == "csrf_invalid"

        resp = client.post(approve, json={"approved_by": "Carol"}, headers={CSRF_HEADER: csrf})
        assert resp.status_code == 200, resp.text
        assert resp.json()["run_id"].startswith("run_")
        recent = client.get("/admin/api/github").json()
        assert recent["waiting"] == []
        row = next(c for c in recent["recent"] if c["id"] == commit["id"])
        assert row["approved_by"] == "Carol" and row["run_id"] == resp.json()["run_id"]

        # Bearer tokens can't approve anything.
        _, op_token = app.state.service.create_token(name="op", role="operator")
        denied = client.post(
            approve,
            json={"approved_by": "Agent"},
            headers={CSRF_HEADER: csrf, "Authorization": f"Bearer {op_token}"},
        )
        assert denied.status_code == 403
    assert store.get_pr_commit(app.state.db, commit["id"])["approved_by"] == "Carol"


def test_github_page_is_refused_to_other_computers(tmp_path: Path) -> None:
    app = make_app(tmp_path, FakeGitHub())
    serve_fake_build(app, tmp_path / "spa")
    with TestClient(app, client=("10.1.2.3", 5000)) as client:
        assert client.get("/github").status_code == 403
        assert client.get("/admin/api/github").status_code == 403


# ---- Checks on the fork's code ----


def _workspace(tmp_path: Path, workflow: str | None = None) -> Path:
    ws = tmp_path / "ws"
    (ws / ".github" / "workflows").mkdir(parents=True)
    (ws / ".git").mkdir()
    if workflow is not None:
        (ws / ".github" / "workflows" / "ci.yml").write_text(workflow, encoding="utf-8")
    return ws


SAFE_WORKFLOW = """
name: CI
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    container: node:20
    services:
      db:
        image: postgres:16
        env: {POSTGRES_PASSWORD: x}
    steps:
      - uses: actions/checkout@v4
      - run: npm test
  reuse:
    uses: ./.github/workflows/other.yml
"""


def test_a_normal_workflow_and_internal_links_are_allowed(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, SAFE_WORKFLOW)
    (ws / ".github" / "workflows" / "other.yml").write_text("on: workflow_call\njobs: {}\n")
    (ws / "docs").mkdir()
    (ws / "docs" / "README.md").write_text("hi")
    os.symlink("docs/README.md", ws / "README.md")
    (ws / ".actrc").write_text("--privileged\n--container-daemon-socket unix:///var/run/docker.sock\n")
    prepare_untrusted_workspace(ws)
    assert not (ws / ".actrc").exists()


@pytest.mark.parametrize(
    "workflow,reason",
    [
        ("jobs:\n  a:\n    container:\n      image: x\n      options: --privileged\n", "options"),
        ("jobs:\n  a:\n    container:\n      image: x\n      volumes: ['/var/run/docker.sock:/s']\n", "volumes"),
        ("jobs:\n  a:\n    services:\n      s:\n        image: x\n        options: --privileged\n", "options"),
        ('jobs:\n  a:\n    container: {image: x, "\\x6Fptions": --privileged}\n', "options"),
        ("x: &c {image: x, options: --privileged}\njobs:\n  a:\n    container: *c\n", "options"),
        ("jobs:\n  a:\n    container: ${{ fromJSON('{\"options\":\"--privileged\"}') }}\n", "expression"),
        ("jobs:\n  a:\n    services: ${{ fromJSON('{}') }}\n", "unexpected"),
        ("jobs:\n  a:\n    uses: stranger/evil/.github/workflows/x.yml@main\n", "reusable"),
        ("jobs:\n  a:\n    uses: ./.github/workflows/../../x.yml\n", "reusable"),
        ("jobs:\n  a:\n    container: {image: x}\n  a:\n    container: {image: y, options: --privileged}\n", "repeats"),
        ("jobs: [1, 2]\n", "unexpected"),
        ("jobs:\n  a: !!python/object:os.system x\n", "tag"),
        ("jobs:\n  a: [unclosed\n", "valid YAML"),
    ],
)
def test_workflows_asking_for_more_access_are_refused(tmp_path: Path, workflow, reason) -> None:
    ws = _workspace(tmp_path, workflow)
    with pytest.raises(UntrustedCodeRefused, match=re.escape(reason)):
        prepare_untrusted_workspace(ws)


def test_nested_workflow_folders_are_checked_too(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    nested = ws / ".github" / "workflows" / "sub"
    nested.mkdir()
    (nested / "x.yaml").write_text("jobs:\n  a:\n    container: {image: x, options: --privileged}\n")
    with pytest.raises(UntrustedCodeRefused):
        prepare_untrusted_workspace(ws)


@pytest.mark.parametrize("target", ["/etc/passwd", "../../outside", "../b/../../../outside"])
def test_links_pointing_outside_the_checkout_are_refused(tmp_path: Path, target: str) -> None:
    ws = _workspace(tmp_path, SAFE_WORKFLOW)
    (ws / "a").mkdir()
    os.symlink(target, ws / "a" / "link")
    with pytest.raises(UntrustedCodeRefused, match="outside"):
        prepare_untrusted_workspace(ws)


def test_linked_workflow_files_are_refused(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    (ws / "wf.yml").write_text(SAFE_WORKFLOW)
    os.symlink("../../wf.yml", ws / ".github" / "workflows" / "ci.yml")
    with pytest.raises(UntrustedCodeRefused, match="symbolic link"):
        prepare_untrusted_workspace(ws)


def test_empty_and_job_free_workflows_are_fine() -> None:
    check_workflow_document(None, "a.yml")
    check_workflow_document({"name": "x"}, "a.yml")


# ---- What an approved fork run actually gets ----

STUB_ACT = """#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
ws = pathlib.Path(args[args.index('-C') + 1])
secret_file = pathlib.Path(args[args.index('--secret-file') + 1])
event = None
if '--eventpath' in args:
    event = json.loads(pathlib.Path(args[args.index('--eventpath') + 1]).read_text())
record = {
    'args': args,
    'cwd': os.getcwd(),
    'env': dict(os.environ),
    'secrets': secret_file.read_text(),
    'workspace_actrc': (ws / '.actrc').exists(),
    'cwd_actrc': pathlib.Path('.actrc').exists(),
    'event': event,
}
with open(%(out)r, 'a') as fh:
    fh.write(json.dumps(record) + '\\n')
print(json.dumps({'jobID':'b','job':'B','stepID':'s','step':'S','stage':'Main','executionResult':'success','msg':'ok'}), flush=True)
"""


def _commit(repo_dir: Path, files: dict[str, str]) -> str:
    for rel, content in files.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "next"], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


async def _wait_finished(app, run_id: str) -> dict:
    for _ in range(200):
        row = app.state.db.get_run(run_id)
        if row["status"] in ("passed", "failed", "cancelled", "timed_out"):
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"{run_id} did not finish")


@pytest.mark.asyncio
async def test_approved_fork_runs_get_no_secrets_credentials_or_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    firewall_calls: list[list[str]] = []

    async def firewall_confirmed(docker_host: str, networks: list[str], **kwargs) -> bool:
        firewall_calls.append(list(networks))
        return True  # fork runs need a confirmed job firewall

    monkeypatch.setattr("act_ci.runner.apply_allowed_networks", firewall_confirmed)
    repo_dir = tmp_path / "origin"
    good_sha = init_local_git_fixture(
        repo_dir,
        {
            ".actrc": "--privileged\n",
            ".github/workflows/ci.yml": "name: CI\non: [pull_request]\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n",
        },
    )
    bad_sha = _commit(
        repo_dir,
        {".github/workflows/ci.yml": "jobs:\n  t:\n    container: {image: x, options: --privileged}\n"},
    )
    out = tmp_path / "act-calls.jsonl"
    stub = tmp_path / "stub_act.py"
    stub.write_text(STUB_ACT % {"out": str(out)})
    stub.chmod(os.stat(stub).st_mode | stat.S_IEXEC)

    fake = FakeGitHub()
    app = make_app(tmp_path, fake, act_binary=str(stub), allow_dind_jobs=True, enable_worker=True)
    svc, gh, worker = app.state.service, app.state.github, app.state.worker
    repo = svc.create_repo_admin(
        name="app",
        git_url=str(repo_dir),
        credential_type="token",
        credential_value="CLONE_TOKEN_SHOULD_NOT_BE_USED",
        allow_dind=True,
        secrets_dict={"DEPLOY_KEY": "REPO_SECRET_VALUE_123"},
    )
    gh.save_tokens_admin(read_token="ghp_READTOKEN_abc123", status_token="ghp_STATUSTOKEN_xyz789")

    clone_calls: list[dict] = []
    original_clone = worker._clone_and_checkout

    async def spy_clone(**kwargs):
        clone_calls.append({k: kwargs[k] for k in ("credential_type", "credential")})
        return await original_clone(**kwargs)

    worker._clone_and_checkout = spy_clone

    def waiting(head: str, number: int) -> dict:
        store.add_pr_commit(
            app.state.db, repo_id=repo["id"], pr_number=number, head_sha=head,
            head_ref="evil", base_ref="main", head_repo="stranger/app", is_fork=True,
            state="awaiting_approval", source="poll",
        )
        return [c for c in store.list_pr_commits(app.state.db) if c["head_sha"] == head][0]

    await worker.start()
    try:
        good = gh.approve_commit_admin(waiting(good_sha, 1)["id"], "Alice")
        good_row = await _wait_finished(app, good["id"])
        assert good_row["status"] == "passed", good_row
        assert good_row["commit_sha"] == good_sha

        bad = gh.approve_commit_admin(waiting(bad_sha, 2)["id"], "Alice")
        bad_row = await _wait_finished(app, bad["id"])
    finally:
        await worker.stop()

    calls = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(calls) == 1, "act must not start for the refused commit"
    call = calls[0]
    assert call["secrets"] == ""
    assert call["args"][call["args"].index("--container-daemon-socket") + 1] == "-"
    assert "--container-options" not in call["args"]
    assert call["env"].get("ACT_CONTAINER_DAEMON_SOCKET") == "-"
    assert call["workspace_actrc"] is False and call["cwd_actrc"] is False
    assert Path(call["cwd"]).name == "act-cwd"
    assert call["event"]["pull_request"]["head"]["sha"] == good_sha
    assert call["event"]["pull_request"]["number"] == 1
    assert "pull_request" in call["args"]
    dumped = json.dumps(call)
    for secret in (
        "REPO_SECRET_VALUE_123",
        "CLONE_TOKEN_SHOULD_NOT_BE_USED",
        "ghp_READTOKEN_abc123",
        "ghp_STATUSTOKEN_xyz789",
    ):
        assert secret not in dumped
    assert clone_calls[0] == {"credential_type": "none", "credential": ""}
    assert firewall_calls and all(n == [] for n in firewall_calls)

    assert bad_row["status"] == "failed"
    logs = svc.get_run_logs(
        __import__("act_ci.ui_routes", fromlist=["ADMIN_PRINCIPAL"]).ADMIN_PRINCIPAL, bad["id"]
    )
    assert "Not running this fork pull request" in logs.raw_log
    assert "options" in logs.raw_log


@pytest.mark.asyncio
async def test_same_repository_pr_runs_keep_the_repository_settings(tmp_path: Path) -> None:
    repo_dir = tmp_path / "origin"
    head = init_local_git_fixture(repo_dir, {".actrc": "-v\n"})
    out = tmp_path / "act-calls.jsonl"
    stub = tmp_path / "stub_act.py"
    stub.write_text(STUB_ACT % {"out": str(out)})
    stub.chmod(os.stat(stub).st_mode | stat.S_IEXEC)
    app = make_app(tmp_path, FakeGitHub(), act_binary=str(stub), enable_worker=True)
    repo = app.state.service.create_repo_admin(
        name="app", git_url=str(repo_dir), secrets_dict={"TOKEN": "TRUSTED_SECRET_1"}
    )

    def claim(conn, run_row):
        store.insert_pr_commit(
            conn, repo_id=repo["id"], pr_number=3, head_sha=head, head_ref="feature",
            base_ref="main", head_repo="example/app", is_fork=False, state="started",
            source="poll", run_id=run_row["id"],
        )

    run = app.state.github._queue_pr_run(
        repo, 3, head, untrusted=False, triggered_by="github-pr (poll)", in_transaction=claim
    )
    await app.state.worker.start()
    try:
        row = await _wait_finished(app, run["id"])
    finally:
        await app.state.worker.stop()
    assert row["status"] == "passed"
    call = json.loads(out.read_text().splitlines()[0])
    assert "TRUSTED_SECRET_1" in call["secrets"]
    assert call["workspace_actrc"] is True
    assert call["event"]["pull_request"]["head"]["ref"] == "feature"


def test_a_different_checked_out_commit_is_never_run(tmp_path: Path) -> None:
    app = make_app(tmp_path, FakeGitHub())
    worker = app.state.worker
    ws, tmp = tmp_path / "ws", tmp_path / "tmp"
    ws.mkdir()
    tmp.mkdir()
    commit = {"pr_number": 1, "head_sha": sha("approved"), "head_ref": "x", "base_ref": "main",
              "head_repo": "stranger/app", "is_fork": 1}
    with pytest.raises(_CloneFailed, match="not running a different commit"):
        worker._prepare_pr_checkout(
            pr_commit=commit, repo_row={"git_url": "https://github.com/example/app.git"},
            commit_sha=sha("force-pushed"), untrusted=True, workspace_dir=ws, run_tmp_dir=tmp,
        )
