"""Level 1 tests for rerunning only the failed jobs of a run (ACT-37)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import github_store
from act_ci import runner as runner_module
from act_ci.admin_auth import CSRF_HEADER
from act_ci.github_integration import _is_run_of_pr
from act_ci.models import (
    ForbiddenError,
    NotFoundError,
    Principal,
    SetResourceLimitsRequest,
    TriggerRunRequest,
    ValidationApiError,
)
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.github_fakes import FakeGitHub, make_app
from tests.test_dep_cache import MAIN, _fake_clone

URL = "https://github.com/example/app.git"
NEWER = "e" * 40
FORK_SHA = "f" * 40


def _app(tmp_path: Path, **overrides: Any) -> Any:
    app = make_app(tmp_path, FakeGitHub(), metrics_sample_interval_seconds=0.0, **overrides)
    app.state.service.create_repo_admin(
        name="app",
        git_url=URL,
        credential_type="none",
        secrets_dict={"DEPLOY": "deploy-secret-1", "PLAIN": "plain-2"},
        default_branch_secret_keys=["DEPLOY"],
    )
    return app


def _token(app: Any, name: str = "agent", role: str = "operator") -> tuple[Principal, str]:
    meta, raw = app.state.service.create_token(name=name, role=role)
    return Principal(role=role, token_id=meta["id"], token_name=name, source="api"), raw


def _step(db: Any, run_id: str, job: str, status: str, step: str = "1") -> None:
    db.upsert_step_log(
        run_id, job_id=job, job_name=f"Job {job}", step_id=step, step_name=f"Step {step}",
        status=status, exit_code=0 if status == "passed" else 1, append_text="out\n",
    )


def _finished_run(
    app: Any,
    *,
    jobs: dict[str, str] | None = None,
    commit: str | None = MAIN,
    status: str = "failed",
    principal: Principal = ADMIN_PRINCIPAL,
    **request: Any,
) -> str:
    """A run that ran: its jobs and their results, as act's logs would record them."""
    db = app.state.db
    request.setdefault("ref", "main")
    run = app.state.service.trigger_run(principal, TriggerRunRequest(repo="app", **request))
    if commit:
        db.set_run_commit_sha(run.id, commit)
    db.upsert_step_log(
        run.id, job_id="__system__", job_name="System", step_id="checkout",
        step_name="Clone repository", status="passed", exit_code=0,
    )
    jobs = {"build": "passed", "test": "failed", "lint": "failed"} if jobs is None else jobs
    for job, st in jobs.items():
        _step(db, run.id, job, st)
    db.finish_run(run.id, status=status, exit_code=0 if status == "passed" else 1)
    return run.id


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


_SAME_SITE = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}


def _admin(client: TestClient) -> dict[str, str]:
    """Headers of a change sent by the admin app: same site, with the session's CSRF token."""
    token = client.get("/admin/api/session").json()["csrf_token"]
    return {**_SAME_SITE, CSRF_HEADER: token}


# ---- What a rerun is ----


def test_one_partial_run_per_failed_job_keeps_the_commit_and_inputs(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    op, _ = _token(app)
    original = _finished_run(
        app,
        workflow=".github/workflows/ci.yml",
        event="pull_request",
        private=True,
        overlay={"extra.txt": "x\n"},
        group="team-a",
        ram_mb=1024,
    )
    # The branch moves on: reruns must still use the original commit.
    result = svc.rerun_failed_jobs(op, original)
    assert result.rerun_of_run_id == original
    assert result.jobs == ["test", "lint"]  # in log order; "build" passed
    assert [r.job for r in result.runs] == ["test", "lint"]

    old = db.get_run(original)
    for view in result.runs:
        row = db.get_run(view.id)
        assert view.status == "queued" and view.partial is True
        assert view.rerun_of_run_id == original
        assert view.partial_reason == f"partial — reruns failed jobs of run {original}"
        assert row["requested_ref"] == MAIN  # the exact SHA, never "main"
        assert row["rerun_of_run_id"] == original
        for key in ("workflow_path", "event_name", "is_private", "has_overlay",
                    "has_replacement_workflow", "run_group"):
            assert row[key] == old[key], key
        payload = json.loads(svc.secret_box.decrypt_str(row["encrypted_payload"]))
        assert payload == {"overlay": {"extra.txt": "x\n"}}
        assert row["skip_reuse"] == 1
        assert row["callback_url"] is None
        assert row["token_id"] == op.token_id and row["triggered_by"] == "agent"
        res = db.get_run_resources(view.id)
        assert res["requested_ram_mb"] == 1024 and res["ram_limit_source"] == "request"

    # The original links to its reruns, in the API and in MCP.
    status = svc.get_run_status(op, original)
    assert [(r.run_id, r.job, r.status) for r in status.reruns] == [
        (result.runs[0].id, "test", "queued"),
        (result.runs[1].id, "lint", "queued"),
    ]
    assert status.rerun_of_run_id is None and status.partial_reason is None
    assert [a["action"] for a in db.list_audit_logs(limit=5)].count("runs.rerun_failed") == 2


def test_rerun_of_a_partial_run_and_of_a_rerun(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    original = _finished_run(app, jobs={"setup": "failed"}, job="deploy-check")
    first = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs[0]
    assert db.get_run(first.id)["job_filter"] == "setup"
    db.set_run_commit_sha(first.id, MAIN)
    _step(db, first.id, "setup", "failed")
    db.finish_run(first.id, status="failed", exit_code=1)
    second = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, first.id).runs[0]
    assert second.rerun_of_run_id == first.id
    assert db.get_run(second.id)["requested_ref"] == MAIN


# ---- Nothing to rerun ----


def test_nothing_to_rerun_gives_a_clear_error(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db

    queued = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main")).id
    with pytest.raises(ValidationApiError, match="still queued"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, queued)
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (queued,))
    with pytest.raises(ValidationApiError, match="still running"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, queued)

    passed = _finished_run(app, jobs={"build": "passed"}, status="passed")
    with pytest.raises(ValidationApiError, match="Nothing to rerun: no job failed"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, passed)

    # Failed before act started: only Act-CI's own steps failed.
    refused = _finished_run(app, jobs={})
    db.upsert_step_log(
        refused, job_id="__system__", job_name="System", step_id="workflow-check",
        step_name="Check workflow", status="failed", exit_code=1,
    )
    with pytest.raises(ValidationApiError, match="no job failed"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, refused)

    no_clone = _finished_run(app, jobs={}, commit=None)
    with pytest.raises(ValidationApiError, match="never checked out a commit"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, no_clone)

    odd = _finished_run(app, jobs={"has space": "failed"})
    with pytest.raises(ValidationApiError, match="can't be passed to act"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, odd)

    many = _finished_run(app, jobs={f"j{i}": "failed" for i in range(21)})
    with pytest.raises(ValidationApiError, match="21 jobs failed, more than 20"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, many)

    with pytest.raises(NotFoundError):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, "run_missing")
    assert not any(r.get("rerun_of_run_id") for r in db.list_runs(limit=100))


def test_reruns_still_active_block_a_second_rerun(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    original = _finished_run(app)
    first = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original)
    with pytest.raises(ValidationApiError, match="already being rerun"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original)
    assert len(db.list_reruns_of(original)) == 2  # nothing half-created
    for view in first.runs:
        db.finish_run(view.id, status="failed", exit_code=1)
    assert len(svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs) == 2


def test_viewers_cant_rerun_and_dont_see_private_links(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc = app.state.service
    viewer, _ = _token(app, "watcher", "viewer")
    original = _finished_run(app, private=True)
    with pytest.raises(ForbiddenError):
        svc.rerun_failed_jobs(viewer, original)
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs[0]
    seen = svc.get_run_status(viewer, rerun.id)
    assert seen.partial is True
    assert seen.rerun_of_run_id is None and seen.partial_reason is None
    assert svc.get_run_status(viewer, original).reruns is None


# ---- Trust: fork pull requests ----


def _pr_run(app: Any, *, fork: bool, number: int = 7, sha: str = MAIN) -> dict[str, Any]:
    repo = app.state.db.get_repo_by_name("app")

    def claim(conn: Any, run_row: dict[str, Any]) -> None:
        github_store.insert_pr_commit(
            conn, repo_id=repo["id"], pr_number=number, head_sha=sha, head_ref="feature",
            base_ref="main", head_repo="stranger/app" if fork else "example/app",
            is_fork=fork, state="approved" if fork else "started", source="poll",
            run_id=run_row["id"],
        )

    return app.state.github._queue_pr_run(
        repo, number, sha, untrusted=fork, triggered_by="test", in_transaction=claim
    )


def _fail(app: Any, run_id: str, sha: str = MAIN, job: str = "test") -> None:
    db = app.state.db
    db.set_run_commit_sha(run_id, sha)
    _step(db, run_id, job, "failed")
    db.finish_run(run_id, status="failed", exit_code=1)


def test_fork_pull_request_runs_cant_be_rerun(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc = app.state.service
    fork_run = _pr_run(app, fork=True)
    _fail(app, fork_run["id"])
    with pytest.raises(ValidationApiError, match="Fork pull request runs can't be rerun"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, fork_run["id"])
    # No button on its page either, and the admin route refuses it too.
    client = TestClient(app)
    actions = client.get(f"/admin/api/runs/{fork_run['id']}/actions").json()
    assert actions == {"can_rerun_commit": False, "rerun_jobs": []}
    resp = client.post(f"/admin/api/runs/{fork_run['id']}/rerun-failed", headers=_admin(client))
    assert resp.status_code == 422 and "Fork pull request runs can't be rerun" in resp.text

    # A run asked for by hand that checked out a known fork commit can be rerun: that commit
    # was a branch head when it ran (a fast-forward merged pull request), and the runner checks
    # again when the rerun checks it out (test_agy_review_fixes.py).
    by_hand = _finished_run(app, commit=FORK_SHA)
    repo = app.state.db.get_repo_by_name("app")
    github_store.add_pr_commit(
        app.state.db, repo_id=repo["id"], pr_number=9, head_sha=FORK_SHA, head_ref="x",
        base_ref="main", head_repo="stranger/app", is_fork=True, state="awaiting_approval",
        source="poll",
    )
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, by_hand).runs[0]
    assert app.state.db.get_run(rerun.id)["requested_ref"] == FORK_SHA
    assert app.state.db.list_reruns_of(fork_run["id"]) == []


def test_reruns_inherit_the_pull_request_link_of_the_original(tmp_path: Path) -> None:
    app = _app(tmp_path)
    db = app.state.db
    fork_run = _pr_run(app, fork=True, number=7)
    # Even a rerun row made some other way stays untrusted, through any chain of reruns.
    rerun, _ = db.create_run_and_cancel_outdated(
        repo_id=fork_run["repo_id"], repo_name="app", requested_ref=MAIN, workflow_path=None,
        event_name="pull_request", is_private=False, has_overlay=False,
        has_replacement_workflow=False, encrypted_payload="", callback_url=None,
        triggered_by="t", job_filter="test",
        in_transaction=lambda conn, row: conn.execute(
            "UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (fork_run["id"], row["id"])
        ),
    )
    commit = github_store.pr_commit_for_run_or_original(db, rerun["id"])
    assert commit is not None and commit["is_fork"] == 1
    assert github_store.pr_commit_for_run(db, rerun["id"]) is None
    # A newer commit of the same pull request replaces queued reruns of the older one.
    assert _is_run_of_pr(db, rerun["id"], int(fork_run["repo_id"]), 7)
    assert not _is_run_of_pr(db, rerun["id"], int(fork_run["repo_id"]), 8)
    assert github_store.pr_commit_for_run_or_original(db, "run_missing") is None


async def _execute(
    app: Any, run_id: str, monkeypatch: pytest.MonkeyPatch, *, refs: str | None = None
) -> dict[str, Any]:
    """Run ``run_id`` through the real runner, with Git, the sidecar and act faked."""
    worker = app.state.worker
    seen: dict[str, Any] = {"networks": []}

    async def fake_apply(docker_host: str, networks: list[str], **kwargs: Any) -> bool:
        seen["networks"].append(list(networks))
        return True

    async def fake_act(**kwargs: Any) -> int:
        seen["secrets"] = dict(kwargs["secrets_dict"])
        seen["job"] = kwargs["run_row"].get("job_filter")
        seen["event_path"] = kwargs.get("event_path")
        return 0

    clone = _fake_clone(MAIN) if refs is None else _fake_clone(MAIN, refs)

    async def recording_clone(**kwargs: Any) -> str:
        seen["requested_ref"] = kwargs["requested_ref"]
        return await clone(**kwargs)

    monkeypatch.setattr(runner_module, "apply_allowed_networks", fake_apply)
    monkeypatch.setattr(worker, "_clone_and_checkout", recording_clone)
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    claimed = worker.db.claim_next_run(
        healthy_slots=["slot-0"], ram_budget_mb=None, cpu_budget=None,
        default_run_ram_mb=1024, default_run_cpus=1.0, max_skip_wait_seconds=900,
    )
    assert claimed is not None and claimed["id"] == run_id
    try:
        await worker.execute_claimed_run(claimed)
    finally:
        await asyncio.to_thread(worker._close_cache_servers)
    seen["row"] = worker.db.get_run(run_id)
    return seen


async def test_a_rerun_of_a_fork_run_runs_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, job_allowed_networks=("10.9.0.0/16",))
    db = app.state.db
    fork_run = _pr_run(app, fork=True)
    _fail(app, fork_run["id"])
    rerun, _ = db.create_run_and_cancel_outdated(
        repo_id=fork_run["repo_id"], repo_name="app", requested_ref=MAIN, workflow_path=None,
        event_name="pull_request", is_private=False, has_overlay=False,
        has_replacement_workflow=False, encrypted_payload="", callback_url=None,
        triggered_by="t", job_filter="test",
        in_transaction=lambda conn, row: conn.execute(
            "UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (fork_run["id"], row["id"])
        ),
    )
    seen = await _execute(app, rerun["id"], monkeypatch)
    assert seen["row"]["status"] == "passed"
    assert seen["secrets"] == {}  # no secrets at all
    assert seen["networks"] == [[]]  # no private network exceptions
    assert seen["event_path"] is not None  # still the pull request's event
    assert seen["job"] == "test"


async def test_a_rerun_of_a_pull_request_run_keeps_its_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path)
    pr_run = _pr_run(app, fork=False)
    _fail(app, pr_run["id"])
    rerun = app.state.service.rerun_failed_jobs(ADMIN_PRINCIPAL, pr_run["id"]).runs[0]
    assert rerun.group == pr_run["run_group"] and rerun.event == "pull_request"
    seen = await _execute(app, rerun.id, monkeypatch)
    assert seen["row"]["status"] == "passed"
    assert seen["event_path"] is not None
    assert seen["job"] == "test"
    assert seen["requested_ref"] == MAIN
    assert seen["secrets"] == {"DEPLOY": "deploy-secret-1", "PLAIN": "plain-2"}


# ---- The same checks as a new run ----


@pytest.mark.parametrize(
    ("refs", "expected"),
    [
        (f"{MAIN}\tHEAD\n{MAIN}\trefs/heads/main\n", {"DEPLOY": "deploy-secret-1", "PLAIN": "plain-2"}),
        # The default branch moved on: the rerun's commit is no longer its latest.
        (f"{NEWER}\tHEAD\n{NEWER}\trefs/heads/main\n", {"PLAIN": "plain-2"}),
    ],
)
async def test_default_branch_only_secrets_are_checked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refs: str, expected: dict[str, str]
) -> None:
    app = _app(tmp_path)
    original = _finished_run(app, jobs={"deploy": "failed"})
    rerun = app.state.service.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs[0]
    seen = await _execute(app, rerun.id, monkeypatch, refs=refs)
    assert seen["requested_ref"] == MAIN
    assert seen["secrets"] == expected
    assert seen["job"] == "deploy"
    assert seen["event_path"] is None


def test_docker_in_jobs_follows_the_current_settings(tmp_path: Path) -> None:
    app = _app(tmp_path, allow_dind_jobs=True)
    svc, db = app.state.service, app.state.db
    repo = svc.create_repo_admin(
        name="dind", git_url="https://github.com/example/dind.git", credential_type="none",
        allow_dind=True,
    )
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="dind", ref="main")).id
    assert db.get_run_resources(run)["allow_dind"] == 1
    db.set_run_commit_sha(run, MAIN)
    _step(db, run, "test", "failed")
    db.finish_run(run, status="failed", exit_code=1)
    svc.update_repo_admin(
        repo["id"], name="dind", git_url="https://github.com/example/dind.git",
        credential_type="none", allow_dind=False,
    )
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, run).runs[0]
    assert not (db.get_run_resources(rerun.id) or {}).get("allow_dind")


def test_limits_are_checked_again(tmp_path: Path) -> None:
    app = _app(tmp_path, ram_budget_mb=4096, cpu_budget=2.0)
    svc, db = app.state.service, app.state.db
    original = _finished_run(app, ram_mb=1024)
    # The run's own request is kept; the repository's new defaults apply otherwise.
    svc.set_resource_limits(
        ADMIN_PRINCIPAL, "app", SetResourceLimitsRequest(ram_mb=512, cpus=0.5)
    )
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs[0]
    res = db.get_run_resources(rerun.id)
    assert (res["requested_ram_mb"], res["ram_limit_source"]) == (1024, "request")
    assert (res["requested_cpus"], res["cpu_limit_source"]) == (0.5, "repo")
    # A request over today's budget is refused, as for a new run.
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE run_resources SET requested_ram_mb = 8192 WHERE run_id = ?", (original,)
        )
    for link in db.list_reruns_of(original):
        db.finish_run(link["id"], status="cancelled")
    with pytest.raises(ValidationApiError):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original)


def test_drain_mode_keeps_reruns_queued(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, worker = app.state.service, app.state.worker
    original = _finished_run(app, jobs={"test": "failed"})
    svc.set_drain_mode(ADMIN_PRINCIPAL, True)
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs[0]
    assert rerun.status == "queued"
    assert worker._claim_next(["slot-0"]) is None
    svc.set_drain_mode(ADMIN_PRINCIPAL, False)
    claimed = worker._claim_next(["slot-0"])
    assert claimed is not None and claimed["id"] == rerun.id


def test_fair_queue_counts_reruns_for_the_token_that_asked(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    busy, _ = _token(app, "busy-agent")
    other, _ = _token(app, "other-agent")
    svc.set_token_queue_limits_admin(busy.token_id, max_active_runs=1, queue_priority=0)
    original = _finished_run(app, jobs={"a": "failed", "b": "failed"}, principal=other)
    a, b = svc.rerun_failed_jobs(busy, original).runs
    params = dict(
        healthy_slots=("slot-0", "slot-1"), ram_budget_mb=None, cpu_budget=None,
        default_run_ram_mb=1024, default_run_cpus=1.0, max_skip_wait_seconds=900,
    )
    assert db.claim_next_run(**params)["id"] == a.id
    assert db.explain_queued_runs(**params)[b.id] == "Waiting for this token's limit of 1 active runs"
    assert db.claim_next_run(**params) is None


# ---- API, MCP and UI ----


def test_api_and_mcp(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _, op = _token(app)
    _, vw = _token(app, "watcher", "viewer")
    original = _finished_run(app)
    passed = _finished_run(app, jobs={"build": "passed"}, status="passed")
    with TestClient(app) as client:
        assert client.post(f"/api/v1/runs/{original}/rerun-failed", headers=_h(vw)).status_code == 403
        bad = client.post(f"/api/v1/runs/{passed}/rerun-failed", headers=_h(op))
        assert bad.status_code == 422 and "no job failed" in bad.json()["detail"]
        resp = client.post(f"/api/v1/runs/{original}/rerun-failed", headers=_h(op))
        assert resp.status_code == 200
        body = resp.json()
        assert body["rerun_of_run_id"] == original and body["jobs"] == ["test", "lint"]
        new_id = body["runs"][0]["id"]
        assert body["runs"][0]["partial"] is True
        assert body["runs"][0]["partial_reason"] == f"partial — reruns failed jobs of run {original}"

        got = client.get(f"/api/v1/runs/{original}", headers=_h(vw)).json()
        assert [r["run_id"] for r in got["reruns"]] == [r["id"] for r in body["runs"]]

        def mcp(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            r = client.post(
                "/mcp", headers=_h(op),
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": tool, "arguments": args}},
            )
            return r.json()

        status = mcp("get_run_status", {"run_id": new_id})["result"]
        text = json.dumps(status)
        assert f"partial \\u2014 reruns failed jobs of run {original}" in text or (
            f"partial — reruns failed jobs of run {original}" in text
        )
        again = mcp("rerun_failed_jobs", {"run_id": original})
        assert "already being rerun" in json.dumps(again)
        missing = mcp("rerun_failed_jobs", {})
        assert "run_id is required" in json.dumps(missing)
        for r in body["runs"]:
            app.state.db.finish_run(r["id"], status="passed", exit_code=0)
        ok = mcp("rerun_failed_jobs", {"run_id": original})["result"]
        assert ok["isError"] is False and "rerun_of_run_id" in json.dumps(ok)


def test_admin_rerun_failed_actions_links_and_errors(tmp_path: Path) -> None:
    app = _app(tmp_path)
    db = app.state.db
    client = TestClient(app)

    def rerun(run_id: str, *, csrf: bool = True) -> Any:
        headers = _admin(client) if csrf else dict(_SAME_SITE)
        return client.post(f"/admin/api/runs/{run_id}/rerun-failed", headers=headers)

    one = _finished_run(app, jobs={"build": "passed", "test": "failed"})
    assert client.get(f"/admin/api/runs/{one}/actions").json()["rerun_jobs"] == ["test"]
    # Without the CSRF token nothing happens.
    resp = rerun(one, csrf=False)
    assert (resp.status_code, resp.json()["code"]) == (403, "csrf_invalid")
    assert db.list_reruns_of(one) == []

    resp = rerun(one)
    assert resp.status_code == 200
    assert resp.json()["rerun_of_run_id"] == one and resp.json()["jobs"] == ["test"]
    [new] = resp.json()["runs"]
    new_id = new["id"]
    assert db.get_run(new_id)["rerun_of_run_id"] == one

    # Each run links to the other.
    rerun_run = client.get(f"/admin/api/runs/{new_id}").json()["run"]
    assert rerun_run["rerun_of_run_id"] == one
    assert rerun_run["partial_reason"] == f"partial — reruns failed jobs of run {one}"
    original = client.get(f"/admin/api/runs/{one}").json()["run"]
    assert [(r["run_id"], r["job"]) for r in original["reruns"]] == [(new_id, "test")]

    # Still being rerun: a clear error, as JSON.
    resp = rerun(one)
    assert resp.status_code == 422 and "already being rerun" in resp.json()["detail"]

    # Several failed jobs: one new run each.
    two = _finished_run(app)
    resp = rerun(two)
    assert resp.status_code == 200 and len(resp.json()["runs"]) == 2
    assert len(db.list_reruns_of(two)) == 2

    # No failed job, or still running: nothing to rerun, so no button.
    passed = _finished_run(app, jobs={"build": "passed"}, status="passed")
    assert client.get(f"/admin/api/runs/{passed}/actions").json()["rerun_jobs"] == []
    queued = app.state.service.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app")).id
    _step(db, queued, "test", "failed")
    assert client.get(f"/admin/api/runs/{queued}/actions").json()["rerun_jobs"] == []


# ---- Review 4: act's own output and timed-out jobs ----


def test_act_pseudo_job_is_never_rerun(tmp_path: Path) -> None:
    """C1: act's plain-text output ("Error: Job 'test' failed") is stored under ``__act__`` and
    ends failed with the run; it isn't a job act can run."""
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
    db.set_run_commit_sha(run.id, MAIN)
    _step(db, run.id, "test", "failed")
    db.upsert_step_log(
        run.id, job_id="__act__", job_name="Runner", step_id="output", step_name="act output",
        stage="Main", status=None, exit_code=None, append_text="Error: Job 'test' failed\n",
    )
    db.finish_run(run.id, status="failed", exit_code=1)

    from act_ci import rerun_failed

    assert rerun_failed.rerunnable_jobs(svc, db.get_run(run.id)) == ["test"]
    result = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, run.id)
    assert [r.job for r in result.runs] == ["test"]
    assert result.jobs == ["test"]


def test_only_act_output_failed_says_nothing_to_rerun(tmp_path: Path) -> None:
    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
    db.set_run_commit_sha(run.id, MAIN)
    db.upsert_step_log(
        run.id, job_id="__act__", job_name="Runner", step_id="output", step_name="act output",
        stage="Main", status=None, exit_code=None, append_text="Error: workflow is not valid\n",
    )
    db.finish_run(run.id, status="failed", exit_code=1)
    with pytest.raises(ValidationApiError, match="no job failed.*Re-run commit"):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, run.id)


def test_jobs_cut_off_by_a_timeout_are_rerun(tmp_path: Path) -> None:
    """C4: a job still running when the run timed out ends ``cancelled``; it's the job most
    worth rerunning, so it counts as failed. A cancelled run's jobs don't."""
    from act_ci import rerun_failed

    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    for status, expected in (("timed_out", ["e2e"]), ("cancelled", [])):
        run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
        db.set_run_commit_sha(run.id, MAIN)
        _step(db, run.id, "build", "passed")
        _step(db, run.id, "e2e", "running")  # hung until the repository's timeout
        db.upsert_step_log(
            run.id, job_id="__act__", job_name="Runner", step_id="output",
            step_name="act output", stage="Main", status=None, exit_code=None,
            append_text="still going\n",
        )
        db.finish_run(run.id, status=status, exit_code=None, error_message="stopped")
        assert rerun_failed.rerunnable_jobs(svc, db.get_run(run.id)) == expected
        if expected:
            result = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, run.id)
            assert [r.job for r in result.runs] == expected
