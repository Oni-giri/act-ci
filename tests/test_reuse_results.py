"""Level 1 tests for ACT-8: reuse a recent passing result for identical runs (opt-in).

The runner image's ID needs Docker, so these tests replace that one lookup with a fake.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci.admin_auth import CSRF_HEADER
from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.models import Principal, TriggerRunRequest, ValidationApiError
from act_ci.reuse import (
    ReuseInputs,
    compute_reuse_key,
    deployment_reason,
    parse_act_version,
    parse_image_id,
    read_workflow_texts,
    reuse_cutoff_iso,
    validate_reuse_hours,
)
from act_ci.runner import RunnerWorker
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture

IMAGE_A = "sha256:" + "a" * 64
IMAGE_B = "sha256:" + "b" * 64
SECRET_VALUE = "REUSE_TEST_SECRET_VALUE_7731"


def _inputs(**changes: Any) -> ReuseInputs:
    base = ReuseInputs(
        act_ci_version="0.2.1",
        repo_id=1,
        git_url="https://github.com/example/app.git",
        commit_sha="c" * 40,
        workflow_path=None,
        workflow_arg=None,
        event_name=None,
        job=None,
        overlay={},
        replacement_workflow=None,
        secrets={"TOKEN": SECRET_VALUE},
        default_image="catthehacker/ubuntu:act-22.04",
        image_id=IMAGE_A,
        platform_labels=("ubuntu-latest",),
        act_version="0.2.98",
        ram_mb=4096,
        cpus=2.0,
        budgets_enabled=False,
        allow_dind=False,
        concurrent_jobs=1,
        artifact_server=False,
        timeout_seconds=1800,
        is_private=False,
    )
    return dataclasses.replace(base, **changes)


# ---- Pure matching logic ----


def test_reuse_key_is_stable_keyed_and_hides_secrets() -> None:
    key = compute_reuse_key(b"server-key", _inputs())
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    assert key == compute_reuse_key(b"server-key", _inputs())
    assert key != compute_reuse_key(b"another-server-key", _inputs())
    assert SECRET_VALUE not in key


@pytest.mark.parametrize(
    "changes",
    [
        {"repo_id": 2},
        {"git_url": "https://github.com/example/fork.git"},
        {"commit_sha": "d" * 40},
        {"workflow_path": ".github/workflows/ci.yml"},
        {"workflow_arg": ".github/workflows/other.yml"},
        {"event_name": "pull_request"},
        {"job": "unit"},
        {"overlay": {"tests/extra.py": "assert True\n"}},
        {"replacement_workflow": "name: X\n"},
        {"secrets": {"TOKEN": "rotated"}},
        {"secrets": {"TOKEN": SECRET_VALUE, "OTHER": "1"}},
        {"default_image": "ghcr.io/catthehacker/ubuntu:runner-24.04"},
        {"image_id": IMAGE_B},
        {"platform_labels": ("ubuntu-latest", "ubuntu-24.04")},
        {"act_version": "0.2.99"},
        {"act_ci_version": "0.3.0"},
        {"ram_mb": 2048},
        {"cpus": 1.0},
        {"budgets_enabled": True},
        {"allow_dind": True},
        {"concurrent_jobs": 2},
        {"artifact_server": True},
        {"timeout_seconds": 60},
        {"is_private": True},
        {"job_firewall": True},
        {"allowed_networks": ("192.168.1.20/32",)},
        {"pull_request": (("pr_number", "7"),)},
        {"untrusted": True},
        {"cache_read_scopes": ("default",)},
        {"cache_save_scope": "default"},
    ],
)
def test_every_input_changes_the_reuse_key(changes: dict[str, Any]) -> None:
    assert compute_reuse_key(b"k", _inputs(**changes)) != compute_reuse_key(b"k", _inputs())


def test_every_reuse_input_field_is_covered_by_the_test_above() -> None:
    covered = {
        "repo_id", "git_url", "commit_sha", "workflow_path", "workflow_arg", "event_name",
        "job", "overlay", "replacement_workflow", "secrets", "default_image", "image_id",
        "platform_labels", "act_version", "act_ci_version", "ram_mb", "cpus",
        "budgets_enabled", "allow_dind", "concurrent_jobs", "artifact_server",
        "timeout_seconds", "is_private", "job_firewall", "allowed_networks", "pull_request",
        "untrusted", "cache_read_scopes", "cache_save_scope",
    }
    assert {f.name for f in dataclasses.fields(ReuseInputs)} == covered


@pytest.mark.parametrize(
    ("event", "workflows", "expected"),
    [
        (None, {".github/workflows/ci.yml": "name: CI\non: [push]\n"}, None),
        ("push", {}, None),
        ("deployment", {}, "deployment"),
        ("release", {}, "release"),
        (None, {".github/workflows/deploy.yml": "name: CI\n"}, "deployment or release"),
        (None, {".github/workflows/ci.yml": "name: Publish package\n"}, "deployment or release"),
        (
            None,
            {".github/workflows/ci.yml": "jobs:\n  ship:\n    environment: production\n"},
            "deployment environment",
        ),
        (
            None,
            {".github/workflows/ci.yml": "jobs:\n  ship:\n    environment:\n      name: prod\n"},
            "deployment environment",
        ),
        (None, None, "couldn't be read"),
    ],
)
def test_deployments_are_never_reused(
    event: str | None, workflows: dict[str, str] | None, expected: str | None
) -> None:
    reason = deployment_reason(event, workflows)
    if expected is None:
        assert reason is None
    else:
        assert reason is not None and expected in reason


def test_read_workflow_texts_follows_act_and_refuses_symlinks(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / ".github/workflows/sub").mkdir(parents=True)
    (ws / ".github/workflows/ci.yml").write_text("name: CI\n")
    (ws / ".github/workflows/sub/more.yaml").write_text("name: More\n")
    (ws / ".github/workflows/notes.txt").write_text("ignored\n")
    texts = read_workflow_texts(ws, None)
    assert texts == {
        ".github/workflows/ci.yml": "name: CI\n",
        ".github/workflows/sub/more.yaml": "name: More\n",
    }
    assert read_workflow_texts(ws, ".github/workflows/ci.yml") == {
        ".github/workflows/ci.yml": "name: CI\n"
    }
    assert read_workflow_texts(ws, "missing.yml") == {}

    outside = tmp_path / "outside.yml"
    outside.write_text("name: Outside\n")
    (ws / ".github/workflows/link.yml").symlink_to(outside)
    assert read_workflow_texts(ws, None) is None
    assert read_workflow_texts(ws, ".github/workflows/link.yml") is None


def test_small_parsers_and_limits() -> None:
    assert parse_act_version("act version 0.2.98\n") == "0.2.98"
    assert parse_act_version("garbage") is None
    assert parse_image_id(f"{IMAGE_A}\n") == IMAGE_A
    assert parse_image_id("Error: No such image") is None
    assert parse_image_id(f"{IMAGE_A}\n{IMAGE_B}\n") is None
    assert validate_reuse_hours(0) == 0
    assert validate_reuse_hours("24") == 24
    assert validate_reuse_hours("") == 0
    for bad in (-1, 169, "1.5", 1.5, "x", True, None):
        with pytest.raises(ValueError):
            validate_reuse_hours(bad)
    assert reuse_cutoff_iso(1) < reuse_cutoff_iso(0)


# ---- Settings, API and UI ----


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        docker_binary="nonexistent-docker-cli",  # never Docker: the image ID lookup is faked
        master_key_env="reuse-test-master-key-minimum-32-bytes!!",
        csrf_secret_env="reuse-test-csrf-secret-minimum-32-bytes!",
    )
    return dataclasses.replace(base, **overrides)


_SAME_SITE = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}


def _admin(client: TestClient) -> dict[str, str]:
    """Headers of a change sent by the admin app: same site, with the session's CSRF token."""
    token = client.get("/admin/api/session").json()["csrf_token"]
    return {**_SAME_SITE, CSRF_HEADER: token}


def test_reuse_is_off_by_default_and_set_per_repository(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    svc = app.state.service
    plain = svc.create_repo_admin(name="plain", git_url="https://github.com/e/plain.git")
    assert plain["reuse_max_age_hours"] == 0
    on = svc.create_repo_admin(
        name="on", git_url="https://github.com/e/on.git", reuse_max_age_hours=24
    )
    assert on["reuse_max_age_hours"] == 24
    with pytest.raises(ValidationApiError):
        svc.create_repo_admin(
            name="bad", git_url="https://github.com/e/bad.git", reuse_max_age_hours=500
        )
    # Leaving it out of an update keeps it.
    kept = svc.update_repo_admin(on["id"], name="on", git_url=on["git_url"], credential_type="global")
    assert kept["reuse_max_age_hours"] == 24

    with TestClient(app) as client:
        listed = {r["name"]: r for r in client.get("/admin/api/repos").json()["repos"]}
        assert listed["on"]["reuse_max_age_hours"] == 24
        assert listed["plain"]["reuse_max_age_hours"] == 0
        # CSRF is required.
        resp = client.put(
            f"/admin/api/repos/{plain['id']}", json={"reuse_max_age_hours": 6}, headers=_SAME_SITE
        )
        assert (resp.status_code, resp.json()["code"]) == (403, "csrf_invalid")
        resp = client.put(
            f"/admin/api/repos/{plain['id']}",
            json={"reuse_max_age_hours": 6},
            headers=_admin(client),
        )
        assert resp.status_code == 200 and resp.json()["reuse_max_age_hours"] == 6
        assert svc.db.get_repo_by_id(plain["id"])["reuse_max_age_hours"] == 6
        # Out of range is refused.
        resp = client.put(
            f"/admin/api/repos/{plain['id']}",
            json={"reuse_max_age_hours": 500},
            headers=_admin(client),
        )
        assert resp.status_code == 422
        assert svc.db.get_repo_by_id(plain["id"])["reuse_max_age_hours"] == 6

        _, token = svc.create_token(name="op", role="operator")
        repos = client.get("/api/v1/repos", headers={"Authorization": f"Bearer {token}"}).json()
        assert {r["name"]: r["reuse_max_age_hours"] for r in repos} == {"on": 24, "plain": 6}
        tools = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        ).json()["result"]["tools"]
        props = next(t for t in tools if t["name"] == "trigger_run")["inputSchema"]["properties"]
        assert "reuse" in props


def test_find_reusable_run_only_matches_recent_real_passes(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    svc = app.state.service
    db = svc.db
    svc.create_repo_admin(name="r", git_url="https://github.com/e/r.git")

    def make(status: str, *, private: bool = False, key: str = "k1") -> str:
        run = svc.trigger_run(
            ADMIN_PRINCIPAL, TriggerRunRequest(repo="r", private=private)
        )
        db.set_run_reuse_key(run.id, key)
        db.finish_run(run.id, status=status, exit_code=0 if status == "passed" else 1)
        return run.id

    failed = make("failed")
    new = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="r")).id
    repo_id = db.get_repo_by_name("r")["id"]

    def find(private: bool = False, hours: int = 24) -> str | None:
        row = db.find_reusable_run(
            repo_id=repo_id,
            reuse_key="k1",
            is_private=private,
            finished_since=reuse_cutoff_iso(hours),
            exclude_run_id=new,
        )
        return row["id"] if row else None

    assert find() is None  # a failed run is never reused
    passed = make("passed")
    assert failed != passed
    assert find() == passed
    assert find(private=True) is None  # privacy must match
    private_pass = make("passed", private=True)
    assert find(private=True) == private_pass

    # A reused result is never a source itself.
    reused = make("passed")
    db.set_run_reused_from(reused, passed)
    assert find() == passed

    # Too old.
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET finished_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?", (passed,)
        )
    assert find() is None


# ---- Runner path (fake act, fake image ID) ----


class _Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reuse_hours: int = 24):
        self.repo_dir = tmp_path / "fixture-repo"
        self.sha = init_local_git_fixture(self.repo_dir)
        self.args_log = tmp_path / "act-args.jsonl"
        stub = tmp_path / "stub_act.py"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:] == ['--version']:\n"
            "    print('act version 0.2.98')\n"
            "    sys.exit(0)\n"
            f"open({str(self.args_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "print(json.dumps({'jobID':'test','job':'Test','stepID':'s1','step':'Run',"
            "'stage':'Main','executionResult':'success','msg':'ok'}), flush=True)\n",
            encoding="utf-8",
        )
        stub.chmod(os.stat(stub).st_mode | stat.S_IEXEC)
        self.app = create_app(_settings(tmp_path, act_binary=str(stub), enable_worker=True))
        self.svc = self.app.state.service
        self.worker: RunnerWorker = self.app.state.worker
        self.image_id: str | None = IMAGE_A

        async def fake_image_id(slot: Any, image: str) -> str | None:
            return self.image_id

        monkeypatch.setattr(self.worker, "_image_id", fake_image_id)
        self.repo = self.svc.create_repo_admin(
            name="local",
            git_url=str(self.repo_dir),
            secrets_dict={"TOKEN": SECRET_VALUE},
            reuse_max_age_hours=reuse_hours,
        )

    def act_calls(self) -> int:
        if not self.args_log.exists():
            return 0
        return sum(1 for line in self.args_log.read_text().splitlines() if "-C" in json.loads(line))

    async def run(self, **kwargs: Any):
        kwargs.setdefault("ref", self.sha)
        run = self.svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local", **kwargs))
        return await self.wait(run.id)

    async def wait(self, run_id: str):
        for _ in range(200):
            status = self.svc.get_run_status(ADMIN_PRINCIPAL, run_id)
            if status.status not in ("queued", "running"):
                return status
            await asyncio.sleep(0.03)
        raise AssertionError(f"{run_id} did not finish")


@pytest.mark.asyncio
async def test_identical_run_reuses_a_recent_pass_and_differences_do_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch)
    svc = env.svc
    await env.worker.start()
    try:
        first = await env.run()
        assert first.status == "passed" and not first.reused
        assert env.act_calls() == 1
        key = svc.db.get_run(first.id)["reuse_key"]
        assert key and re.fullmatch(r"[0-9a-f]{64}", key)

        # Same everything: act doesn't run, and the run links to the original.
        second = await env.run()
        assert second.status == "passed"
        assert second.reused is True
        assert second.reused_from_run_id == first.id
        assert second.commit_sha == env.sha
        assert env.act_calls() == 1
        logs = svc.get_run_logs(ADMIN_PRINCIPAL, second.id)
        assert first.id in logs.raw_log and "nothing was run" in logs.raw_log
        assert env.worker._callback_result_details(second.id) == {
            "reused_from_run_id": first.id
        }
        # A branch name that resolves to the same commit also matches (checked after checkout).
        by_branch = await env.run(ref="main")
        assert by_branch.reused_from_run_id == first.id

        # Each difference runs act again.
        expected_calls = 1
        for kwargs in (
            {"reuse": False},
            {"private": True},
            {"job": "test"},
            {"event": "pull_request"},
            {"overlay": {"extra.txt": "x\n"}},
            {"ram_mb": 1024},
        ):
            run = await env.run(**kwargs)
            expected_calls += 1
            assert not run.reused, kwargs
            assert env.act_calls() == expected_calls, kwargs

        env.image_id = IMAGE_B  # the runner image changed
        assert not (await env.run()).reused
        expected_calls += 1

        svc.update_repo_admin(  # a secret changed
            env.repo["id"],
            name="local",
            git_url=str(env.repo_dir),
            credential_type="global",
            secrets_updates={"TOKEN": "rotated-value"},
        )
        assert not (await env.run()).reused
        expected_calls += 1
        assert (await env.run()).reused
        assert env.act_calls() == expected_calls
    finally:
        await env.worker.stop()

    # Secrets are never stored in clear.
    assert SECRET_VALUE.encode() not in svc.settings.db_path.read_bytes()


@pytest.mark.asyncio
async def test_run_again_always_runs_and_keeps_the_run_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch)
    await env.worker.start()
    try:
        first = await env.run(job="test", overlay={"extra.txt": "x\n"}, private=True)
        reused = await env.run(job="test", overlay={"extra.txt": "x\n"}, private=True)
        assert reused.reused_from_run_id == first.id
        assert env.act_calls() == 1
        # Viewers still see that a private run's result was reused, but not the details.
        viewer = Principal(role="viewer", token_id=None, token_name="v", source="api")
        seen = env.svc.get_run_status(viewer, reused.id)
        assert seen.reused is True and seen.reused_from_run_id is None

        # No lifespan here: the worker already runs on this test's event loop.
        client = TestClient(env.app)
        shown = client.get(f"/admin/api/runs/{reused.id}").json()["run"]
        assert shown["reused"] is True and shown["reused_from_run_id"] == first.id
        listed = {r["id"]: r for r in client.get("/admin/api/runs").json()["runs"]}
        assert listed[reused.id]["reused"] is True
        resp = client.post(f"/admin/api/runs/{reused.id}/run-again", headers=_SAME_SITE)
        assert (resp.status_code, resp.json()["code"]) == (403, "csrf_invalid")
        resp = client.post(f"/admin/api/runs/{reused.id}/run-again", headers=_admin(client))
        assert resp.status_code == 200
        again_id = resp.json()["id"]
        assert again_id != reused.id and resp.json()["reused"] is False
        again = await env.wait(again_id)
        assert again.status == "passed" and not again.reused
        assert env.act_calls() == 2
        row = env.svc.db.get_run(again_id)
        assert row["requested_ref"] == env.sha
        assert row["job_filter"] == "test"
        assert row["is_private"] == 1
        assert row["has_overlay"] == 1
        assert row["skip_reuse"] == 1
        assert row["reuse_key"] == env.svc.db.get_run(first.id)["reuse_key"]
    finally:
        await env.worker.stop()


@pytest.mark.asyncio
async def test_no_reuse_when_off_for_deployments_or_without_the_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch, reuse_hours=0)
    svc = env.svc
    await env.worker.start()
    try:
        # Off (the default): always runs, and no key is stored.
        a = await env.run()
        b = await env.run()
        assert not a.reused and not b.reused
        assert svc.db.get_run(a.id)["reuse_key"] is None
        assert env.act_calls() == 2

        svc.db.set_repo_reuse_max_age_hours(env.repo["id"], 24)

        # A deployment workflow always runs and is never a source.
        deploy_wf = "name: CI\non: [push]\njobs:\n  ship:\n    environment: production\n"
        d1 = await env.run(replacement_workflow=deploy_wf)
        d2 = await env.run(replacement_workflow=deploy_wf)
        assert not d1.reused and not d2.reused
        assert svc.db.get_run(d1.id)["reuse_key"] is None
        assert "Deployments always run" in svc.get_run_logs(ADMIN_PRINCIPAL, d2.id).raw_log
        assert not (await env.run(event="deployment")).reused
        assert env.act_calls() == 5

        # The runner image isn't pulled yet: no reuse, but the key is stored after the pass.
        env.image_id = None
        first = await env.run()
        assert not first.reused
        assert svc.db.get_run(first.id)["reuse_key"] is None
        assert "runner image" in svc.get_run_logs(ADMIN_PRINCIPAL, first.id).raw_log
    finally:
        await env.worker.stop()


@pytest.mark.asyncio
async def test_key_is_stored_after_a_pass_that_pulled_the_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch)
    answers = [None, IMAGE_A]  # missing before act, present after act pulled it

    async def fake_image_id(slot: Any, image: str) -> str | None:
        return answers.pop(0) if answers else IMAGE_A

    monkeypatch.setattr(env.worker, "_image_id", fake_image_id)
    await env.worker.start()
    try:
        first = await env.run()
        assert not first.reused
        assert env.svc.db.get_run(first.id)["reuse_key"]
        second = await env.run()
        assert second.reused_from_run_id == first.id
        assert env.act_calls() == 1
    finally:
        await env.worker.stop()
