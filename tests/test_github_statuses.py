"""ACT-5: post run results to GitHub commits (opt-in). Fake GitHub only."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from act_ci import github_store as store
from act_ci.github_integration import status_context, status_for_run
from act_ci.models import Principal, TriggerRunRequest, ValidationApiError
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pr_runs, pull, sha

ADMIN = Principal(role="admin", token_id=None, token_name="admin-ui", source="admin")
STATUS_TOKEN = "github_pat_STATUS_only_0123456789"


def _setup(tmp_path: Path, *, base_url: str = "", statuses: bool = True):
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app, statuses=statuses)
    app.state.github.save_tokens_admin(status_token=STATUS_TOKEN, public_base_url=base_url)
    return fake, app


async def _pr_run(app, fake: FakeGitHub, head: str, number: int = 1) -> dict:
    if not app.state.db.list_runs() and not fake.pulls.get("example/app"):
        await app.state.github.poll_once()  # baseline
    fake.pulls["example/app"] = [pull(number, head)]
    await app.state.github.poll_once()
    return [r for r in pr_runs(app) if r["requested_ref"] == head][0]


def test_status_mapping_and_context_names() -> None:
    assert status_for_run({"status": "queued"})[0] == "pending"
    assert status_for_run({"status": "running"})[0] == "pending"
    assert status_for_run({"status": "passed"}) == ("success", "Passed in Act-CI")
    assert status_for_run({"status": "failed", "exit_code": 2}) == (
        "failure", "Failed in Act-CI (exit code 2)"
    )
    assert status_for_run({"status": "timed_out"}) == ("failure", "Timed out in Act-CI")
    assert status_for_run({"status": "cancelled"}) == ("error", "Cancelled in Act-CI")
    assert status_for_run({"status": "cancelled", "replaced_by_run_id": "run_x"})[1].startswith(
        "Cancelled: replaced"
    )
    assert status_context({"workflow_path": None}, is_pr=False) == "act-ci/all"
    assert status_context({"workflow_path": ".github/workflows/ci.yml"}, is_pr=False) == "act-ci/ci.yml"
    assert status_context({"workflow_path": None}, is_pr=True) == "act-ci/pr/all"


@pytest.mark.asyncio
async def test_off_by_default_nothing_is_posted(tmp_path: Path) -> None:
    fake, app = _setup(tmp_path, statuses=False)
    await _pr_run(app, fake, sha("a"))
    run = app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))
    app.state.db.set_run_commit_sha(run.id, sha("main"))
    app.state.db.finish_run(run.id, status="passed", exit_code=0)
    assert await app.state.github.publish_statuses_once() == 0
    assert fake.statuses == []


@pytest.mark.asyncio
async def test_pending_on_queue_then_the_final_result_on_the_tested_commit(tmp_path: Path) -> None:
    fake, app = _setup(tmp_path, base_url="https://ci.example.com/")
    gh = app.state.github
    run = await _pr_run(app, fake, sha("head"))

    assert await gh.publish_statuses_once() == 1
    pending = fake.statuses[-1]
    assert pending["repo"] == "example/app" and pending["sha"] == sha("head")
    assert pending["state"] == "pending"
    assert pending["context"] == "act-ci/pr/all"
    assert pending["target_url"] == f"https://ci.example.com/runs/{run['id']}"
    assert run["id"] in pending["description"]
    assert pending["auth"] == f"Bearer {STATUS_TOKEN}"

    # Running is still pending: nothing new to post.
    with app.state.db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (run["id"],))
    assert await gh.publish_statuses_once() == 0

    app.state.db.set_run_commit_sha(run["id"], sha("head"))
    app.state.db.finish_run(run["id"], status="timed_out", exit_code=-1)
    assert await gh.publish_statuses_once() == 1
    final = fake.statuses[-1]
    assert final["state"] == "failure" and final["description"].startswith("Timed out")
    assert final["sha"] == sha("head")
    assert await gh.publish_statuses_once() == 0
    assert len(fake.statuses) == 2


@pytest.mark.asyncio
async def test_branch_runs_post_once_the_commit_is_known_and_without_a_link(tmp_path: Path) -> None:
    fake, app = _setup(tmp_path)
    gh = app.state.github
    run = app.state.service.trigger_run(
        ADMIN, TriggerRunRequest(repo="app", ref="main", workflow=".github/workflows/ci.yml")
    )
    # The branch hasn't been resolved to a commit yet.
    assert await gh.publish_statuses_once() == 0
    app.state.db.set_run_commit_sha(run.id, sha("main"))
    app.state.db.finish_run(run.id, status="cancelled", exit_code=-1)
    assert await gh.publish_statuses_once() == 1
    st = fake.statuses[-1]
    assert st == {
        "repo": "example/app", "sha": sha("main"), "auth": f"Bearer {STATUS_TOKEN}",
        "state": "error", "context": "act-ci/ci.yml",
        "description": f"Cancelled in Act-CI · {run.id}",
    }


@pytest.mark.asyncio
async def test_private_overlay_and_older_runs_never_post(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app, statuses=False)
    app.state.github.save_tokens_admin(status_token=STATUS_TOKEN)
    svc = app.state.service
    before = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))
    repo = app.state.db.get_repo_by_name("app")
    app.state.github.set_repo_options_admin(repo["id"], pr_auto_run=True, post_statuses=True)
    private = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main", private=True))
    overlay = svc.trigger_run(
        ADMIN, TriggerRunRequest(repo="app", ref="main", overlay={"x.txt": "y"})
    )
    for r in (before, private, overlay):
        app.state.db.set_run_commit_sha(r.id, sha("main"))
        app.state.db.finish_run(r.id, status="passed", exit_code=0)
    assert await app.state.github.publish_statuses_once() == 0
    assert fake.statuses == []


@pytest.mark.asyncio
async def test_an_older_run_never_overwrites_a_newer_result(tmp_path: Path) -> None:
    fake, app = _setup(tmp_path)
    svc, gh = app.state.service, app.state.github
    old = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))
    new = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))
    for r in (old, new):
        app.state.db.set_run_commit_sha(r.id, sha("same"))
    app.state.db.finish_run(new.id, status="passed", exit_code=0)
    await gh.publish_statuses_once()
    assert [s["state"] for s in fake.statuses] == ["pending", "success"]
    app.state.db.finish_run(old.id, status="failed", exit_code=1)
    await gh.publish_statuses_once()
    assert [s["state"] for s in fake.statuses] == ["pending", "success"]


@pytest.mark.asyncio
async def test_github_being_unreachable_never_changes_the_run(tmp_path: Path, caplog) -> None:
    fake, app = _setup(tmp_path)
    gh = app.state.github
    run = await _pr_run(app, fake, sha("x"))
    fake.unreachable = True
    caplog.set_level(logging.WARNING, logger="act_ci.github")
    assert await gh.publish_statuses_once() == 0
    assert app.state.db.get_run(run["id"])["status"] == "queued"
    row = store.get_commit_status(app.state.db, run["id"])
    assert row["attempts"] == 1 and row["done"] == 0 and row["next_attempt_at"]
    # Waiting before trying again.
    assert await gh.publish_statuses_once() == 0
    assert store.get_commit_status(app.state.db, run["id"])["attempts"] == 1

    app.state.db.finish_run(run["id"], status="passed", exit_code=0)
    for _ in range(10):
        with app.state.db.connection(write=True) as conn:
            conn.execute("UPDATE github_commit_statuses SET next_attempt_at = NULL")
        await gh.publish_statuses_once()
    row = store.get_commit_status(app.state.db, run["id"])
    assert row["done"] == 1 and row["posted_state"] is None
    assert app.state.db.get_run(run["id"])["status"] == "passed"
    assert STATUS_TOKEN not in caplog.text

    # A server error from GitHub is handled the same way.
    fake.unreachable = False
    fake.status_fail = True
    run2 = await _pr_run(app, fake, sha("y"))
    await gh.publish_statuses_once()
    assert store.get_commit_status(app.state.db, run2["id"])["last_error"].startswith("GitHub answered 502")
    assert app.state.db.get_run(run2["id"])["status"] == "queued"


@pytest.mark.asyncio
async def test_rate_limits_pause_status_posting(tmp_path: Path) -> None:
    fake, app = _setup(tmp_path)
    run = await _pr_run(app, fake, sha("x"))
    fake.rate_limited = True
    assert await app.state.github.publish_statuses_once() == 0
    sent = len(fake.requests)
    assert await app.state.github.publish_statuses_once() == 0
    assert len(fake.requests) == sent
    assert app.state.db.get_run(run["id"])["status"] == "queued"


@pytest.mark.asyncio
async def test_without_a_status_token_nothing_is_sent(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app, statuses=True)
    run = app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))
    app.state.db.set_run_commit_sha(run.id, sha("m"))
    app.state.db.finish_run(run.id, status="passed", exit_code=0)
    assert await app.state.github.publish_statuses_once() == 0
    assert fake.requests == []


def test_tokens_are_encrypted_masked_and_never_returned(tmp_path: Path) -> None:
    fake, app = _setup(tmp_path)
    app.state.github.save_tokens_admin(read_token="github_pat_READ_only_987654321")
    raw = app.state.db.db_path.read_bytes()
    assert STATUS_TOKEN.encode() not in raw
    assert b"github_pat_READ_only_987654321" not in raw
    settings = store.get_settings(app.state.db)
    assert app.state.secret_box.decrypt_str(settings["encrypted_status_token"]) == STATUS_TOKEN

    svc = app.state.service
    run = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))
    app.state.db.finish_run(
        run.id, status="failed", exit_code=1,
        error_message=f"leaked {STATUS_TOKEN} and github_pat_READ_only_987654321",
    )
    shown = svc.get_run_status(ADMIN, run.id).error_message
    assert STATUS_TOKEN not in shown and "READ_only" not in shown
    listed = svc.list_runs(ADMIN)[0].error_message
    assert STATUS_TOKEN not in listed

    view = app.state.github.settings_view()
    assert view["has_status_token"] and STATUS_TOKEN not in str(view)

    # Blank keeps the saved token; the remove box removes it.
    app.state.github.save_tokens_admin()
    assert app.state.github.status_token() == STATUS_TOKEN
    app.state.github.save_tokens_admin(clear_status_token=True)
    assert app.state.github.status_token() == ""
    with pytest.raises(ValidationApiError):
        app.state.github.save_tokens_admin(status_token="two words")


@pytest.mark.parametrize(
    "url,ok",
    [
        ("", True),
        ("https://ci.example.com", True),
        ("http://umbrel.local:8755/", True),
        ("javascript:alert(1)", False),
        ("https://ci.example.com/?x=1", False),
        ("https://user:pw@ci.example.com", False),
        ("ftp://ci.example.com", False),
    ],
)
def test_public_link_address_is_validated(tmp_path: Path, url: str, ok: bool) -> None:
    app = make_app(tmp_path, FakeGitHub())
    if ok:
        app.state.github.save_tokens_admin(public_base_url=url)
    else:
        with pytest.raises(ValidationApiError):
            app.state.github.save_tokens_admin(public_base_url=url)


def test_github_settings_save_through_the_admin_api(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from act_ci.admin_auth import CSRF_HEADER

    app = make_app(tmp_path, FakeGitHub())
    repo = app.state.service.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    with TestClient(app) as client:
        csrf = {CSRF_HEADER: client.get("/admin/api/session").json()["csrf_token"]}
        resp = client.put(
            "/admin/api/github/settings",
            json={"status_token": STATUS_TOKEN, "public_base_url": ""},
            headers=csrf,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["has_status_token"] is True
        assert STATUS_TOKEN not in resp.text
        resp = client.put(
            f"/admin/api/github/repos/{repo['id']}",
            json={"pr_auto_run": False, "post_statuses": True},
            headers=csrf,
        )
        assert resp.status_code == 200, resp.text
        shown = client.get("/admin/api/github")
        assert shown.json()["settings"]["has_status_token"] is True
        assert STATUS_TOKEN not in shown.text
    opts = store.get_repo_settings(app.state.db, repo["id"])
    assert opts["post_statuses"] == 1 and opts["pr_auto_run"] == 0
    assert app.state.github.status_token() == STATUS_TOKEN
