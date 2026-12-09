"""ACT-2: run CI automatically for new PR commits (opt-in), by checking GitHub. Fake GitHub only."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from act_ci import github_store as store
from act_ci.db import Database
from act_ci.github import parse_github_repo, pull_request_head
from act_ci.models import Principal, TriggerRunRequest
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pr_runs, pull, sha

ADMIN = Principal(role="admin", token_id=None, token_name="admin-ui", source="admin")


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/example/app.git", ("example", "app")),
        ("https://github.com/example/app", ("example", "app")),
        ("git@github.com:example/app.git", ("example", "app")),
        ("ssh://git@github.com/example/app.git", ("example", "app")),
        ("https://GitHub.com/Example/My.App/", ("Example", "My.App")),
        ("https://gitlab.com/example/app.git", None),
        ("https://github.com.evil.test/example/app.git", None),
        ("https://github.com/example/app/extra", None),
        ("https://github.com/example/..", None),
        ("/srv/repos/app", None),
    ],
)
def test_only_github_com_repositories_are_recognised(url, expected) -> None:
    assert parse_github_repo(url) == expected


def test_malformed_pull_requests_are_ignored() -> None:
    assert pull_request_head({"number": 1, "head": {"sha": "nothex"}, "base": {}}) is None
    assert pull_request_head({"number": "1"}) is None
    assert pull_request_head(None) is None
    assert pull_request_head(pull(3, sha(1))).number == 3


def test_migration_14_is_recorded_and_everything_is_off_by_default(tmp_path: Path) -> None:
    db = Database(tmp_path / "x.db")
    with db.connection() as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = 14").fetchone()
    # Re-opening an existing database is a no-op.
    Database(tmp_path / "x.db")
    settings = store.get_settings(db)
    assert settings["webhook_enabled"] == 0
    assert settings["encrypted_read_token"] == "" and settings["encrypted_status_token"] == ""


@pytest.mark.asyncio
async def test_nothing_is_checked_until_a_repository_opts_in(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    app.state.service.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    fake.pulls["example/app"] = [pull(1, sha(1))]
    assert await app.state.github.poll_once() == {}
    await app.state.github.publish_statuses_once()
    assert fake.requests == []
    assert app.state.db.list_runs() == []


@pytest.mark.asyncio
async def test_each_new_pr_commit_runs_once_with_cancel_outdated(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    gh = app.state.github
    add_github_repo(app)
    fake.pulls["example/app"] = [pull(1, sha("old-1")), pull(2, sha("pr2-a"))]

    # PRs already open when auto-runs are turned on are recorded, not run.
    assert await gh.poll_once() == {"app": "baseline"}
    assert pr_runs(app) == []

    # A new commit on PR 1 runs once.
    fake.pulls["example/app"] = [pull(1, sha("new-1")), pull(2, sha("pr2-a"))]
    assert await gh.poll_once() == {"app": "ok"}
    runs = pr_runs(app)
    assert len(runs) == 1
    run1 = runs[0]
    assert run1["requested_ref"] == sha("new-1")
    assert run1["run_group"] == "pr-1"
    assert run1["event_name"] == "pull_request"
    assert run1["status"] == "queued"
    assert run1["triggered_by"] == "github-pr (poll)"

    # Seeing the same commit again doesn't start anything.
    await gh.poll_once()
    await gh.poll_once()
    assert len(pr_runs(app)) == 1

    # A new commit on PR 2 doesn't touch PR 1's run.
    fake.pulls["example/app"] = [pull(1, sha("new-1")), pull(2, sha("pr2-b"))]
    await gh.poll_once()
    assert app.state.db.get_run(run1["id"])["status"] == "queued"
    assert len(pr_runs(app)) == 2

    # Another commit on PR 1 replaces its outdated run.
    fake.pulls["example/app"] = [pull(1, sha("newer-1")), pull(2, sha("pr2-b"))]
    await gh.poll_once()
    old = app.state.db.get_run(run1["id"])
    assert old["status"] == "cancelled"
    assert old["replaced_by_run_id"]
    newest = app.state.db.get_run(old["replaced_by_run_id"])
    assert newest["requested_ref"] == sha("newer-1")
    pr2_runs = [r for r in pr_runs(app) if r["run_group"] == "pr-2"]
    assert [r["status"] for r in pr2_runs] == ["queued"]


@pytest.mark.asyncio
async def test_branch_runs_without_a_group_are_never_cancelled(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app)
    await app.state.github.poll_once()  # baseline
    main_run = app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))
    fake.pulls["example/app"] = [pull(1, sha("a"))]
    await app.state.github.poll_once()
    fake.pulls["example/app"] = [pull(1, sha("b"))]
    await app.state.github.poll_once()
    assert app.state.db.get_run(main_run.id)["status"] == "queued"


@pytest.mark.asyncio
async def test_commits_run_once_after_a_restart(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app)
    await app.state.github.poll_once()
    fake.pulls["example/app"] = [pull(7, sha("x"))]
    await app.state.github.poll_once()
    assert len(pr_runs(app)) == 1

    restarted = make_app(tmp_path, fake)
    await restarted.state.github.poll_once()
    await restarted.state.github.poll_once()
    assert len(pr_runs(restarted)) == 1


@pytest.mark.asyncio
async def test_a_failed_check_is_retried_and_still_runs_once(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app)
    await app.state.github.poll_once()
    fake.pulls["example/app"] = [pull(1, sha("x"))]
    fake.fail_repos.add("example/app")
    assert await app.state.github.poll_once() == {"app": "error"}
    assert pr_runs(app) == []
    fake.fail_repos.clear()
    await app.state.github.poll_once()
    await app.state.github.poll_once()
    assert len(pr_runs(app)) == 1


def test_a_duplicate_claim_rolls_the_run_back(tmp_path: Path) -> None:
    """Even if two checks race, the database only keeps one run per PR commit."""
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    repo = add_github_repo(app)
    head = pull_request_head(pull(1, sha("race")))
    with app.state.db.connection(write=True) as conn:
        store.insert_pr_commit(
            conn, repo_id=repo["id"], pr_number=1, head_sha=head.head_sha, head_ref="f",
            base_ref="main", head_repo="example/app", is_fork=False, state="started",
            source="webhook",
        )

    def claim(conn, run_row):
        store.insert_pr_commit(
            conn, repo_id=repo["id"], pr_number=1, head_sha=head.head_sha, head_ref="f",
            base_ref="main", head_repo="example/app", is_fork=False, state="started",
            source="poll", run_id=run_row["id"],
        )

    with pytest.raises(sqlite3.IntegrityError):
        app.state.github._queue_pr_run(
            repo, 1, head.head_sha, untrusted=False, triggered_by="t", in_transaction=claim
        )
    assert app.state.db.list_runs() == []


@pytest.mark.asyncio
async def test_github_errors_and_rate_limits_do_not_affect_other_runs(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    gh = app.state.github
    add_github_repo(app, "broken", "https://github.com/example/broken.git")
    add_github_repo(app, "app")
    await gh.poll_once()
    manual = app.state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main"))

    # One repository failing doesn't stop the others.
    fake.fail_repos.add("example/broken")
    fake.pulls["example/app"] = [pull(1, sha("a"))]
    assert await gh.poll_once() == {"app": "ok", "broken": "error"}
    assert len(pr_runs(app)) == 1

    # Rate limited: no exception, nothing changes, and no more requests until the reset time.
    fake.rate_limited = True
    fake.pulls["example/app"] = [pull(1, sha("b"))]
    result = await gh.poll_once()
    assert "rate_limited" in result.values()
    sent = len(fake.requests)
    assert set((await gh.poll_once()).values()) == {"rate_limited"}
    assert len(fake.requests) == sent
    assert app.state.db.get_run(manual.id)["status"] == "queued"
    assert len(pr_runs(app)) == 1

    # Unreachable GitHub is just logged too.
    gh._read_retry_at = 0
    fake.rate_limited = False
    fake.unreachable = True
    assert set((await gh.poll_once()).values()) == {"error"}
    assert app.state.db.get_run(manual.id)["status"] == "queued"


@pytest.mark.asyncio
async def test_fork_prs_never_start_on_their_own(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    add_github_repo(app)
    await app.state.github.poll_once()

    fake.pulls["example/app"] = [
        pull(5, sha("fork-a"), head_repo="stranger/app"),
        pull(6, sha("deleted-fork"), head_repo=""),
    ]
    await app.state.github.poll_once()
    assert pr_runs(app) == []
    waiting = store.list_pr_commits(app.state.db, states=("awaiting_approval",))
    assert {c["pr_number"] for c in waiting} == {5, 6}

    # Even if the PR's details later look like a same-repository branch, it stays a fork PR.
    fake.pulls["example/app"] = [pull(5, sha("fork-b"))]
    await app.state.github.poll_once()
    assert pr_runs(app) == []
    commit_b = [c for c in store.list_pr_commits(app.state.db) if c["head_sha"] == sha("fork-b")]
    assert commit_b[0]["is_fork"] == 1 and commit_b[0]["state"] == "awaiting_approval"


def test_same_name_but_different_repository_id_is_a_fork() -> None:
    head = pull_request_head(pull(1, sha(1), head_repo="example/app", head_repo_id=999))
    assert head.is_fork_of(("example", "app"))
    same = pull_request_head(pull(1, sha(1)))
    assert not same.is_fork_of(("example", "app"))
    assert same.is_fork_of(("example", "other"))


def test_github_options_need_a_github_repository(tmp_path: Path) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    repo = app.state.service.create_repo_admin(
        name="gl", git_url="https://gitlab.com/example/app.git", credential_type="none"
    )
    from act_ci.models import ValidationApiError

    with pytest.raises(ValidationApiError):
        app.state.github.set_repo_options_admin(repo["id"], pr_auto_run=True, post_statuses=False)
