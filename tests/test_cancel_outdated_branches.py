"""Level 1 tests for cancelling outdated branch runs by default, per repository (ACT-25)."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci.app import create_app
from act_ci.config import load_settings
from act_ci.queue_policy import outdated_branch_name


def _app(tmp_path: Path, *, enabled: bool = True, default_branch: str = ""):
    settings = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        allow_loopback_callbacks=True,
        check_live_host_ram=False,
        docker_binary="nonexistent-docker-cli",
    )
    app = create_app(settings)
    svc = app.state.service
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    svc.create_repo_admin(
        name="other", git_url="https://github.com/example/other.git", credential_type="none"
    )
    svc.set_repo_branch_rules_admin(
        repo["id"], cancel_outdated_branches=enabled, default_branch=default_branch
    )
    _, op = svc.create_token(name="agent", role="operator")
    return app, {"Authorization": f"Bearer {op}"}


def _post(client: TestClient, hdrs, **body) -> dict:
    body.setdefault("repo", "app")
    resp = client.post("/api/v1/runs", headers=hdrs, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _status(app, run_id: str) -> str:
    return app.state.db.get_run(run_id)["status"]


@pytest.mark.parametrize(
    ("ref", "default_branch", "expected"),
    [
        ("feature/login", "", "feature/login"),
        ("refs/heads/feature/login", "", "feature/login"),
        ("refs/heads/1.x", "", "1.x"),
        ("HEAD", "", None),
        ("main", "", None),
        ("master", "", None),
        ("refs/heads/main", "", None),
        ("develop", "develop", None),
        ("refs/heads/develop", "refs/heads/develop", None),
        ("main", "develop", None),  # main and master are always protected
        ("refs/tags/release", "", None),
        ("refs/pull/42/head", "", None),
        ("v1.2.3", "", None),
        ("2.0", "", None),
        ("a1b2c3d", "", None),
        ("0123456789abcdef0123456789abcdef01234567", "", None),
        ("origin/feature", "", None),
        ("", "", None),
    ],
)
def test_which_refs_count_as_branches(ref: str, default_branch: str, expected: str | None) -> None:
    assert outdated_branch_name(ref, default_branch) == expected


def test_off_by_default_keeps_every_branch_run(tmp_path: Path) -> None:
    app, hdrs = _app(tmp_path, enabled=False)
    with TestClient(app) as client:
        first = _post(client, hdrs, ref="feature-x")
        second = _post(client, hdrs, ref="feature-x")
        assert first["id"] != second["id"]
        assert _status(app, first["id"]) == "queued" and first["group"] is None
        assert client.get("/api/v1/repos", headers=hdrs).json()[0][
            "cancel_outdated_branches"
        ] is False


def test_new_branch_run_replaces_the_older_one_without_asking(tmp_path: Path) -> None:
    app, hdrs = _app(tmp_path)
    db = app.state.db
    with TestClient(app) as client:
        running = _post(client, hdrs, ref="feature-x", event="push")
        claimed = app.state.worker._claim_next(["slot-0"])
        assert claimed["id"] == running["id"]
        db.release_run_reservation(running["id"])
        queued = _post(client, hdrs, ref="feature-x", event="pull_request")
        newest = _post(client, hdrs, ref="refs/heads/feature-x", event="pull_request")

        assert newest["group"] == "feature-x"
        assert _status(app, queued["id"]) == "cancelled"
        assert db.get_run(queued["id"])["replaced_by_run_id"] == newest["id"]
        # The running push run is a different event, so it keeps going.
        assert db.get_run(running["id"])["cancel_requested"] == 0

        again = _post(client, hdrs, ref="feature-x", event="push")
        run_row = db.get_run(running["id"])
        assert run_row["status"] == "running" and run_row["cancel_requested"] == 1
        assert run_row["replaced_by_run_id"] == again["id"]
        assert _status(app, newest["id"]) == "queued"  # other event, untouched

        actions = {(a["action"], a["run_id"]) for a in db.list_audit_logs(limit=50)}
        assert ("runs.cancel_outdated", queued["id"]) in actions


def test_other_workflows_branches_and_repositories_are_untouched(tmp_path: Path) -> None:
    app, hdrs = _app(tmp_path)
    with TestClient(app) as client:
        ci = _post(client, hdrs, ref="feature-x", workflow=".github/workflows/ci.yml")
        lint = _post(client, hdrs, ref="feature-x", workflow=".github/workflows/lint.yml")
        other_branch = _post(client, hdrs, ref="feature-y", workflow=".github/workflows/ci.yml")
        other_repo = _post(client, hdrs, repo="other", ref="feature-x", workflow=".github/workflows/ci.yml")
        newer_ci = _post(client, hdrs, ref="feature-x", workflow=".github/workflows/ci.yml", private=True)
        assert _status(app, ci["id"]) == "cancelled"
        for run in (lint, other_branch, other_repo, newer_ci):
            assert _status(app, run["id"]) == "queued"


def test_never_cancels_default_branch_tags_or_commits(tmp_path: Path) -> None:
    app, hdrs = _app(tmp_path, default_branch="develop")
    with TestClient(app) as client:
        for ref in ("main", "master", "develop", "HEAD", "refs/tags/deploy", "v2.1.0", "a1b2c3d4"):
            first = _post(client, hdrs, ref=ref, event="push")
            second = _post(client, hdrs, ref=ref, event="workflow_dispatch")
            assert first["group"] is None and second["group"] is None
            assert _status(app, first["id"]) == "queued", ref

        # Even a request's own group doesn't cancel deploy refs by default...
        main_run = _post(client, hdrs, ref="main", group="pr-7")
        branch_run = _post(client, hdrs, ref="feature-z", group="pr-7")
        _post(client, hdrs, ref="feature-z2", group="pr-7")
        assert _status(app, main_run["id"]) == "queued"
        assert _status(app, branch_run["id"]) == "cancelled"
        # ...unless the request asks for it, as before.
        _post(client, hdrs, ref="feature-z3", group="pr-7", cancel_outdated=True)
        assert _status(app, main_run["id"]) == "cancelled"


def test_identical_queued_runs_are_merged(tmp_path: Path) -> None:
    app, hdrs = _app(tmp_path)
    db = app.state.db
    with TestClient(app) as client:
        first = _post(client, hdrs, ref="main", workflow=".github/workflows/ci.yml")
        same = _post(client, hdrs, ref="main", workflow=".github/workflows/ci.yml")
        assert same["id"] == first["id"] and same["merged_into_existing"] is True
        assert first.get("merged_into_existing") is None
        assert len(db.list_runs(status="queued")) == 1
        audit = [a for a in db.list_audit_logs(limit=5) if a["action"] == "runs.trigger"]
        assert audit[0]["result"] == "noop:merged_into_existing"

        # Anything different gets its own run.
        different = [
            _post(client, hdrs, ref="main", workflow=".github/workflows/lint.yml"),
            _post(client, hdrs, ref="main", workflow=".github/workflows/ci.yml",
                  callback_url="http://127.0.0.1:9/done"),
            _post(client, hdrs, ref="main", workflow=".github/workflows/ci.yml",
                  overlay={"x.txt": "1"}),
            _post(client, hdrs, ref="main", workflow=".github/workflows/ci.yml", private=True),
            _post(client, hdrs, ref="main", workflow=".github/workflows/ci.yml", ram_mb=512),
        ]
        assert len({r["id"] for r in different} | {first["id"]}) == 6

        # A running run is never merged into.
        db.finish_run(first["id"], status="passed", exit_code=0)
        fresh = _post(client, hdrs, ref="main", workflow=".github/workflows/ci.yml")
        assert fresh["id"] != first["id"] and fresh.get("merged_into_existing") is None

        # Same branch twice: the second request merges into the first instead of replacing it.
        b1 = _post(client, hdrs, ref="feature-q")
        b2 = _post(client, hdrs, ref="feature-q")
        assert b2["id"] == b1["id"] and _status(app, b1["id"]) == "queued"


def test_requests_can_set_or_turn_off_the_group(tmp_path: Path) -> None:
    app, hdrs = _app(tmp_path)
    with TestClient(app) as client:
        old = _post(client, hdrs, ref="feature-x", event="push")
        kept = _post(client, hdrs, ref="feature-x", event="push", cancel_outdated=False)
        assert kept["id"] != old["id"] and _status(app, old["id"]) == "queued"
        assert kept.get("group") is None
        no_group = _post(client, hdrs, ref="feature-x", event="push", group="")
        assert no_group["group"] is None and _status(app, old["id"]) == "queued"

        custom = _post(client, hdrs, ref="feature-x", event="push", group="pr-9")
        assert custom["group"] == "pr-9"
        assert _status(app, old["id"]) == "queued"  # different group
        # (A callback makes it differ, otherwise it would merge into the identical old run.)
        explicit = _post(client, hdrs, ref="feature-x", event="push", cancel_outdated=True,
                         callback_url="http://127.0.0.1:9/done")
        assert explicit["group"] == "feature-x"
        assert _status(app, old["id"]) == "cancelled"

        bad = client.post(
            "/api/v1/runs", headers=hdrs, json={"repo": "app", "ref": "main", "cancel_outdated": True}
        )
        assert bad.status_code == 422


def test_mcp_trigger_and_settings_in_ui_api_and_mcp(tmp_path: Path) -> None:
    app, hdrs = _app(tmp_path, enabled=False)
    db = app.state.db
    repo_id = db.get_repo_by_name("app")["id"]
    with TestClient(app) as client:
        page = client.get(f"/repos?edit={repo_id}")
        assert 'name="cancel_outdated_branches"' in page.text
        assert 'name="default_branch"' in page.text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        form = {
            "csrf_token": csrf,
            "name": "app",
            "git_url": "https://github.com/example/app.git",
            "credential_type": "none",
            "default_image": "node:20",
            "timeout_seconds": "600",
            "cancel_outdated_branches": "1",
            "default_branch": "refs/heads/trunk",
        }
        resp = client.post(f"/repos/{repo_id}/edit", data=form, follow_redirects=False)
        assert resp.status_code == 303 and "error" not in resp.headers["location"]
        row = db.get_repo_by_id(repo_id)
        assert row["cancel_outdated_branches"] == 1 and row["default_branch"] == "trunk"
        assert "cancels outdated" in client.get("/repos").text

        bad = client.post(
            f"/repos/{repo_id}/edit", data={**form, "default_branch": "bad name"},
            follow_redirects=False,
        )
        assert "error=" in bad.headers["location"]
        assert db.get_repo_by_id(repo_id)["default_branch"] == "trunk"

        api_repo = next(
            r for r in client.get("/api/v1/repos", headers=hdrs).json() if r["name"] == "app"
        )
        assert api_repo["cancel_outdated_branches"] is True
        assert api_repo["default_branch"] == "trunk"

        def mcp(name: str, args: dict) -> dict:
            return client.post(
                "/mcp",
                headers=hdrs,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": args}},
            ).json()["result"]["structuredContent"]

        listed = {r["name"]: r for r in mcp("list_repos", {})["result"]}
        assert listed["app"]["cancel_outdated_branches"] is True
        first = mcp("trigger_run", {"repo": "app", "ref": "feature-m", "event": "push"})
        trunk = mcp("trigger_run", {"repo": "app", "ref": "trunk", "event": "push"})
        mcp("trigger_run", {"repo": "app", "ref": "feature-m", "event": "workflow_dispatch"})
        mcp("trigger_run", {"repo": "app", "ref": "trunk", "event": "workflow_dispatch"})
        second = mcp("trigger_run", {"repo": "app", "ref": "feature-m", "event": "push",
                                     "workflow": ".github/workflows/ci.yml"})
        assert first["group"] == "feature-m" and second["group"] == "feature-m"
        assert _status(app, trunk["id"]) == "queued"
        assert _status(app, first["id"]) == "queued"  # different workflow
        third = mcp("trigger_run", {"repo": "app", "ref": "feature-m", "event": "push",
                                    "private": True})
        assert _status(app, first["id"]) == "cancelled"
        assert db.get_run(first["id"])["replaced_by_run_id"] == third["id"]

        # Turning the setting off from the UI stops it.
        resp = client.post(
            f"/repos/{repo_id}/edit",
            data={k: v for k, v in form.items() if k != "cancel_outdated_branches"},
            follow_redirects=False,
        )
        assert db.get_repo_by_id(repo_id)["cancel_outdated_branches"] == 0


def test_admin_ui_trigger_without_group_uses_the_branch_group(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    with TestClient(app) as client:
        csrf = re.search(
            r'name="csrf_token" value="([^"]+)"', client.get("/repos").text
        ).group(1)
        for _ in range(2):
            resp = client.post(
                "/runs/trigger",
                data={"csrf_token": csrf, "repo": "app", "ref": "feature-ui", "group": "",
                      "event": "push"},
                follow_redirects=False,
            )
            assert resp.status_code == 303
        runs = app.state.db.list_runs(repo_name="app")
        # Identical requests from the UI merge into one queued run in the branch group.
        assert len(runs) == 1 and runs[0]["run_group"] == "feature-ui"
